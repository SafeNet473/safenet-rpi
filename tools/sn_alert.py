#!/usr/bin/env python3
"""Fall / SOS alert delivery for the SafeNet dashboard: ntfy push + Twilio call.

Standard library only: Twilio's REST API is called with urllib, so the Pi needs
no pip installs. safenet_dash.py hands every new alert to Alerter.submit();
each alert gets its own thread that:

  1. waits up to SN_LOCATE_WAIT_S for the root's ALERTAT, so the call can say
     where it happened (it calls anyway when the wait runs out);
  2. sends one ntfy push;
  3. calls that wearer's family (sn_contacts.py: their own numbers, plus the
     site-wide TWILIO_TO as their site_list setting says), and calls again
     every SN_CALL_REPEAT_S until someone presses "Acknowledge" on the
     dashboard, at most SN_CALL_MAX rounds.

Twilio can't reach the Pi, so a call can't be acknowledged by pressing a key:
the dashboard button is the acknowledgement. Every step lands in the
dashboard's message log ("call" lines), including each call's final status.

Configuration (environment; /etc/safenet/safenet.env under systemd):
  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN
  TWILIO_FROM          your Twilio number, E.164 (+1734...)
  TWILIO_TO            the site's number(s), comma-separated: called for a wearer
                       with no numbers of their own (or always, per wearer)
  SN_CONTACTS          each wearer's family numbers (default ~/.safenet/contacts.json)
  NTFY_TOPIC           ntfy topic for pushes (empty = no push)
  NTFY_SERVER          default https://ntfy.sh
  SN_DASH_URL          dashboard link put on the push, e.g. http://safenet-pi.local:8080/
  SN_LOCATE_WAIT_S     default 4
  SN_CALL_REPEAT_S     default 120 (0 = call once)
  SN_CALL_MAX          default 3 rounds per alert
  SN_CALL_HOUR_CAP     default 20 calls per hour in total (a runaway guard)
  SN_CALL_VOICE        default alice (same as call_me.py)
  SN_SILENT_PUSH_S     push when the root has been silent this long (default 120, 0 = off)
  SN_VOICE_WAIT_S      wait this long for the wearable's voice call (tools/sn_pc_call.py
                       --sip, safenet-voice.service) before calling; default 0 = don't wait
  SN_VOICE_STATE       that bridge's state file (default logs/voice_state.json)

Voice calls (SN_VOICE_WAIT_S > 0): the push goes out as before, then a fall
gets one phone call. If the voice bridge reports its call answered, that call
(alert text, then the wearer) was it and the announcement calls are skipped. If
it fails, nobody answers, or no voice call starts within SN_VOICE_WAIT_S, the
announcement calls go out as before. A wearer who cancels (green) gets none.
If the root found no link good enough for voice (the bridge reports "no_voice"
at the end of the grace), the announcement calls go out at once and add
"SafeNet could not open a voice line to <name>. Please check on them in person."
SN_VOICE_WAIT_S must cover the grace (20 s for a fall) plus the locate wait.

Missing Twilio settings = dry run: the log says who would have been called.

Test the whole path without a fall (real push and real call):
    python3 tools/sn_alert.py --test
"""

import base64
import collections
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

import sn_contacts

FINAL_STATUS = {"completed", "busy", "no-answer", "failed", "canceled"}


def _num(env, name, default, kind=float):
    try:
        return kind(env.get(name, default))
    except ValueError:
        print(f"sn_alert: bad {name}={env.get(name)!r}, using {default}", file=sys.stderr)
        return kind(default)


def mask(number):
    """+17345551234 -> …1234: phone numbers stay out of logs and the page."""
    return "…" + number[-4:] if len(number) > 4 else number


class Config:
    def __init__(self, env=os.environ):
        self.sid = env.get("TWILIO_ACCOUNT_SID", "").strip()
        self.token = env.get("TWILIO_AUTH_TOKEN", "").strip()
        self.from_ = env.get("TWILIO_FROM", "").strip()
        self.to = [n.strip() for n in env.get("TWILIO_TO", "").split(",") if n.strip()]
        self.api = env.get("SN_TWILIO_API", "https://api.twilio.com").rstrip("/")  # tests only
        self.voice = env.get("SN_CALL_VOICE", "alice")
        self.ntfy_topic = env.get("NTFY_TOPIC", "").strip()
        self.ntfy_server = env.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        self.dash_url = env.get("SN_DASH_URL", "").strip()
        self.locate_wait = _num(env, "SN_LOCATE_WAIT_S", 4)
        self.repeat_s = _num(env, "SN_CALL_REPEAT_S", 120)
        self.max_calls = _num(env, "SN_CALL_MAX", 3, int)
        self.hour_cap = _num(env, "SN_CALL_HOUR_CAP", 20, int)
        self.silent_s = _num(env, "SN_SILENT_PUSH_S", 120)
        self.voice_wait = _num(env, "SN_VOICE_WAIT_S", 0)
        self.voice_state = env.get("SN_VOICE_STATE", "logs/voice_state.json")
        self.contacts = os.path.expanduser(env.get("SN_CONTACTS", sn_contacts.DEFAULT_PATH))

    @property
    def twilio_ok(self):
        """Twilio can place calls. Who is called depends on the wearer (sn_contacts)."""
        return bool(self.sid and self.token and self.from_)

    def summary(self):
        calls = ((f"calls each wearer's family; site list {', '.join(mask(n) for n in self.to)}"
                  if self.to else "calls each wearer's family; no site list")
                 if self.twilio_ok else "calls OFF (dry run)")
        push = f"push to ntfy/{self.ntfy_topic}" if self.ntfy_topic else "push OFF"
        return f"{calls} · {push}"


# ---- Twilio and ntfy, plain HTTP ---------------------------------------------

def twilio(cfg, path, form=None):
    """POST form (or GET without) to the Twilio account API; returns the JSON."""
    url = f"{cfg.api}/2010-04-01/Accounts/{cfg.sid}/{path}"
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data)
    auth = base64.b64encode(f"{cfg.sid}:{cfg.token}".encode()).decode()
    req.add_header("Authorization", "Basic " + auth)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            body = json.loads(body).get("message", body)
        except ValueError:
            pass
        raise RuntimeError(f"Twilio HTTP {e.code}: {body}") from None


def place_call(cfg, to, text):
    """Says text three times. Returns the call SID."""
    say = f'<Say voice="{escape(cfg.voice)}">{escape(text)}</Say>'
    twiml = f'<Response>{say}<Pause length="1"/>{say}<Pause length="1"/>{say}</Response>'
    return twilio(cfg, "Calls.json", {"To": to, "From": cfg.from_, "Twiml": twiml})["sid"]


def call_status(cfg, sid):
    return twilio(cfg, f"Calls/{sid}.json")["status"]


def push(cfg, title, message, urgent=True, click=None):
    """click: what tapping the push opens (default: the dashboard, SN_DASH_URL)."""
    headers = {"Title": title, "Priority": "urgent" if urgent else "default",
               "Tags": "rotating_light" if urgent else "warning"}
    if click or cfg.dash_url:
        headers["Click"] = click or cfg.dash_url
    req = urllib.request.Request(f"{cfg.ntfy_server}/{cfg.ntfy_topic}",
                                 data=message.encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=10):
        pass


# ---- Alerter -----------------------------------------------------------------

def map_link(a):
    """Google Maps link to the relay phone's GPS fix in alert view a, or None."""
    if a.get("lat") is None or a.get("lon") is None:
        return None
    return f"https://maps.google.com/?q={a['lat']:.6f},{a['lon']:.6f}"


def push_text(a):
    """The push: the call text, plus the phone's location when it sent one."""
    text = alert_text(a)
    link = map_link(a)
    if link:
        acc = f" ±{a['accuracy_m']} m" if a.get("accuracy_m") else ""
        age = a.get("loc_age_s")
        old = f", {age // 60} min old" if age is not None and age >= 60 else ""
        text += f" Phone location: {link} ({acc.strip() or 'accuracy unknown'}{old})."
    return text

def alert_text(a, no_voice=False):
    """What the phone call says. a: Alerter view of the alert. no_voice: the root
    could not open a voice line to the wearable."""
    who = a["who"]
    if a["kind"] == "SOS":
        what = f"{who} pressed the S O S button"
    elif a["kind"] == "TEST":
        what = f"This is a test alert for {who}"
    else:
        what = f"A possible fall was detected for {who}"
    if a.get("away"):
        where = ", away from home, heard by the relay phone"
    elif a["place"]:
        where = f", near {a['place']}" if a["located"] else f", probably near {a['place']}"
    else:
        where = ", location unknown"
    if no_voice:
        return (f"SafeNet alert. {what}{where}. SafeNet could not open a voice line to "
                f"{who}. Please check on them in person, then press acknowledge on the "
                f"SafeNet dashboard.")
    return (f"SafeNet alert. {what}{where}. Please check on them now, "
            f"then press acknowledge on the SafeNet dashboard.")


class Alerter:
    """log(kind, text) adds a line to the dashboard's message log (thread-safe).
    get(n) returns a fresh copy of alert n: kind, who, place, located, acked."""

    def __init__(self, cfg, log, get):
        self.cfg, self.log, self.get = cfg, log, get
        self.lock = threading.Lock()
        self.call_times = collections.deque()

    def submit(self, n):
        """New alert n. Returns at once (safe while holding the dashboard lock)."""
        threading.Thread(target=self._run, args=(n,), daemon=True, name=f"alert{n}").start()

    def _run(self, n):
        try:
            self._alert(n)
        except Exception as e:  # never let one alert's bug go unnoticed
            self.log("bad", f"Alert #{n}: notifier crashed: {e!r}")

    def _voice(self, n, wid, since):
        """Wait for the voice bridge's call for wearable wid (started after since).
        Returns answered / failed / cancelled / no_voice, or None if none started
        in time."""
        cfg = self.cfg
        start_by = time.monotonic() + cfg.voice_wait
        give_up = start_by + 180  # once ringing, allow for 3 rounds of numbers
        seen = None
        while time.monotonic() < (give_up if seen else start_by):
            if self.get(n)["acked"]:
                return "acked"
            try:
                with open(cfg.voice_state) as f:
                    v = json.load(f)
            except (OSError, ValueError):
                v = {}
            if v.get("wearable") == wid and v.get("t", 0) >= since - 2:
                if v.get("state") != seen:
                    seen = v.get("state")
                    self.log("call", f"Alert #{n}: voice call {seen}")
                if seen in ("answered", "failed", "cancelled", "no_voice"):
                    return seen
            time.sleep(1)
        return None

    def _alert(self, n):
        cfg = self.cfg
        t_alert = time.time()
        deadline = time.monotonic() + cfg.locate_wait
        a = self.get(n)
        # Timestamped by the journal (safenet-dash runs python3 -u): the latency test's
        # "alert reached the Pi" point, on the Pi's NTP clock.
        print(f"alert #{n}: received, {a.get('kind')} from wearable {a.get('w')}", flush=True)
        while not (a["located"] or a["acked"]) and time.monotonic() < deadline:
            time.sleep(0.2)
            a = self.get(n)
        if a["acked"]:
            self.log("call", f"Alert #{n} acknowledged before any call")
            return

        if cfg.ntfy_topic:
            title = "SafeNet: SOS" if a["kind"] == "SOS" else "SafeNet: possible fall"
            try:
                push(cfg, title, push_text(a), click=map_link(a))
                self.log("call", f"Alert #{n}: push sent")
            except Exception as e:
                self.log("bad", f"Alert #{n}: push failed: {e}")

        no_voice = False
        if cfg.voice_wait > 0 and not a.get("away"):  # no anchor hears it: no voice call
            v = self._voice(n, a["w"], t_alert)
            if v in ("answered", "cancelled", "acked"):
                self.log("call", f"Alert #{n}: voice call {v}, no announcement calls")
                return
            no_voice = v == "no_voice"
            if no_voice:
                self.log("bad", f"Alert #{n}: no voice line to the wearer (weak link): "
                                f"announcement calls instead")
            else:
                self.log("call", f"Alert #{n}: no voice call ({v or 'none started'}): "
                                 f"announcement calls instead")

        for rnd in range(1, max(cfg.max_calls, 1) + 1):
            a = self.get(n)
            if a["acked"]:
                self.log("call", f"Alert #{n} acknowledged: calls stopped")
                return
            text = alert_text(a, no_voice)  # the location may have arrived since
            if rnd > 1:
                text = f"Reminder, nobody has acknowledged yet. {text}"
            self._call_round(n, rnd, text)
            if cfg.repeat_s <= 0 or rnd == cfg.max_calls:
                break
            end = time.monotonic() + cfg.repeat_s
            while time.monotonic() < end and not self.get(n)["acked"]:
                time.sleep(1)
        if not self.get(n)["acked"] and cfg.repeat_s > 0:
            self.log("bad", f"Alert #{n}: still not acknowledged after {cfg.max_calls} call rounds")

    def _call_round(self, n, rnd, text):
        cfg = self.cfg
        wid = self.get(n).get("w")
        try:
            numbers = sn_contacts.numbers_for(wid, cfg.to, cfg.contacts) if wid is not None else cfg.to
        except Exception as e:  # a broken contacts file must not stop the alert
            self.log("bad", f"Alert #{n}: can't read the wearer's numbers ({e}): site list instead")
            numbers = cfg.to
        if not numbers:
            self.log("bad", f"Alert #{n}: nobody to call for wearable {wid}: add their family's "
                            f"numbers on the dashboard")
            return
        if not cfg.twilio_ok:
            self.log("call", f"Alert #{n}: Twilio not configured, would call "
                             f"{', '.join(mask(t) for t in numbers)}: {text}")
            return
        for to in numbers:
            if not self._allow_call():
                self.log("bad", f"Alert #{n}: {cfg.hour_cap} calls in the last hour, not calling {mask(to)}")
                continue
            try:
                sid = place_call(cfg, to, text)
            except Exception as e:
                self.log("bad", f"Alert #{n}: call to {mask(to)} failed: {e}")
                continue
            self.log("call", f"Alert #{n}: calling {mask(to)} (round {rnd})")
            print(f"alert #{n}: calling {mask(to)} (round {rnd})", flush=True)
            threading.Thread(target=self._watch_call, args=(n, to, sid), daemon=True).start()

    def _allow_call(self):
        now = time.monotonic()
        with self.lock:
            while self.call_times and now - self.call_times[0] > 3600:
                self.call_times.popleft()
            if len(self.call_times) >= self.cfg.hour_cap:
                return False
            self.call_times.append(now)
            return True

    def _watch_call(self, n, to, sid):
        """Report how the call ended: completed (picked up) / no-answer / busy / failed."""
        status, seen = "unknown", None
        end = time.monotonic() + 180  # 3 min
        while time.monotonic() < end:
            # Every second, and each change printed (journal-timestamped): the first
            # "ringing" is when the phone started to ring, for the latency test.
            time.sleep(1)
            try:
                status = call_status(self.cfg, sid)
            except Exception as e:
                status = f"status unavailable ({e})"
                continue
            if status != seen:
                seen = status
                print(f"alert #{n}: call to {mask(to)} {status}", flush=True)
            if status in FINAL_STATUS:
                break
        kind = "call" if status == "completed" else "bad"
        self.log(kind, f"Alert #{n}: call to {mask(to)} {status}")

    # ---- Root silent: the alert path itself is down ---------------------

    def watch_root(self, line_age):
        """line_age() -> seconds since the root's last line, or None if never.
        Pushes once when it goes silent and once when it comes back."""
        if not self.cfg.ntfy_topic or self.cfg.silent_s <= 0:
            return
        threading.Thread(target=self._watch_root, args=(line_age,), daemon=True).start()

    def _watch_root(self, line_age):
        started, silent = time.monotonic(), False
        while True:
            time.sleep(5)
            age = line_age()
            if age is None:
                age = time.monotonic() - started
            if not silent and age > self.cfg.silent_s:
                silent = True
                self._push_quiet("SafeNet: root silent",
                                 f"No data from the root ESP for {age:.0f} s: "
                                 "falls are NOT being reported. Check the root and its USB cable.")
            elif silent and age < 10:
                silent = False
                self._push_quiet("SafeNet: root back", "The root ESP is reporting again.")

    def _push_quiet(self, title, text):
        try:
            push(self.cfg, title, text, urgent=False)
            self.log("call", f"Push: {title}")
        except Exception as e:
            self.log("bad", f"Push '{title}' failed: {e}")


def main():
    if "--test" not in sys.argv:
        sys.exit(__doc__)
    cfg = Config()
    print("sn_alert:", cfg.summary())
    acked = {"v": False}

    def log(kind, text):
        print(f"{time.strftime('%H:%M:%S')} [{kind}] {text}")

    def get(n):
        return {"kind": "TEST", "who": "the test wearable", "place": "the test anchor",
                "located": True, "acked": acked["v"], "w": wid}

    # --test [wearable id]: that wearer's numbers (default: the site list only)
    rest = sys.argv[sys.argv.index("--test") + 1:]
    wid = rest[0] if rest and rest[0].isdigit() else None

    cfg.repeat_s = 0  # one round
    a = Alerter(cfg, log, get)
    t = threading.Thread(target=a._alert, args=(0,))
    t.start()
    t.join()
    if cfg.twilio_ok:
        print("waiting for the call status (Ctrl-C to skip)…")
        try:
            time.sleep(60)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
