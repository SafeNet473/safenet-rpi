#!/usr/bin/env python3
"""SafeNet walk-test dashboard.

Reads the root ESP's console (safenet-root) and serves a live page:
where each wearable is, the health of every anchor's mesh link, and every
message the root receives. Open it in a browser on this PC, or on a phone on
the same network.

Standard library only. Usage:
    python3 tools/safenet_dash.py                  # the only /dev/ttyUSB* port
    python3 tools/safenet_dash.py -p /dev/ttyUSB3  # explicit root port
    python3 tools/safenet_dash.py --http 8080

On the Raspberry Pi it runs as a systemd service (deploy/safenet-dash.service,
setup in deploy/README.md), with the root port in SN_PORT. Each new fall or
SOS is also pushed (ntfy) and phoned out (Twilio) until someone presses
Acknowledge on the page: see sn_alert.py for the settings.

Room names typed under the anchors are kept on the server in
safenet_names.json (repo root), so every phone sees the same ones and the call
can say "near Anchor 2 (kitchen)". Wearable names are added there by hand:
    {"rooms": {"00:70:07:ad:7a:20": "kitchen"}, "wearables": {"64": "Grandma"}}

Worn: wearables with the touch sensor report worn=0/1 on every SIGHT. A
card shows "worn" (green) or "not worn · m:ss" since it came off: yellow, red
after --not-worn-s seconds ($SN_NOT_WORN_S, default 30), when the log also
gets a line. Information only: no push, no call. A wearable in a call doesn't
beacon, so its worn state is the one from before the call.

Battery: wearables with a battery monitor (the PCB) report batt=<%> vbat=<mV>
chg=<state> on every SIGHT. A card shows the level (yellow at or below
--low-batt-pct, $SN_LOW_BATT_PCT, default 20; red at half that), the voltage
and the charger state, and the log gets a line when it goes low on battery,
when charging starts or finishes, and on a charger fault. The level comes
from the voltage, so it reads high while charging.

Relay phone: the Android relay app (SafeNet473/android-app) POSTs falls, SOS
and cancels it hears to /phone/<token>, with the token from
~/.config/safenet/phone-token ($SN_PHONE_TOKEN_FILE); no file = the path is off,
and a wrong token gets a 404. They join the root's alerts on (wearable,
event_seq), so a fall heard by both rings once. Only that path is meant to be
reachable from the internet (on the Pi, a Cloudflare tunnel with a ^/phone/
path rule): the rest of this server has no login.

Cancel: a green press (ALERT kind=CANCEL, or the phone's "cancel") closes the
wearable's newest open FALL / SOS, which stops its calls, instead of opening an
alert of its own.

Guided setup (sn_setup.py): plug a new anchor nRF or wearable into one of the
Pi's USB ports and the page shows "New wearable ready to set up". Set up gives
it its ID, this site's company ID and (wearable) a voice key, the same as
provision/safenet_provision.py; a wearer's name typed there goes into
safenet_names.json. Needs pyserial; --no-setup turns it off. Like the rest of
the page it has no login: the Cloudflare tunnel must keep only ^/phone/.

Wearers (sn_contacts.py): every wearable has a wearer's name, which anyone
can change like a room name, and its family's phone numbers in calling order,
which only change with the setup PIN (python3 tools/sn_contacts.py pin on the
Pi; 5 wrong PINs lock the form for 5 minutes). A fall calls that wearer's
family, plus the site-wide TWILIO_TO as their setting says (only when they
have no numbers / also / never). The page only ever gets numbers masked.

Everything the root prints is also saved to logs/raw/walk_<date>.log with
the PC's wall-clock time, for the write-up.

Health rules (anchors send a HELLO every 3 s):
    HELLO age   ok <= 5 s, weak <= 10 s, LOST > 10 s or disconnected
    link RSSI   ok >= -70 dBm, weak >= -80 dBm, bad below (Test 2: below
                about -83 dBm a hop stops being usable)
    queued > 0  frames waiting to reach the root
"""

import argparse
import collections
import glob
import hmac
import json
import os
import re
import socket
import subprocess
import sys
import fcntl
import struct
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sn_alert
import sn_contacts
import sn_setup

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "..", "logs", "raw")
NAMES_PATH = os.path.join(HERE, "..", "safenet_names.json")
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
# The relay phone's webhook is /phone/<token>; the token is read from this file
# on each request, so it can be added or changed without a restart. No file =
# the path is off.
PHONE_TOKEN_PATH = os.environ.get("SN_PHONE_TOKEN_FILE") or os.path.expanduser("~/.config/safenet/phone-token")
PHONE_KINDS = {"FALL", "SOS", "CANCEL"}

PIN_TRIES, PIN_LOCK_S = 5, 300  # wrong setup PINs before a lock, and its length

# Anchor ESPs from the board inventory; HELLO/ATTACH lines override this.
KNOWN = {
    "00:70:07:ad:7a:20": 1,
    "20:50:0d:17:ff:88": 2,
    "04:b2:47:54:bd:2c": 3,
}

KV_RE = re.compile(r"(\w+)=(\S+)")
SN_RE = re.compile(r"^SN t=(?P<t>[\d.]+) (?P<kind>[A-Z]+)\s*(?P<rest>.*)$")
CHILD_RE = re.compile(r"<CHILD_(?P<what>CONNECTED|DISCONNECTED)> (?P<mac>[0-9a-f:]{17})")
LEAVE_RE = re.compile(r"station: (?P<mac>[0-9a-f:]{17}) leave.*reason = (?P<reason>\d+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


STTY_RAW = ["raw", "-echo", "-hupcl", "-crtscts", "clocal", "cread", "cs8", "-cstopb",
            "-parenb", "min", "1", "time", "0"]


def open_serial(path, baud=115200):
    """Open a tty in raw mode at baud. Configured with stty while our fd holds
    it open: on the Pi 5 (2026-11-04) setting it through Python's termios left
    the CP2102 at the wrong speed, and the root's lines arrived as garbage
    with no newlines, so the dashboard saw nothing. Read-write: the Call / End
    call buttons type "call <id>" / "end <id>" on the root console."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    try:
        try:
            r = subprocess.run(["stty", "-F", path, str(baud)] + STTY_RAW,
                               capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired:
            raise OSError(f"stty {path}: timed out") from None
        if r.returncode != 0:
            raise OSError(f"stty {path}: {r.stderr.strip()}")
        termios.tcflush(fd, termios.TCIFLUSH)  # drop anything read at the old speed
        # Opening the tty raises DTR and RTS, which on some root dev boards holds
        # the ESP32 in reset (EN) or download mode (IO0): drop both, as pyserial
        # with dtr=rts=False would. The root may restart once as the lines go low.
        # The pty from sn_root_mux.py has no modem lines: nothing to drop there.
        try:
            fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS))
        except OSError:
            pass
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb", buffering=0)


def load_names(path):
    try:
        with open(path) as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    except (OSError, ValueError) as e:
        print(f"ignoring {path}: {e}", file=sys.stderr)
        d = {}
    return {"rooms": {k.lower(): str(v) for k, v in d.get("rooms", {}).items()},
            "wearables": {str(k): str(v) for k, v in d.get("wearables", {}).items()}}


def save_names(path, names):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(names, f, indent=1, sort_keys=True)
    os.replace(tmp, path)  # a power cut never leaves half a file


class State:
    def __init__(self, port, names_path=NAMES_PATH, not_worn_s=30.0, low_batt_pct=20):
        self.lock = threading.Lock()
        self.port = port
        self.not_worn_s = not_worn_s
        self.low_batt_pct = low_batt_pct
        self.serial_ok = False
        self.last_line = 0.0
        self.root_boots = 0
        self.stat = {}
        self.anchors = {}   # mac -> dict
        self.wearables = {}  # id -> dict
        self.alerts = []     # falls, newest last; ack is shared by every viewer
        self.events = collections.deque(maxlen=300)
        self.fd = None       # the root console, while open
        self.names_path = names_path
        self.names = load_names(names_path)
        self.on_alert = None  # called with the alert's n, under self.lock: must not block
        self.notify = ""      # sn_alert.Config.summary(), shown on the page
        self.cancels = set()  # (w, seq) of green presses already handled
        self.setup = None     # sn_setup.Setup: boards on the Pi's USB to set up
        self.contacts = sn_contacts.DEFAULT_PATH  # each wearer's family numbers
        self.site_numbers = []  # TWILIO_TO: never sent to the page unmasked
        self.pin_fails, self.pin_locked_until = 0, 0.0

    def wearer_event(self, w, seq, kind, source, extra=None):
        """A wearable's new event_seq, from the root (ALERT, once per relaying
        anchor) or the phone relay. Call under self.lock. w and seq are strings,
        as the root's lines give them. FALL / SOS become one alert per (w, seq),
        whoever reports it first; extra (anchor, rssi, phone fields) is merged in.
        CANCEL is the wearer's green press: it closes their newest open FALL / SOS
        instead of opening an alert of its own. Returns the alert, or None."""
        now = time.time()
        extra = extra or {}
        if kind == "CANCEL":
            if (w, seq) in self.cancels:
                return None
            self.cancels.add((w, seq))
            # The newest open alert of this wearable from before the press
            # (event_seq is 16 bits and wraps).
            hit = next((x for x in reversed(self.alerts)
                        if x["w"] == w and not x["acked"]
                        and 0 < (int(seq) - int(x["seq"])) % 65536 < 1000), None)
            if hit:
                hit.update(acked=now, cancelled=True)
                self.event("root", f"{hit['kind']} of Wearable {w} cancelled by the wearer "
                                   f"(green, via {source})")
            else:
                self.event("msg", f"Wearable {w} pressed green (via {source}): no open alert")
            return hit
        for x in self.alerts:
            if x["w"] == w and x["seq"] == seq:
                for k, v in extra.items():
                    if x.get(k) is None:
                        x[k] = v
                if source not in x["sources"]:
                    x["sources"].append(source)
                    self.event("msg", f"{x['kind']} of Wearable {w} also reported via {source}")
                    if source == "anchors" and x["acked"]:
                        # Heard first by the phone and already handled; the
                        # wearer has walked back into range, and the root takes
                        # the event as new and starts a voice call. End it in
                        # its grace, before the root links to the wearable
                        # (2026-12-01: a call 36 s after an acknowledged fall).
                        ok = self.command(f"end {w}")
                        self.event("call", f"Late anchor report of an already "
                                           f"{'cancelled' if x.get('cancelled') else 'acknowledged'} "
                                           f"{x['kind']}: ending the root's call with Wearable {w}"
                                   if ok else "Root not connected: could not end the late call")
                return x
        x = {"n": len(self.alerts) + 1, "w": w, "seq": seq, "kind": kind, "anchor": None,
             "rssi": None, "wall": now, "acked": None, "sources": [source]}
        x.update(extra)
        self.alerts.append(x)
        if source == "phone":
            self.event("bad", f"{kind}: Wearable {w}, reported by the relay phone"
                              + (" (map link on the page)" if "lat" in x else " (no location)"))
        else:
            self.event("bad", f"{kind}: Wearable {w}, locating…")
        if self.on_alert:
            self.on_alert(x["n"])
        return x

    def command(self, line):
        """Type one line on the root console. False if the root isn't connected."""
        fd = self.fd
        if fd is None:
            return False
        try:
            os.write(fd, (line + "\n").encode())
            return True
        except OSError:
            return False

    def log(self, kind, text):
        """event() for other threads (the alerter)."""
        with self.lock:
            self.event(kind, text)

    def set_room(self, mac, room):
        with self.lock:
            if room:
                self.names["rooms"][mac] = room
            else:
                self.names["rooms"].pop(mac, None)
            save_names(self.names_path, self.names)

    def set_wearer(self, wid, name):
        """The wearer's name for wearable wid; an empty name clears it."""
        with self.lock:
            if name:
                self.names["wearables"][str(wid)] = name
            else:
                self.names["wearables"].pop(str(wid), None)
            save_names(self.names_path, self.names)

    def pin_ok(self, pin):
        """The setup PIN (sn_contacts.py pin). After PIN_TRIES wrong ones, every
        try is refused for PIN_LOCK_S: a 4-digit PIN can't be guessed from the
        network. Returns "", or why not."""
        now = time.time()
        if now < self.pin_locked_until:
            return f"too many wrong PINs: try again in {int(self.pin_locked_until - now) + 1} s"
        if not sn_contacts.load(self.contacts)["pin"]:
            return "no setup PIN yet: on the Pi, run python3 tools/sn_contacts.py pin"
        if sn_contacts.check_pin(pin, self.contacts):
            self.pin_fails = 0
            return ""
        self.pin_fails += 1
        if self.pin_fails >= PIN_TRIES:
            self.pin_fails = 0
            self.pin_locked_until = now + PIN_LOCK_S
            with self.lock:
                self.event("bad", f"{PIN_TRIES} wrong setup PINs: locked for {PIN_LOCK_S // 60} min")
            return f"wrong PIN, {PIN_TRIES} times: try again in {PIN_LOCK_S} s"
        return "wrong PIN"

    def place(self, aid):
        """'Anchor 2 (kitchen)' for the anchor with ID aid."""
        if aid is None:
            return ""
        mac = next((m for m, a in self.anchors.items() if a["id"] == aid), None)
        room = self.names["rooms"].get(mac) if mac else None
        return f"Anchor {aid} ({room})" if room else f"Anchor {aid}"

    def alert_view(self, n):
        """What sn_alert.Alerter needs to know about alert n, right now."""
        with self.lock:
            x = self.alerts[n - 1]
            return {"kind": x["kind"], "located": bool(x.get("located")), "w": x["w"],
                    "acked": bool(x["acked"]), "place": self.place(x["anchor"]),
                    "who": self.names["wearables"].get(x["w"], f"wearable {x['w']}"),
                    # Only the relay phone heard it: the wearer is away from the anchors.
                    "away": x["anchor"] is None and "phone" in x["sources"]}

    def anchor(self, mac):
        a = self.anchors.get(mac)
        if a is None:
            a = self.anchors[mac] = {
                "mac": mac, "id": KNOWN.get(mac), "connected": False,
                "last_hello": 0.0, "layer": None, "rssi": None, "q": 0,
                "up": None, "uok": 0, "ubad": 0, "hellos": 0, "gaps": 0,
                "disconnects": 0, "last_reason": None,
            }
        return a

    def ids_in_use(self, role):
        """IDs of the anchors (HELLO, inventory) or wearables this page knows,
        for guided setup: a factory board's build ID may already be on the mesh."""
        with self.lock:
            if role == "anchor":
                return {a["id"] for a in self.anchors.values() if a["id"] and a["id"] != 255}
            return {int(w) for w in self.wearables if str(w).isdigit()}

    def event(self, kind, text):
        self.events.appendleft({"wall": time.time(), "kind": kind, "text": text})

    def name(self, mac):
        a = self.anchors.get(mac)
        return f"Anchor {a['id']}" if a and a["id"] else mac

    def feed(self, line):
        now = time.time()
        with self.lock:
            self.last_line = now
            if "-> role ROOT" in line:
                self.root_boots += 1
                for a in self.anchors.values():
                    a["connected"] = False
                self.event("root", "Root (re)booted")
                return

            m = LEAVE_RE.search(line)
            if m:
                self.anchor(m["mac"])["last_reason"] = int(m["reason"])
                return

            m = CHILD_RE.search(line)
            if m:
                a = self.anchor(m["mac"])
                if m["what"] == "CONNECTED":
                    a["connected"] = True
                    self.event("mesh", f"{self.name(a['mac'])} joined the root")
                else:
                    a["connected"] = False
                    a["disconnects"] += 1
                    why = f" (reason {a['last_reason']})" if a["last_reason"] else ""
                    self.event("bad", f"{self.name(a['mac'])} dropped from the root{why}")
                return

            if line.startswith("STAT ") and "role=ROOT" in line:
                self.stat = dict(KV_RE.findall(line))
                return

            m = SN_RE.match(line)
            if not m:
                return
            kind, kv = m["kind"], dict(KV_RE.findall(m["rest"]))

            if kind == "HELLO":
                a = self.anchor(kv["mac"])
                if a["last_hello"] and now - a["last_hello"] > 4.5:
                    a["gaps"] += 1
                a["last_hello"] = now
                a["connected"] = True
                a["hellos"] += 1
                if kv.get("a", "255") != "255":
                    a["id"] = int(kv["a"])
                for k in ("layer", "rssi", "q", "up", "uok", "ubad"):
                    a[k] = int(kv[k])
                return

            if kind in ("ATTACH", "MOVE") and "mac" in kv:
                aid = int(kv["a"].split("->")[-1])
                self.anchor(kv["mac"])["id"] = aid
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                if kind == "MOVE":
                    w["moves"] += 1
                w.update(anchor=aid, state="attached", cnt=int(kv["cnt"]),
                         rssi=int(kv["rssi"]), since=now)
                if kind == "MOVE":
                    self.event("move", f"Wearable {kv['w']} moved Anchor {kv['a'].replace('->', ' → Anchor ')}"
                               f"  ({kv['rssi']} dBm)")
                else:
                    self.event("attach", f"Wearable {kv['w']} at Anchor {aid}  ({kv['rssi']} dBm, cnt {kv['cnt']})")
            elif kind == "DETACH":
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                w.update(state="detached", since=now)
                self.event("detach", f"Wearable {kv['w']} left Anchor {kv['a']}  (cnt {kv['cnt']})")
            elif kind == "LOC":
                # Scan-only anchors: sn_locate on the root decides where the wearable is.
                what = m["rest"].split()[0]
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                if what == "LOST":
                    w.update(state="lost", since=now)
                    self.event("detach", f"Wearable {kv['w']} lost (no anchor hears it; last Anchor {kv['from']})")
                else:
                    aid = int(kv["a"])
                    self.anchor(kv["mac"])["id"] = aid
                    if what == "MOVED":
                        w["moves"] += 1
                    w.update(anchor=aid, state="attached", rssi=int(kv["rssi"]), since=now)
                    if what == "MOVED":
                        self.event("move", f"Wearable {kv['w']} moved Anchor {kv['from']} → Anchor {aid}  ({kv['rssi']} dBm)")
                    else:
                        self.event("attach", f"Wearable {kv['w']} found at Anchor {aid}  ({kv['rssi']} dBm)")
            elif kind == "SIGHT":
                # Live RSSI per anchor; the location itself only changes on LOC.
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                heard = w.setdefault("heard", {})
                heard[kv["a"]] = {"avg": int(kv["avg"]), "n": int(kv["n"]), "wall": now}
                if "state" not in w:
                    # Located before this dashboard started: no LOC line will come
                    # until it moves, so place it where it is heard for now.
                    w.update(anchor=int(kv["a"]), state="attached", rssi=int(kv["avg"]), since=now)
                if w.get("anchor") == int(kv["a"]) and w.get("state") == "attached":
                    w["rssi"] = int(kv["avg"])
                if "worn" in kv:  # absent: anchor or wearable firmware without the touch flag
                    self.worn(kv["w"], w, kv["worn"] == "1", now)
                if "batt" in kv:  # absent: no battery monitor, or anchor firmware before it
                    self.battery(kv["w"], w, int(kv["batt"]), int(kv.get("vbat", 0)),
                                 kv.get("chg", "unknown"), now)
            elif kind == "WHERE":
                # Root's 10 s summary. Only fills in a wearable we have no location
                # for yet (dashboard started after its LOC FOUND); LOC events rule.
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                if "since" not in w:
                    aid = int(kv["a"])
                    if aid:
                        w.update(anchor=aid, state="attached", rssi=int(kv["rssi"]), since=now)
                        self.event("attach", f"Wearable {kv['w']} at Anchor {aid}  ({kv['rssi']} dBm, from WHERE)")
                    else:
                        w.update(state="lost", since=now)
            elif kind == "STALE":
                self.event("stale", "Ignored late " + m["rest"])
            elif kind == "DUP":
                self.event("dup", "Duplicate dropped: " + m["rest"])
            elif kind == "ALERT":
                # Every anchor in range relays the same fall; (w, seq) is the fall.
                aid = int(kv["a"])
                fresh = not any(x["w"] == kv["w"] and x["seq"] == kv["seq"] for x in self.alerts)
                ekind = kv.get("kind", "FALL")
                self.wearer_event(kv["w"], kv["seq"], ekind, "anchors",
                                  {"anchor": aid, "rssi": kv.get("rssi")})
                if fresh and ekind != "CANCEL":
                    w = self.wearables.setdefault(kv["w"], {"moves": 0})
                    w.setdefault("state", "attached")
                    w.setdefault("anchor", aid)
                    w["since"] = now
            elif kind == "ALERTAT":
                # The root's verdict on where it happened; the first ALERT is only mesh timing.
                aid = int(kv["a"])
                self.anchor(kv["mac"])["id"] = aid
                for x in self.alerts:
                    if x["w"] == kv["w"] and x["seq"] == kv["seq"]:
                        x.update(anchor=aid, rssi=kv["rssi"], located=True)
                        self.event("bad", f"{x['kind']}: Wearable {kv['w']} at Anchor {aid}  ({kv['rssi']} dBm)")
            elif kind == "MSG":
                self.event("msg", "Message " + m["rest"])
            elif kind == "CALL" and "w" in kv:
                # Phase changes of a voice call (sn_calls_root.c).
                phase = m["rest"].split()[0]
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                w["call"] = {"phase": phase, "anchor": int(kv.get("a", 0)), "stream": kv.get("stream"),
                             "kind": kv.get("kind"), "wall": now, "stat": {}}
                where = f" at Anchor {kv['a']}" if kv.get("a", "0") != "0" else ""
                self.event("bad" if phase in ("REPAIRING", "NO_CALL") else "call",
                           f"Call {phase}: Wearable {kv['w']}{where}"
                           + (f" (reason {kv['reason']})" if kv.get("reason", "0") != "0" else ""))
            elif kind == "CALLSTAT" and "w" in kv:
                c = self.wearables.get(kv["w"], {}).get("call")
                if c and c.get("stream") == kv.get("stream"):
                    c["stat"] = {k: int(kv[k]) for k in ("audio", "pi_rx", "pi_gaps", "wear_rx", "wear_miss")
                                 if k in kv}
            elif kind == "REMOTE":
                self.event("call", "Root: " + m["rest"])

    def worn(self, wid, w, worn, now):
        """Track worn / not worn from SIGHT lines. Several anchors report each
        window, so this runs a few times a second; only changes count."""
        w["worn_wall"] = now
        if w.get("worn") != worn:
            w["worn"], w["worn_change"] = worn, now
        if not worn and not w.get("off_logged") and now - w["worn_change"] >= self.not_worn_s:
            w["off_logged"] = True
            self.event("worn", f"Wearable {wid} not worn for {self.not_worn_s:.0f} s")
        elif worn and w.get("off_logged"):
            w["off_logged"] = False
            self.event("worn", f"Wearable {wid} worn again")

    def worn(self, wid, w, worn, now):
        """Touch state from a SIGHT. Anchors close their 1 s windows at different
        times, so right at a change they can disagree for a second; the flag
        only needs not-worn to last not_worn_s, so that does no harm."""
        w["worn_wall"] = now
        if w.get("worn") != worn:
            w["worn"], w["worn_change"] = worn, now
        if not worn and not w.get("off_logged") and now - w["worn_change"] >= self.not_worn_s:
            w["off_logged"] = True
            self.event("worn", f"Wearable {wid} not worn for {self.not_worn_s:.0f} s")
        elif worn and w.get("off_logged"):
            w["off_logged"] = False
            self.event("worn", f"Wearable {wid} worn again")

    def battery(self, wid, w, pct, mv, chg, now):
        """Track the battery from SIGHT lines; log changes, not every report."""
        prev = w.get("batt")
        w["batt"] = {"pct": pct, "mv": mv, "chg": chg, "wall": now}
        if prev is None or prev["chg"] != chg:
            if chg == "charging":
                self.event("batt", f"Wearable {wid} charging ({pct} %, {mv / 1000:.2f} V)")
            elif chg == "full":
                self.event("batt", f"Wearable {wid} fully charged ({mv / 1000:.2f} V)")
            elif chg == "fault":
                self.event("bad", f"Wearable {wid} charger fault ({mv / 1000:.2f} V): check the battery and its temperature")
            elif prev is not None and chg == "discharging":
                self.event("batt", f"Wearable {wid} unplugged ({pct} %)")
        if chg == "discharging" and pct <= self.low_batt_pct and not w.get("low_logged"):
            w["low_logged"] = True
            self.event("bad", f"Wearable {wid} battery low: {pct} % ({mv / 1000:.2f} V)")
        elif w.get("low_logged") and (chg != "discharging" or pct > self.low_batt_pct + 5):
            w["low_logged"] = False

    def snapshot(self):
        now = time.time()
        with self.lock:
            return {
                "now": now,
                "port": self.port,
                "serial_ok": self.serial_ok,
                "line_age": now - self.last_line if self.last_line else None,
                "root_boots": self.root_boots,
                "stat": self.stat,
                "anchors": [
                    dict(a, hello_age=(now - a["last_hello"]) if a["last_hello"] else None)
                    for a in sorted(self.anchors.values(), key=lambda a: (a["id"] or 99, a["mac"]))
                ],
                "wearables": [
                    dict(w, id=k, age=now - w["since"],
                         worn_for=now - w["worn_change"] if "worn_change" in w else None,
                         worn_fresh="worn_wall" in w and now - w["worn_wall"] < 5,
                         batt_fresh="batt" in w and now - w["batt"]["wall"] < 30,
                         heard=sorted(({"a": a, "avg": h["avg"], "n": h["n"], "age": now - h["wall"]}
                                       for a, h in w.get("heard", {}).items() if now - h["wall"] < 5),
                                      key=lambda h: -h["avg"]))
                    for k, w in sorted(self.wearables.items()) if "since" in w
                ],
                "events": list(self.events)[:120],
                "alerts": [dict(x, age=now - x["wall"]) for x in self.alerts[-20:]],
                "rooms": dict(self.names["rooms"]),
                "wnames": dict(self.names["wearables"]),
                "notify": self.notify,
                "not_worn_s": self.not_worn_s,
                "low_batt_pct": self.low_batt_pct,
            }

    def snapshot_all(self):
        s = self.snapshot()
        s["setup"] = self.setup.snapshot() if self.setup else {"ok": False, "why": "off", "boards": []}
        with self.lock:
            wids = set(self.wearables) | set(self.names["wearables"])
        try:
            s["contacts"] = sn_contacts.view(self.site_numbers, wids, self.contacts)
        except Exception as e:  # never break the page over the contacts file
            s["contacts"] = {"wearables": {}, "site": [], "pin_set": False, "error": str(e)}
        return s


def reader(state, log, auto_port):
    while True:
        try:
            if auto_port:
                # A replug can come back under a new ttyUSB number.
                ports = sorted(glob.glob("/dev/ttyUSB*"))
                if len(ports) == 1:
                    state.port = ports[0]
            with open_serial(state.port) as f:
                with state.lock:
                    state.serial_ok = True
                    state.fd = f.fileno()
                    state.event("root", f"Reading root console on {state.port}")
                buf = b""
                while True:
                    chunk = f.read(4096)
                    if not chunk:
                        # An unplugged tty reads empty forever instead of raising.
                        if os.fstat(f.fileno()).st_nlink == 0:
                            raise OSError("device unplugged")
                        time.sleep(0.02)
                        continue
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for raw in lines:
                        line = ANSI_RE.sub("", raw.decode(errors="replace")).strip()
                        if line:
                            log.write(f"{time.strftime('%H:%M:%S')} {line}\n")
                            # A garbled line (e.g. a burst as the port opens,
                            # 2026-11-10) must not end this thread: skip it.
                            try:
                                state.feed(line)
                            except (KeyError, ValueError, IndexError) as e:
                                log.write(f"{time.strftime('%H:%M:%S')} DASH skipped "
                                          f"unparsable line ({type(e).__name__}: {e})\n")
                    log.flush()
        except OSError as e:
            with state.lock:
                state.fd = None
                if state.serial_ok:
                    state.event("bad", f"Root serial lost: {e}")
                state.serial_ok = False
            time.sleep(1)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SafeNet Walk Test</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1b1e23;--mut:#6b7280;--line:#e5e7eb;
--ok:#15803d;--okb:#dcfce7;--warn:#a16207;--warnb:#fef3c7;--bad:#b91c1c;--badb:#fee2e2;--acc:#1d4ed8}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;--fg:#e8eaed;--mut:#9aa0a6;
--line:#2a2f37;--ok:#4ade80;--okb:#12351f;--warn:#fbbf24;--warnb:#3a2e0b;--bad:#f87171;--badb:#3d1414;--acc:#7aa2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}
h1{font-size:18px;margin:0}h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:20px 0 8px}
.top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.mut{color:var(--mut)}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px}
.banner{margin-top:12px;padding:14px 16px;border-radius:10px;font-weight:600;font-size:17px}
.ok{background:var(--okb);color:var(--ok)}.warn{background:var(--warnb);color:var(--warn)}.bad{background:var(--badb);color:var(--bad)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.where{font-size:30px;font-weight:700;margin:4px 0}
.pill{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;font-weight:600}
.row{display:flex;justify-content:space-between;padding:3px 0;border-bottom:1px dashed var(--line)}.row:last-child{border:0}
.anc{border-left:5px solid var(--line)}.anc.ok{border-left-color:var(--ok);background:var(--card);color:var(--fg)}
.anc.warn{border-left-color:var(--warn);background:var(--card);color:var(--fg)}.anc.bad{border-left-color:var(--bad);background:var(--card);color:var(--fg)}
.anc h3{margin:0 0 2px;font-size:16px;display:flex;justify-content:space-between;align-items:center}
.room{width:100%;border:1px solid var(--line);background:transparent;color:var(--fg);border-radius:6px;padding:3px 6px;margin:4px 0 8px;font:inherit}
.meter{height:8px;border-radius:4px;background:var(--line);overflow:hidden;margin:6px 0}
.meter i{display:block;height:100%}
.log{max-height:420px;overflow:auto}.ev{display:flex;gap:10px;padding:4px 0;border-bottom:1px solid var(--line)}
.ev .t{flex:none;width:64px}.k-move,.k-attach{color:var(--acc);font-weight:600}.k-detach{color:var(--mut)}
.k-bad{color:var(--bad);font-weight:600}.k-stale,.k-dup{color:var(--warn)}.k-root,.k-mesh{color:var(--ok)}
.k-call{color:var(--acc)}.k-worn{color:var(--warn)}
#fall{position:fixed;inset:0;z-index:9;display:none;align-items:center;justify-content:center;padding:16px;
background:rgba(127,0,0,.55);animation:pulse 1s ease-in-out infinite alternate}
@keyframes pulse{from{background:rgba(127,0,0,.4)}to{background:rgba(185,28,28,.75)}}
#fall .box{background:var(--card);color:var(--fg);border:4px solid var(--bad);border-radius:14px;padding:22px;
max-width:520px;width:100%;text-align:center;box-shadow:0 10px 40px rgba(0,0,0,.4)}
#fall .big{font-size:34px;font-weight:800;color:var(--bad);margin:0 0 6px}
#fall .loc{font-size:26px;font-weight:700;margin:8px 0}
#fall button{font-size:20px;padding:12px 22px;margin-top:14px;background:var(--bad);color:#fff;border:0;border-radius:10px}
.k-fall{color:var(--bad);font-weight:800}
.k-call{color:var(--acc);font-weight:600}
.k-worn{color:var(--warn)}.k-batt{color:var(--acc)}
.calls{display:flex;gap:8px;margin-top:8px}.calls button{flex:1;padding:8px}
.setup{border-left:5px solid var(--acc)}.setup.done{border-left-color:var(--ok)}.setup.bad{border-left-color:var(--bad)}
.setup .big{font-size:20px;font-weight:700;margin:2px 0 6px}.setup .steps{font-size:13px;margin:6px 0 0;padding-left:18px}
.wr input,.wr textarea,.wr select{width:100%;border:1px solid var(--line);background:transparent;color:var(--fg);border-radius:6px;padding:6px 8px;margin:4px 0;font:inherit;box-sizing:border-box}
.wr textarea{min-height:64px}
.setup input{width:100%;border:1px solid var(--line);background:transparent;color:var(--fg);border-radius:6px;padding:6px 8px;margin:6px 0;font:inherit}
.setup .go{width:100%;padding:10px;font-weight:700;background:var(--acc);color:#fff;border:0;border-radius:8px}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:6px;padding:4px 10px;cursor:pointer}
</style></head><body><main>
<div class="top"><h1>SafeNet walk test</h1>
<div><span id="root" class="mut mono"></span> <button id="snd">🔕 sound off</button></div></div>
<div id="notify" class="mut" style="font-size:13px;margin-top:4px"></div>
<div id="banner" class="banner">Waiting for the root…</div>
<div id="fall" role="alertdialog" aria-live="assertive"><div class="box">
<div id="falltitle" class="big">⚠ FALL DETECTED</div><div id="fallwho" class="mut"></div><div id="fallloc" class="loc"></div>
<div id="fallage" class="mut"></div><div id="fallmore" class="mut"></div>
<button id="fallack">Acknowledge — I'm going</button></div></div>
<div id="setupwrap" style="display:none"><h2>Set up new boards</h2><div id="setup" class="grid"></div></div>
<h2>Falls</h2><div id="falls" class="card"></div>
<h2>Wearables</h2><div id="wear" class="grid"></div>
<h2>Wearers and who to call</h2><div class="mut" id="callnote" style="margin:-4px 0 8px"></div><div id="wearers" class="grid"></div>
<h2>Anchors (mesh health)</h2><div id="anc" class="grid"></div>
<h2>Messages at the root</h2><div class="card log" id="log"></div>
<p class="mut" style="font-size:12px">Link RSSI: green ≥ −70 dBm, yellow ≥ −80, red below (a hop stops being usable
around −83). HELLO every 3 s: yellow after 5 s, LOST after 10 s. Type a room name under each anchor; it is saved on the dashboard for every phone and used in the alert call.</p>
</main><script>
const $=id=>document.getElementById(id);
let sound=false, lastBad=new Set(), actx=null;
try{sound=localStorage.getItem('snd')==='1'}catch(e){}
function sndLabel(){$('snd').textContent=sound?'🔔 sound on':'🔕 sound off'}sndLabel();
$('snd').onclick=()=>{sound=!sound;try{localStorage.setItem('snd',sound?'1':'0')}catch(e){}
 if(sound&&!actx)actx=new (window.AudioContext||window.webkitAudioContext)();sndLabel()};
function beep(f){if(!sound||!actx)return;const o=actx.createOscillator(),g=actx.createGain();
 o.frequency.value=f;o.connect(g);g.connect(actx.destination);g.gain.value=.15;o.start();o.stop(actx.currentTime+.25)}
let rooms={},wnames={};
function room(mac){return rooms[mac]||''}
function saveRoom(mac,name){rooms[mac]=name;return fetch('room',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mac,name})}).catch(()=>{})}
// Room names used to live in each browser: hand them to the server once.
function migrateRooms(s){try{for(const a of s.anchors){const old=localStorage.getItem('room:'+a.mac);
 if(old&&!s.rooms[a.mac])saveRoom(a.mac,old);if(old)localStorage.removeItem('room:'+a.mac)}}catch(e){}}
function wlabel(id){return wnames[id]?`${wnames[id]} (Wearable ${id})`:`Wearable ${id}`}
function label(id,mac){const r=room(mac);return (id?'Anchor '+id:mac)+(r?' · '+r:'')}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function health(a){
 const age=a.hello_age;
 if(!a.connected&&(age===null||age>10))return['bad','LOST'];
 if(age===null)return['warn','no HELLO yet'];
 if(age>10)return['bad','LOST'];
 if(age>5)return['warn','late'];
 if(a.rssi!==null&&a.rssi<-80)return['bad','weak link'];
 if(a.rssi!==null&&a.rssi<-70)return['warn','fair link'];
 if(a.q>0)return['warn','backlog'];
 return['ok','healthy'];}
function meter(r){if(r===null)return'';const p=Math.max(0,Math.min(100,(r+95)/50*100));
 const c=r>=-70?'var(--ok)':r>=-80?'var(--warn)':'var(--bad)';return`<div class="meter"><i style="width:${p}%;background:${c}"></i></div>`}
function mmss(s){s=Math.max(0,Math.floor(s));return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')}
// Touch sensor: green "worn", or "not worn" with a timer since it came off
// (yellow, red after not_worn_s). Nothing for wearables without the sensor;
// "—" while no anchor hears it (in a call, or out of range).
function wornRow(w,limit){if(w.worn===undefined||w.worn===null)return'';
 if(!w.worn_fresh)return`<div class="row"><span>Worn</span><span class="mut">— (last: ${w.worn?'worn':'not worn'})</span></div>`;
 if(w.worn)return`<div class="row"><span>Worn</span><span class="pill ok">worn</span></div>`;
 return`<div class="row"><span>Worn</span><span class="pill ${w.worn_for>=limit?'bad':'warn'}">not worn · ${mmss(w.worn_for)}</span></div>`}
// Battery: level, voltage and charger state. Yellow at or below low_batt_pct, red at
// half of it (on battery only); "—" while no anchor hears it.
function battRow(w,low){const b=w.batt;if(!b)return'';
 if(!w.batt_fresh)return`<div class="row"><span>Battery</span><span class="mut">— (last: ${b.pct} %)</span></div>`;
 const v=(b.mv/1000).toFixed(2)+' V';
 if(b.chg==='fault')return`<div class="row"><span>Battery</span><span class="pill bad">charger fault · ${v}</span></div>`;
 const cls=b.chg!=='discharging'?'ok':b.pct<=low/2?'bad':b.pct<=low?'warn':'ok';
 const tag=b.chg==='charging'?' · charging':b.chg==='full'?' · full':'';
 return`<div class="row"><span>Battery</span><span><span class="mut">${v}</span> <span class="pill ${cls}">${b.pct} %${tag}</span></span></div>`}
function ago(s){return s===null||s===undefined?'—':s<60?s.toFixed(0)+' s':(s/60).toFixed(1)+' min'}
let editing=false;
async function tick(){
 let s;try{s=await (await fetch('state')).json()}catch(e){$('banner').className='banner bad';$('banner').textContent='Dashboard server not reachable';return}
 rooms=s.rooms||{};wnames=s.wnames||{};migrateRooms(s);
 $('notify').textContent='Alerts: '+(s.notify||'off');
 $('root').textContent=`${s.port} · ${s.serial_ok?'connected':'NOT connected'} · last line ${ago(s.line_age)} ago · rx ${s.stat.rx||0} dup ${s.stat.dup||0} stale ${s.stat.stale||0}`;
 // banner
 const hs=s.anchors.map(a=>[a,health(a)]);const bad=hs.filter(x=>x[1][0]==='bad'),warn=hs.filter(x=>x[1][0]==='warn');
 let cls='ok',txt=`Mesh healthy · ${hs.length} anchor${hs.length==1?'':'s'} reporting`;
 if(!s.serial_ok||s.line_age===null||s.line_age>12){cls='bad';txt='Root silent: check the root ESP and its USB cable'}
 else if(!hs.length){cls='warn';txt='Root is up, no anchors heard yet'}
 else if(bad.length){cls='bad';txt=bad.map(x=>`${label(x[0].id,x[0].mac)}: ${x[1][1]}`).join(' · ')+' — move it closer to the root or to another anchor'}
 else if(warn.length){cls='warn';txt=warn.map(x=>`${label(x[0].id,x[0].mac)}: ${x[1][1]}`).join(' · ')}
 $('banner').className='banner '+cls;$('banner').textContent=txt;
 const nowBad=new Set(bad.map(x=>x[0].mac));for(const m of nowBad)if(!lastBad.has(m))beep(330);lastBad=nowBad;
 // wearables. In a call the wearable stops beaconing: the root locates it by the
 // call's link instead, at the RSSI last heard before the call.
 const inCall=w=>w.call&&['LIVE','REPAIRING','GRACE'].includes(w.call.phase);
 $('wear').innerHTML=s.wearables.length?s.wearables.map(w=>{const mac=(s.anchors.find(a=>a.id===w.anchor)||{}).mac;
  return`<div class="card"><div class="mut">${esc(wlabel(w.id))}</div>
  <div class="where">${w.state==='attached'?esc(label(w.anchor,mac))+(inCall(w)?' (in call)':''):w.state==='lost'?'not heard by any anchor':'not connected'}</div>
  <div class="row"><span>State</span><span class="pill ${w.state==='attached'?'ok':'warn'}">${w.state}</span></div>
  ${wornRow(w,s.not_worn_s)}
  ${battRow(w,s.low_batt_pct)}
  <div class="row"><span>RSSI at anchor</span><span>${w.rssi??'—'} dBm${inCall(w)?' (before the call)':''}</span></div>
  <div class="row"><span>Heard by</span><span>${w.heard&&w.heard.length?w.heard.map(h=>`A${esc(h.a)} ${h.avg} dBm`).join(', '):'—'}</span></div>
  <div class="row"><span>Since</span><span>${ago(w.age)}</span></div>
  <div class="row"><span>Moves</span><span>${w.moves}</span></div>${callRow(w)}
  <div class="calls"><button data-call="${esc(w.id)}">📞 Call</button><button data-end="${esc(w.id)}">End call</button></div></div>`}).join(''):'<div class="card mut">No wearable seen yet. Power-cycle it near an anchor.</div>';
 // anchors (don't redraw while typing a room name)
 if(!editing){$('anc').innerHTML=hs.map(([a,[c,t]])=>`<div class="card anc ${c}">
  <h3><span>${a.id?'Anchor '+a.id:'Anchor ?'}</span><span class="pill ${c}">${t}</span></h3>
  <div class="mut mono">${a.mac}</div>
  <input class="room" data-mac="${a.mac}" placeholder="room…" value="${esc(room(a.mac))}">
  <div class="row"><span>Link to parent</span><span>${a.rssi??'—'} dBm</span></div>${meter(a.rssi)}
  <div class="row"><span>Last HELLO</span><span>${ago(a.hello_age)} ago</span></div>
  <div class="row"><span>Mesh layer</span><span>${a.layer??'—'}${a.layer>2?' (via another anchor)':''}</span></div>
  <div class="row"><span>Queued / missed / drops</span><span>${a.q} / ${a.gaps} / ${a.disconnects}</span></div>
  <div class="row"><span>nRF frames ok / bad</span><span>${a.uok} / ${a.ubad}</span></div>
  <div class="row"><span>Uptime</span><span>${ago(a.up)}</span></div></div>`).join('')||'<div class="card mut">No anchors yet.</div>';
  document.querySelectorAll('.room').forEach(i=>{i.onfocus=()=>editing=true;
   i.onblur=()=>{editing=false;const v=i.value.trim();if(v!==room(i.dataset.mac))saveRoom(i.dataset.mac,v)};
   i.onkeydown=e=>{if(e.key==='Enter')i.blur()}});}
 // log
 $('log').innerHTML=s.events.map(e=>`<div class="ev"><span class="t mut mono">${new Date(e.wall*1000).toLocaleTimeString()}</span>
  <span class="k-${e.kind}">${esc(e.text)}</span></div>`).join('')||'<span class="mut">Nothing yet.</span>';
 if(s.events.length&&s.events[0].kind==='move'&&s.events[0].wall>(window._lm||0)){window._lm=s.events[0].wall;beep(880)}
 falls(s);
 setup(s.setup||{});
 wearers(s);
}
// Wearers: a name (anyone) and their family's numbers (setup PIN), sn_contacts.py.
let wrEditing=false,wrOpen={};
const SITE_LIST={if_empty:'Site list only if no family numbers',also:'Family, then the site list',never:'Family only'};
function wearers(s){const c=s.contacts||{wearables:{}};if(wrEditing)return;
 const ids=[...new Set([...s.wearables.map(w=>String(w.id)),...Object.keys(c.wearables||{}),...Object.keys(wnames)])]
  .sort((a,b)=>a-b);
 $('callnote').textContent=(c.pin_set?'':'Numbers can be changed once a setup PIN is set on the Pi (python3 tools/sn_contacts.py pin). ')+
  `Site list: ${c.site&&c.site.length?c.site.join(', '):'none'}.`;
 $('wearers').innerHTML=ids.map(id=>{const w=(c.wearables||{})[id]||{numbers:[],site_list:'if_empty',calls:c.site||[]};
  const open=wrOpen[id];
  return`<div class="card wr"><div class="mut">Wearable ${esc(id)}</div>
  <input data-wname="${esc(id)}" placeholder="Wearer's name" value="${esc(wnames[id]||'')}">
  <div class="row"><span>A fall calls</span><span class="${w.calls.length?'':'k-bad'}">${w.calls.length?esc(w.calls.join(' → ')):'nobody!'}</span></div>
  <div class="mut" style="font-size:12px">${esc(SITE_LIST[w.site_list]||w.site_list)}</div>
  ${open?`<textarea data-wnums="${esc(id)}" placeholder="One number per line, in calling order, e.g. +17345550101"></textarea>
  <div class="mut" style="font-size:12px">Now: ${esc(w.numbers.join(', ')||'none')}. Saving replaces them all.</div>
  <select data-wsite="${esc(id)}">${Object.entries(SITE_LIST).map(([k,v])=>`<option value="${k}"${k===w.site_list?' selected':''}>${esc(v)}</option>`).join('')}</select>
  <input data-wpin="${esc(id)}" type="password" inputmode="numeric" autocomplete="off" placeholder="Setup PIN">
  <button class="go" data-wsave="${esc(id)}">Save numbers</button> <button data-wcancel="${esc(id)}">Cancel</button>
  <div class="k-bad" data-wmsg="${esc(id)}"></div>`
  :`<button data-wopen="${esc(id)}" style="margin-top:6px">Change numbers</button>`}</div>`}).join('')
  ||'<div class="card mut">No wearable yet.</div>';
 document.querySelectorAll('#wearers input,#wearers textarea,#wearers select').forEach(i=>{
  i.onfocus=()=>wrEditing=true;i.onblur=()=>setTimeout(()=>{if(!document.activeElement||!document.activeElement.closest('#wearers'))wrEditing=false},200)});
 document.querySelectorAll('[data-wname]').forEach(i=>{const id=i.dataset.wname;
  i.onchange=()=>fetch('wearer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:+id,name:i.value.trim()})});
  i.onkeydown=e=>{if(e.key==='Enter')i.blur()}});
 document.querySelectorAll('[data-wopen]').forEach(b=>b.onclick=()=>{wrOpen[b.dataset.wopen]=1;wearers(s)});
 document.querySelectorAll('[data-wcancel]').forEach(b=>b.onclick=()=>{delete wrOpen[b.dataset.wcancel];wrEditing=false;wearers(s)});
 document.querySelectorAll('[data-wsave]').forEach(b=>b.onclick=async()=>{const id=b.dataset.wsave,q=k=>document.querySelector(`[data-${k}="${id}"]`);
  const r=await fetch('wearer/calls',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:+id,pin:q('wpin').value,
   numbers:q('wnums').value.split(/[\n,;]+/).map(x=>x.trim()).filter(Boolean),site_list:q('wsite').value})});
  if(r.ok){delete wrOpen[id];wrEditing=false;tick()}else q('wmsg').textContent=await r.text()||('error '+r.status)});
}
// Guided setup: boards plugged into the Pi's USB (sn_setup.py).
let setupTyping=false,snames={};
function stitle(b){const r=b.role?b.role[0].toUpperCase()+b.role.slice(1):'Board';
 return{checking:'Checking a new board…',ready:`New ${b.role||'board'} ready to set up`,other:`${r} from another site`,
  already:`${r} ${b.new_id} is already set up`,working:`Setting up ${b.role} ${b.new_id??''}…`,
  done:`✓ ${r} ${b.new_id} is set up`,failed:'Setup failed',no_reply:'Board needs new firmware',
  busy:'Board in use',unsupported:'Not set up here'}[b.state]||b.state}
function sbody(b,site){const id=b.new_id;let h='';
 if(b.state==='ready'||b.state==='other'){
  if(!site)return'<div class="mut">Name this hub first (above).</div>';
  h+=`<div>It will become <b>${esc(b.role)} ${esc(id)}</b> on this hub.</div>`;
  if(b.role==='wearable')h+=`<input data-sname="${esc(b.port)}" placeholder="Who will wear it? (optional)" value="${esc(snames[b.port]||'')}">`;
  if(b.state==='other')h+=`<div class="mut">${esc(b.msg)}. Setting it up here moves it to this hub.</div>`;
  h+=`<button class="go" data-sgo="${esc(b.port)}" data-move="${b.state==='other'?1:0}">${b.state==='other'?'Move it here and set up':'Set up'}</button>`;
  h+=`<div class="mut" style="font-size:12px;margin-top:6px">Keep it plugged in: it restarts once (about 5 s).</div>`}
 else if(b.state==='working')h+='<div class="mut">Keep it plugged in.</div>';
 else if(b.state==='done')h+=`<div>${b.role==='wearable'?'Unplug it and put it on.':'Unplug it and put it in its room.'}</div>`;
 else if(b.state==='already')h+='<div class="mut">Nothing to do. Unplug it whenever you like.</div>';
 else if(b.state==='failed')h+=`<div class="k-bad">${esc(b.msg)}</div><button data-sretry="${esc(b.port)}" style="margin-top:8px">Try again</button>`;
 else if(b.state==='no_reply')h+='<div class="mut">It doesn\'t answer: its firmware is older than guided setup. Flash the current SafeNet image, then plug it in again.</div>';
 else if(b.msg)h+=`<div class="mut">${esc(b.msg)}</div>`;
 if(b.esp&&b.esp.text&&b.state!=='working')h+=`<div class="${b.esp.state==='ok'&&b.esp.mesh?'k-mesh':'mut'}" style="margin-top:6px">ESP32: ${esc(b.esp.text.replace(/^its ESP32 /,''))}</div>`;
 if(b.steps&&b.steps.length)h+='<ol class="steps mut">'+b.steps.map(x=>`<li>${esc(x)}</li>`).join('')+'</ol>';
 return h}
function setup(st){const boards=st.boards||[];
 const need=st.ok&&(boards.length||!st.site);$('setupwrap').style.display=need?'':'none';if(!need||setupTyping)return;
 let h='';
 if(!st.site)h+=`<div class="card setup"><div class="big">Name this hub</div><div class="mut">Boards set up here get this hub's own ID, so they never talk to another home's.</div>
  <input id="sitename" placeholder="e.g. Maple House"><button class="go" id="sitego">Create</button></div>`;
 h+=boards.map(b=>`<div class="card setup ${b.state==='done'||b.state==='already'?'done':['failed','no_reply','busy'].includes(b.state)?'bad':''}">
  <div class="mut mono">${esc(b.port)}${b.board?' · '+esc(b.board):''}${b.fw?' · fw '+esc(b.fw):''}</div>
  <div class="big">${esc(stitle(b))}</div>${sbody(b,st.site)}</div>`).join('');
 $('setup').innerHTML=h;
 document.querySelectorAll('#setup input').forEach(i=>{i.onfocus=()=>setupTyping=true;
  if(i.dataset.sname)i.oninput=()=>snames[i.dataset.sname]=i.value;i.onblur=()=>setTimeout(()=>setupTyping=false,300)})}
async function spost(path,body){try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 if(!r.ok)alert(await r.text()||('Error '+r.status))}catch(e){alert('Dashboard not reachable')}setupTyping=false;tick()}
$('setup').onclick=e=>{const b=e.target.closest('button');if(!b)return;
 if(b.id==='sitego'){const n=$('sitename').value.trim();if(n){b.disabled=true;spost('setup/site',{name:n})}return}
 if(b.dataset.sgo){const i=document.querySelector(`[data-sname="${CSS.escape(b.dataset.sgo)}"]`);b.disabled=true;
  spost('setup/start',{port:b.dataset.sgo,name:i?i.value.trim():'',move:b.dataset.move==='1'});return}
 if(b.dataset.sretry){spost('setup/retry',{port:b.dataset.sretry})}};
// Test only: the root calls a wearable built with CONFIG_SN_REMOTE_CALL (no alert needed).
function callRow(w){const c=w.call;if(!c)return'';const st=c.stat||{};
 const done=['ENDED','CANCELLED','NO_CALL'].includes(c.phase);
 return`<div class="row"><span>Call</span><span class="pill ${c.phase==='LIVE'?'ok':done?'':'warn'}">${esc(c.phase)}${c.anchor?' · A'+c.anchor:''}</span></div>`+
  (done||st.audio===undefined?'':`<div class="row"><span>Audio up / to PC gaps</span><span>${st.audio} / ${st.pi_gaps}</span></div>`)}
$('wear').onclick=async e=>{const b=e.target.closest('button');if(!b)return;
 const path=b.dataset.call?'call/'+b.dataset.call:b.dataset.end?'end/'+b.dataset.end:null;if(!path)return;
 b.disabled=true;try{const r=await fetch(path,{method:'POST'});if(!r.ok)alert('Root not connected')}catch(e){}tick()};
let showing=null;
// Phone relay alerts carry the phone's last known position (it may be missing or old).
function phoneWhere(x){if(x.lat==null||x.lon==null)return'';const q=(+x.lat).toFixed(6)+','+(+x.lon).toFixed(6);
 return` · <a href="https://maps.google.com/?q=${q}" target="_blank" rel="noopener">phone map ±${+x.accuracy_m||'?'} m</a>`}
function falls(s){
 const open=s.alerts.filter(x=>!x.acked),cur=open[open.length-1];
 if(cur){const mac=(s.anchors.find(a=>a.id===cur.anchor)||{}).mac;
  $('falltitle').textContent=cur.kind==='SOS'?'⚠ SOS BUTTON PRESSED':'⚠ FALL DETECTED';
  $('fallwho').textContent=`${wlabel(cur.w)} · ${cur.kind}`;
  $('fallloc').textContent=cur.located?label(cur.anchor,mac):cur.anchor==null&&cur.sources.includes('phone')?'Away from the anchors · heard by the relay phone':'Locating…';
  $('fallage').textContent=`${ago(cur.age)} ago`+(cur.located&&cur.rssi?` · ${cur.rssi} dBm at the anchor`:'');
  $('fallmore').textContent=open.length>1?`+${open.length-1} more unacknowledged`:'';
  $('fall').style.display='flex';showing=cur.n;
  if(Math.floor(cur.age)%3===0)beep(988);
 }else{$('fall').style.display='none';showing=null}
 $('falls').innerHTML=s.alerts.length?s.alerts.slice().reverse().map(x=>{const mac=(s.anchors.find(a=>a.id===x.anchor)||{}).mac;
  return`<div class="row"><span class="k-fall">${esc(x.kind)} · ${esc(wlabel(x.w))} · ${x.located?esc(label(x.anchor,mac)):x.anchor==null&&x.sources.includes('phone')?'via relay phone':'locating…'}${phoneWhere(x)}</span>
  <span class="${x.acked?'mut':'k-fall'}">${new Date(x.wall*1000).toLocaleTimeString()} · ${x.cancelled?'cancelled by the wearer':x.acked?'acknowledged':'OPEN'}</span></div>`}).join('')
  :'<span class="mut">No falls.</span>';
}
$('fallack').onclick=async()=>{if(showing===null)return;try{await fetch('ack/'+showing,{method:'POST'})}catch(e){}tick()};
tick();setInterval(tick,700);
</script></body></html>
"""


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path.startswith("/phone/"):
                self.post_phone()
                return
            m = re.fullmatch(r"/(call|end)/(\d+)", self.path)
            if m:
                ok = state.command(f"{m[1]} {m[2]}")
                with state.lock:
                    state.event("call", f"{'Calling' if m[1] == 'call' else 'Ending the call with'} Wearable {m[2]}"
                                if ok else "Root not connected: command not sent")
                self.send_response(204 if ok else 503)
                self.end_headers()
                return
            if self.path == "/room":
                self.post_room()
                return
            if self.path in ("/wearer", "/wearer/calls"):
                self.post_wearer()
                return
            if self.path.startswith("/setup/"):
                self.post_setup()
                return
            m = re.fullmatch(r"/ack/(\d+)", self.path)
            if not m:
                self.send_error(404)
                return
            with state.lock:
                for x in state.alerts:
                    if x["n"] == int(m[1]) and not x["acked"]:
                        x["acked"] = time.time()
                        state.event("root", f"{x['kind']} of Wearable {x['w']} acknowledged")
            self.send_response(204)
            self.end_headers()

        def post_phone(self):
            """The relay phone app's webhook (android-app, AlertSender.json):
            {"type": "alert"|"cancel"|"test", "source": "phone", "wearable": 91,
             "kind": "FALL"|"SOS", "event_seq": 155, "rssi": -70, "battery_pct": 80,
             "lat": .., "lon": .., "accuracy_m": ..}. For "cancel", kind is the
            cancelled alert's and event_seq the green press's own. A wrong or
            missing token gets the same 404 as any unknown path."""
            try:
                with open(PHONE_TOKEN_PATH) as f:
                    token = f.read().strip()
            except OSError:
                token = ""
            given = self.path[len("/phone/"):].split("?", 1)[0]
            if len(token) < 16 or not hmac.compare_digest(given.encode(), token.encode()):
                self.send_error(404)
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 4096:
                    raise ValueError("bad length")
                d = json.loads(self.rfile.read(n))
                typ, kind = d["type"], str(d.get("kind", ""))
                w, seq = int(d["wearable"]), int(d["event_seq"])
                if typ not in ("alert", "cancel", "test") or not 0 <= w <= 255 \
                        or not 0 <= seq <= 0xFFFF or kind not in PHONE_KINDS:
                    raise ValueError("bad field")
                extra = {"phone_rssi": int(d["rssi"]) if "rssi" in d else None}
                if "battery_pct" in d:
                    extra["battery_pct"] = int(d["battery_pct"])
                if "lat" in d and "lon" in d:
                    extra.update(lat=float(d["lat"]), lon=float(d["lon"]),
                                 accuracy_m=int(d.get("accuracy_m", 0)))
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            with state.lock:
                if typ == "test":
                    state.event("msg", f"Relay phone test for Wearable {w}: OK"
                                       + (" (with location)" if "lat" in extra else ""))
                elif typ == "cancel":
                    state.wearer_event(str(w), str(seq), "CANCEL", "phone")
                else:
                    state.wearer_event(str(w), str(seq), kind, "phone", extra)
            self.send_response(204)
            self.end_headers()

        def post_setup(self):
            """Guided setup: /setup/start {"port", "name", "move"}, /setup/retry
            {"port"}, /setup/site {"name"}. 409 with the reason as text when refused."""
            st = state.setup
            if not st or not st.ok:
                self.send_error(404)
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 <= n <= 1024:
                    raise ValueError("bad length")
                d = json.loads(self.rfile.read(n) or b"{}")
                what = self.path[len("/setup/"):]
                if what == "start":
                    why = st.start_setup(str(d["port"]), str(d.get("name", "")), bool(d.get("move")))
                elif what == "retry":
                    st.retry(str(d["port"]))
                    why = ""
                elif what == "site":
                    name = str(d.get("name", "")).strip()
                    if not name:
                        raise ValueError("no name")
                    why = "" if st.create_site(name) else "this hub already has a site"
                else:
                    self.send_error(404)
                    return
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            if why:
                body = why.encode()
                self.send_response(409)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(204)
            self.end_headers()

        def reply(self, code, text=""):
            body = text.encode()
            self.send_response(code)
            if body:
                self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def post_wearer(self):
            """/wearer {"id": 91, "name": "Grandma"}: anyone, like room names.
            /wearer/calls {"id": 91, "pin": "...", "numbers": ["+1734..."],
            "site_list": "if_empty|also|never"}: only with the setup PIN."""
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n > 2048:
                    raise ValueError("too long")
                d = json.loads(self.rfile.read(n))
                wid = int(d["id"])
                if not 64 <= wid <= 254:
                    raise ValueError("bad wearable id")
            except (ValueError, KeyError, TypeError):
                self.reply(400, "bad request")
                return
            try:
                if self.path == "/wearer":
                    name = re.sub(r"[\x00-\x1f]", "", str(d.get("name", ""))).strip()[:40]
                    state.set_wearer(wid, name)
                    with state.lock:
                        state.event("root", f"Wearable {wid} is now " + (f"{name}'s" if name else "unnamed"))
                    self.reply(204)
                    return
                why = state.pin_ok(d.get("pin"))
                if why:
                    self.reply(429 if "try again" in why else 409 if "no setup PIN" in why else 403, why)
                    return
                nums = d.get("numbers") or []
                if not isinstance(nums, list):
                    raise ValueError("numbers must be a list")
                sn_contacts.set_wearable(wid, nums, str(d.get("site_list", "if_empty")), state.contacts)
                with state.lock:
                    state.event("call", f"Wearable {wid}'s numbers changed "
                                        f"({len([x for x in nums if str(x).strip()])} numbers, "
                                        f"site list {d.get('site_list', 'if_empty')})")
            except ValueError as e:
                self.reply(400, str(e))
                return
            except OSError as e:
                self.reply(500, f"cannot save: {e}")
                return
            self.reply(204)

        def post_room(self):
            """{"mac": "00:70:07:ad:7a:20", "name": "kitchen"}; an empty name clears it."""
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n > 1024:
                    raise ValueError("too long")
                d = json.loads(self.rfile.read(n))
                mac, room = str(d["mac"]).lower(), str(d.get("name", "")).strip()[:40]
                if not MAC_RE.fullmatch(mac):
                    raise ValueError("bad mac")
                state.set_room(mac, room)
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            except OSError as e:
                self.send_error(500, f"cannot save names: {e}")
                return
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            if self.path.startswith("/state"):
                body = json.dumps(state.snapshot_all()).encode()
                ctype = "application/json"
            elif self.path in ("/", "/index.html"):
                body = PAGE.encode()
                ctype = "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-p", "--port", default=os.environ.get("SN_PORT") or None,
                    help="root ESP serial port (default: $SN_PORT, else the only /dev/ttyUSB*)")
    ap.add_argument("--http", type=int, default=int(os.environ.get("SN_HTTP", 8080)),
                    help="dashboard port (default: $SN_HTTP, else 8080)")
    ap.add_argument("--names", default=NAMES_PATH, help="room / wearable names file")
    ap.add_argument("--no-alerts", action="store_true", help="no push and no calls (bench work)")
    ap.add_argument("--not-worn-s", type=float, default=float(os.environ.get("SN_NOT_WORN_S", 30)),
                    help="flag a wearable as not worn after this long off the skin "
                         "(default: $SN_NOT_WORN_S, else 30)")
    ap.add_argument("--low-batt-pct", type=int, default=int(os.environ.get("SN_LOW_BATT_PCT", 20)),
                    help="warn when a wearable on battery is at or below this level "
                         "(default: $SN_LOW_BATT_PCT, else 20)")
    ap.add_argument("--no-setup", action="store_true",
                    help="no guided setup of boards plugged into this machine's USB")
    args = ap.parse_args()

    port = args.port
    if not port:
        ports = sorted(glob.glob("/dev/ttyUSB*"))
        if len(ports) != 1:
            sys.exit(f"found {len(ports) or 'no'} /dev/ttyUSB* ports {ports}; pick the root with -p")
        port = ports[0]

    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, time.strftime("walk_%Y-%m-%d_%H%M%S.log"))
    log = open(log_path, "a")

    state = State(port, args.names, args.not_worn_s, args.low_batt_pct)
    if args.no_alerts:
        state.notify = "OFF (--no-alerts)"
    else:
        cfg = sn_alert.Config()
        alerter = sn_alert.Alerter(cfg, state.log, state.alert_view)
        state.on_alert = alerter.submit
        state.notify = cfg.summary()
        state.site_numbers, state.contacts = cfg.to, cfg.contacts

        def line_age():
            with state.lock:
                return time.time() - state.last_line if state.last_line else None
        alerter.watch_root(line_age)
    if not args.no_setup:
        def set_up(role, wid, name):
            with state.lock:
                state.event("root", f"{role.capitalize()} {wid} set up from the dashboard"
                                    + (f" ({name})" if name else ""))
            if role == "wearable" and name:
                state.set_wearer(wid, name)
        state.setup = sn_setup.Setup(on_done=set_up, taken=state.ids_in_use)
        state.setup.start()
    threading.Thread(target=reader, args=(state, log, not args.port), daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", args.http), make_handler(state))

    print(f"Root console: {port}")
    print(f"Alerts:       {state.notify}")
    print(f"Not worn:     flagged after {args.not_worn_s:.0f} s off the skin")
    print(f"Raw log:      {os.path.relpath(log_path)}")
    if state.setup:
        print("Setup:        " + ("boards plugged into USB here" if state.setup.ok
                                  else f"OFF ({state.setup.why_off})"))
    print(f"Dashboard:    http://localhost:{args.http}/")
    for ip in lan_ips():
        print(f"  on a phone: http://{ip}:{args.http}/   (same network; the firewall must allow it)")
    print("Ctrl-C quits.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
