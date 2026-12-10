#!/usr/bin/env python3
"""SafeNet caregiver dashboard.

Reads the root ESP's console (safenet-root) and serves a live page: one card
per resident (wearable) with where they are and whether they need help, a
full-screen alert for a new fall or SOS, guided setup, and a System tab with
the health of every anchor's mesh link and every message the root receives.
Open it in a browser on this PC, a tablet at the nurse station, or a phone on
the same network.

The page is static files in tools/dash/ (index.html, app.css, app.js and a
vendored QR generator), served as they are: no build step, nothing fetched
from the internet. It polls GET /state every 0.7 s.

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
chg=<state> on every SIGHT. The page shows a battery icon with 0-4 bars
(dash/vendor/battery-icons.js), not a percentage: the ADC and the cell curve
are too rough for one (low at or below --low-batt-pct, $SN_LOW_BATT_PCT,
default 20; the % and voltage are in the icon's tooltip and the System tab). The log gets a line when it goes low on
battery ("under 20 %"), when charging starts or finishes, and on a charger
fault. The level comes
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

Reminders: the resident's panel has Send reminder buttons (meds, phone,
nurse station). POST /remind/<wid> {"id": 1|2|3} types "remind <wid> <id>" on
the root console; the root answers REMIND ... sent, then REMINDACK (the
wearable played it) or REMINDFAIL (no ack in 60 s), which the page shows as
wearables[].remind {id, seq, status, t}: status requested / sent / played /
failed, t the wall-clock time of the last change.

Calls: CALL NO_VOICE means the alert went out but the voice link is too weak
for a call: final for the call (call.final), while the alert stays open.

Phone app QR (Setup tab): GET /setup/phone-qr?pin=<setup PIN> returns
{"uri": "safenet://setup?u=..&c=..&s=..&w=.."} for the Android relay app: the
webhook URL with the phone token (created if missing), the site's company ID
and name (~/.safenet/provisioning.json) and the wearers. The webhook's base is
$SN_PUBLIC_URL (the Cloudflare tunnel's https://safenet.<domain>), else
http://<this machine's LAN IP>:<http port>. Same PIN lockout as the numbers.
The QR is a snapshot, so the app also asks GET /phone/<token>/wearers (the
tunnel passes it) for the current list: {"company", "site", "wearers": [{"id",
"name"}]}, wearables heard, named or set up here. Wrong token: 404.

Setup cards: the user can choose the board's number ("id" in /setup/start;
an ID another board has, or a wearer name another wearable has, is refused
with 409: the page turns that box red first), and Factory reset
(/setup/reset) sends SN ERASE and drops the board from the registry.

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
import secrets
import socket
import subprocess
import sys
import fcntl
import struct
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlsplit

import sn_alert
import sn_contacts
import sn_schedule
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
# The site's company ID and name (provision/safenet_provision.py's registry).
REGISTRY_PATH = os.path.expanduser(os.environ.get("SN_REGISTRY", "~/.safenet/provisioning.json"))
# The page: static files, served as they are.
DASH_DIR = os.path.join(HERE, "dash")
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
                ".png": "image/png", ".ico": "image/x-icon"}
# Call phases after which there is no call any more. NO_VOICE: the alert went
# out but the voice link is too weak; the alert itself stays open.
CALL_FINAL = {"ENDED", "CANCELLED", "NO_CALL", "NO_VOICE"}
# Reminder clips the page can send (the same numbers on the wire and the root
# console; 16 = NO_VOICE is the root's own, during an alarm).
REMIND_IDS = {1: "meds", 2: "phone", 3: "station", 4: "water"}
# The wearable repeats a played reminder every 2 min until green
# (CONFIG_SN_REMIND_REPEAT_S, _FOR_S = 15 min). Not confirmed by then, plus a
# margin for the beacon to carry it: the nurse is asked to call the resident.
REMIND_CONFIRM_S = 15 * 60 + 90
NTFY_DEFAULT = "https://ntfy.sh"

PIN_TRIES, PIN_LOCK_S = 5, 300
# The phone page (/setup/phone?k=) for cameras that won't open a safenet://
# link: its key is issued by the PIN-protected /setup/phone-qr, lasts this long.
PAGE_KEY_S = 600  # wrong setup PINs before a lock, and its length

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
    # anchor_rooms (anchor ID -> room) is for sn_pc_call.py, which knows the
    # anchor's ID but not its MAC; rooms (MAC -> room) is the page's own.
    return {"rooms": {k.lower(): str(v) for k, v in d.get("rooms", {}).items()},
            "anchor_rooms": {str(k): str(v) for k, v in d.get("anchor_rooms", {}).items()},
            "wearables": {str(k): str(v) for k, v in d.get("wearables", {}).items()},
            # Every wearable this hub has heard (anchors or a phone alert), with
            # when it was first heard; only a Factory reset or Remove takes one
            # out. The heard list itself is lost on a restart, and a wearable
            # away from the anchors is the one the relay phone must keep watching.
            "seen": {str(k): float(v) for k, v in d.get("seen", {}).items() if str(k).isdigit()},
            # Wearables removed or factory reset here, with when: hidden even while
            # a board still beacons that number (a bench build keeps its built-in
            # ID after a reset), until it is set up again or raises a fall/SOS.
            "removed": {str(k): float(v) for k, v in d.get("removed", {}).items() if str(k).isdigit()}}


class NameTaken(ValueError):
    """A name another anchor or wearable already has (the text is for the user)."""


def same_name(name):
    """A name as compared for clashes: case, and spaces at the ends or doubled,
    don't make two names different."""
    return " ".join(str(name or "").split()).casefold()


def save_names(path, names):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(names, f, indent=1, sort_keys=True)
    os.replace(tmp, path)  # a power cut never leaves half a file


def bars(pct):
    """0-4 battery bars, as the page's icon draws them (battLevel in
    dash/vendor/battery-icons.js): 0-5 % none, then a bar per 25 %."""
    return 0 if pct <= 5 else min(4, -(-pct // 25))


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
        self.remind_oks = set()  # (w, seq) of REMIND_OK events already handled
        self.schedule = sn_schedule.DEFAULT_PATH  # each resident's reminder times
        self.sched_done_path = sn_schedule.DONE_PATH
        self.sched_done = sn_schedule.load_done(self.sched_done_path)  # slots delivered (or given up)
        self.sched_jobs = {}  # slot key -> {"wid", "id", "t", "last_send"}
        self.setup = None     # sn_setup.Setup: boards on the Pi's USB to set up
        # Wearables forgotten (forget_wearable): not listed even while heard, and
        # the page hides their old alerts' cards. Kept in names["removed"].
        self.removed = set(self.names["removed"])
        self.removed_heard = {}  # removed wid -> when a beacon was last heard under it
        self.contacts = sn_contacts.DEFAULT_PATH  # each wearer's family numbers
        self.site_numbers = []  # TWILIO_TO: never sent to the page unmasked
        self.pin_fails, self.pin_locked_until = 0, 0.0
        self.registry_path = REGISTRY_PATH  # site company ID and name, for the phone QR
        self.http_port = 8080                # for the phone QR's fallback webhook URL
        self.page_keys = {}                  # /setup/phone key -> (uri, expiry)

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
        self.unremove(w)  # a fall or SOS is never hidden, even from a removed wearable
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

    def room_holder(self, mac, room):
        """The anchor (label) that already has room name `room`, other than mac;
        None if free. Two anchors with one name can't be told apart on the page
        or in a fall alert. Call with the lock held."""
        key = same_name(room)
        if not key:
            return None
        for m, r in self.names["rooms"].items():
            if m != mac and same_name(r) == key:
                return self.name(m) if m in self.anchors else f"the anchor {m}"
        return None

    def wearer_holder(self, wids, name):
        """The wearable ID (str) that already has this wearer name, other than
        those in wids; None if free. Call with the lock held."""
        key, skip = same_name(name), {str(w) for w in wids if w is not None}
        if not key:
            return None
        for w, n in self.names["wearables"].items():
            if w not in skip and same_name(n) == key:
                return w
        return None

    def set_room(self, mac, room):
        """Name the room of the anchor with this MAC (empty clears it). Also kept
        by anchor ID in anchor_rooms, for the call bridge, when the ID is known.
        Raises NameTaken if another anchor has the name."""
        with self.lock:
            holder = self.room_holder(mac, room)
            if holder:
                raise NameTaken(f"{holder} is already called \"{room}\": pick another name")
            a = self.anchors.get(mac)
            aid = (a["id"] if a else None) or KNOWN.get(mac)
            if room:
                self.names["rooms"][mac] = room
                if aid and aid != 255:
                    self.names["anchor_rooms"][str(aid)] = room
            else:
                self.names["rooms"].pop(mac, None)
                if aid:
                    self.names["anchor_rooms"].pop(str(aid), None)
            save_names(self.names_path, self.names)

    def set_wearer(self, wid, name):
        """The wearer's name for wearable wid; an empty name clears it. Raises
        NameTaken if another wearable has the name."""
        with self.lock:
            holder = self.wearer_holder([wid], name)
            if holder:
                raise NameTaken(f"Wearable {holder} is already {self.names['wearables'][holder]}'s: "
                                "pick another name")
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
                    "away": x["anchor"] is None and "phone" in x["sources"],
                    # The relay phone's GPS fix, if it sent one (for the push's map link).
                    **{k: x[k] for k in ("lat", "lon", "accuracy_m", "loc_age_s")
                       if x.get(k) is not None}}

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

    def known_wearable(self, wid):
        """wid is named on this hub or set up through it (the registry). Called
        with the lock held."""
        if str(wid) in self.names["wearables"] or str(wid) in self.names["seen"]:
            return True
        try:
            with open(self.registry_path) as f:
                return any(str(x.get("id")) == str(wid) for x in json.load(f).get("devices", [])
                           if x.get("kind") == "nrf" and x.get("role") == "wearable")
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def phone_wearers(self):
        """{wid: name} for the relay phone (QR and /phone/<token>/wearers):
        wearables heard (now or ever: names["seen"]), named, or set up on this
        hub."""
        regd = set()
        try:
            with open(self.registry_path) as f:
                regd = {str(x["id"]) for x in json.load(f).get("devices", [])
                        if x.get("kind") == "nrf" and x.get("role") == "wearable"}
        except (OSError, ValueError, TypeError, KeyError):
            pass
        with self.lock:
            ids = ({k for k in self.wearables if k.isdigit()} | set(self.names["wearables"])
                   | set(self.names["seen"]) | regd)
            return {w: self.names["wearables"].get(w) or f"Wearable {w}" for w in ids}

    def remember_seen(self, now):
        """Adds every wearable heard (or reported by a relay phone's alert) to
        names["seen"], and saves it when that changed. Call under self.lock,
        every few seconds. A removed wearable's old alerts don't bring it back;
        hearing it again does."""
        ids = {k for k in self.wearables if k.isdigit()}
        ids |= {str(x["w"]) for x in self.alerts if str(x["w"]).isdigit()} - self.removed
        new = ids - set(self.names["seen"])
        if new:
            for w in new:
                self.names["seen"][w] = now
            save_names(self.names_path, self.names)

    def forget_wearable(self, wid, why, move_to=None):
        """The hub forgets wearable wid: its name, family numbers, reminder
        times, live entry, and (through guided setup) its registry entry and
        voice key. With move_to (set up again under a new number) the name,
        numbers and times move there instead, unless it already has its own.
        Past alerts stay in the log. If wid is heard again it comes back as
        an unnamed wearable: a board that still beacons is never ignored."""
        wid, to = str(wid), (str(move_to) if move_to is not None else None)
        with self.lock:
            name = self.names["wearables"].pop(wid, None)
            self.names["seen"].pop(wid, None)
            if to and name and to not in self.names["wearables"]:
                self.names["wearables"][to] = name
            save_names(self.names_path, self.names)
            self.wearables.pop(wid, None)
            self.removed.add(wid)
            self.names["removed"][wid] = time.time()
            if to:
                self.unremove(to)
            save_names(self.names_path, self.names)
        c = sn_contacts.remove_wearable(wid, self.contacts)
        if to and c and to not in sn_contacts.load(self.contacts)["wearables"]:
            sn_contacts.set_wearable(to, c["numbers"], c["site_list"], self.contacts)
        try:
            sched = sn_schedule.load(self.schedule)
        except (OSError, ValueError):
            sched = {}
        if wid in sched:
            items = sched.pop(wid)
            if to and items and not sched.get(to):
                sched[to] = items
            sn_schedule.save(sched, self.schedule)
        if self.setup and self.setup.ok and not to:
            self.setup.forget("wearable", int(wid))
        with self.lock:
            self.event("root", f"Wearable {wid} {why}: " + (
                f"its name and numbers moved to Wearable {to}" if to else
                "the hub forgot it (name, numbers, reminders, call key)"))

    def forget_anchor(self, aid, why):
        """A factory reset anchor no longer has number aid. Its ESP32 left the
        mesh, so no HELLO will say so: drop the number here, or ids_in_use()
        blocks it until the dashboard restarts. A live anchor that really has
        aid says so again in its next HELLO (3 s)."""
        with self.lock:
            for a in self.anchors.values():
                if a["id"] == aid:
                    a.update(id=None, connected=False)
            self.event("root", f"Anchor {aid} {why}: its number is free")

    def unremove(self, wid):
        """wid is a wearable of this hub again (set up, or it raised an alarm).
        Call with the lock held."""
        wid = str(wid)
        self.removed.discard(wid)
        self.removed_heard.pop(wid, None)
        if self.names["removed"].pop(wid, None) is not None:
            save_names(self.names_path, self.names)

    def ids_in_use(self, role):
        """IDs of the anchors (HELLO, inventory) or wearables this page knows,
        for guided setup: a factory board's build ID may already be on the mesh."""
        with self.lock:
            if role == "anchor":
                return {a["id"] for a in self.anchors.values() if a["id"] and a["id"] != 255}
            # A removed number still on the air is in use too: hidden, not free.
            now = time.time()
            return {int(w) for w in self.wearables if str(w).isdigit()} | {
                int(w) for w, t in self.removed_heard.items() if now - t < 60}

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
            if kv.get("w") in self.removed and kind in (
                    "ATTACH", "MOVE", "DETACH", "LOC", "SIGHT", "WHERE", "ALERTAT",
                    "REMIND", "REMINDACK", "REMINDFAIL"):
                # Removed or factory reset here: the board may still beacon the
                # number, but it isn't listed until set up again (or a fall/SOS).
                if kind not in ("WHERE", "ALERTAT"):
                    self.removed_heard[kv["w"]] = now
                if kind in ("ATTACH", "MOVE") and "mac" in kv:
                    self.anchor(kv["mac"])["id"] = int(kv["a"].split("->")[-1])
                return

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
                         rssi=int(kv["rssi"]), since=now, seen=now)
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
                    w.update(anchor=aid, state="attached", rssi=int(kv["rssi"]), since=now, seen=now)
                    if what == "MOVED":
                        self.event("move", f"Wearable {kv['w']} moved Anchor {kv['from']} → Anchor {aid}  ({kv['rssi']} dBm)")
                    else:
                        self.event("attach", f"Wearable {kv['w']} found at Anchor {aid}  ({kv['rssi']} dBm)")
            elif kind == "SIGHT":
                # Live RSSI per anchor; the location itself only changes on LOC.
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                heard = w.setdefault("heard", {})
                heard[kv["a"]] = {"avg": int(kv["avg"]), "n": int(kv["n"]), "wall": now}
                w["seen"] = now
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
                # The root reports every wearable heard since its boot until it
                # reboots, so a not-located one (a=0) that this hub neither lists
                # nor knows (named or set up) is a board that went silent under
                # that number (set up again under a new one, or removed): it must
                # not come back as a lost wearable.
                aid = int(kv["a"])
                if not aid and kv["w"] not in self.wearables and not self.known_wearable(kv["w"]):
                    return
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                if "since" not in w:
                    if aid:
                        w.update(anchor=aid, state="attached", rssi=int(kv["rssi"]), since=now)
                        self.event("attach", f"Wearable {kv['w']} at Anchor {aid}  ({kv['rssi']} dBm, from WHERE)")
                    else:
                        w.update(state="lost", since=now)
            elif kind == "STALE":
                self.event("stale", "Ignored late " + m["rest"])
            elif kind == "DUP":
                self.event("dup", "Duplicate dropped: " + m["rest"])
            elif kind == "ALERT" and kv.get("kind") == "REMIND_OK":
                self.remind_ok(kv["w"], kv["seq"], now)
            elif kind == "ALERT" and kv.get("kind", "FALL") not in ("FALL", "SOS", "CANCEL"):
                # An event kind this dashboard doesn't know (kind=? from an older
                # root): never an alarm, and never a call to the family.
                self.event("msg", f"Wearable {kv.get('w')}: event {kv.get('kind')} (seq {kv.get('seq')}), ignored")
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
                    w["since"] = w["seen"] = now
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
                # NO_VOICE (alert sent, voice link too weak) is final for the
                # call, but the alert stays open until someone acknowledges it.
                phase = m["rest"].split()[0]
                w = self.wearables.setdefault(kv["w"], {"moves": 0})
                w["call"] = {"phase": phase, "anchor": int(kv.get("a", 0)), "stream": kv.get("stream"),
                             "kind": kv.get("kind"), "wall": now, "stat": {},
                             "final": phase in CALL_FINAL}
                where = f" at Anchor {kv['a']}" if kv.get("a", "0") != "0" else ""
                if phase == "NO_VOICE":
                    self.event("bad", f"No voice link to Wearable {kv['w']}{where}: "
                                      "help was told, but no call is possible. Go in person."
                               + (f" (reason {kv['reason']})" if kv.get("reason", "0") != "0" else ""))
                else:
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
            elif kind in ("REMIND", "REMINDACK", "REMINDFAIL") and "w" in kv:
                self.remind_line(kind, kv, now)

    def remind(self, wid, rid, slot=None):
        """Send reminder rid (REMIND_IDS) to wearable wid. Call under self.lock.
        slot: the schedule slot's key when the schedule sent it. False if the
        root isn't connected."""
        ok = self.command(f"remind {wid} {rid}")
        if ok:
            w = self.wearables.setdefault(str(wid), {"moves": 0})
            w["remind"] = {"id": rid, "seq": None, "status": "requested", "t": time.time(), "slot": slot}
            self.event("msg", f"Reminder ({REMIND_IDS.get(rid, rid)}) to Wearable {wid}: "
                              + ("sending (schedule)" if slot else "sending"))
        else:
            self.event("bad", "Root not connected: reminder not sent")
        return ok

    def remind_line(self, kind, kv, now):
        """REMIND w= id= seq= sent / REMINDACK w= seq= a= / REMINDFAIL w= seq=."""
        wid = kv["w"]
        w = self.wearables.setdefault(wid, {"moves": 0})
        r = w.get("remind")
        seq = int(kv["seq"]) if "seq" in kv else None
        if kind == "REMIND":
            rid = int(kv.get("id", 0))
            slot = r.get("slot") if r and r.get("status") == "requested" and r.get("id") == rid else None
            w["remind"] = {"id": rid, "seq": seq, "status": "sent", "t": now, "slot": slot}
            self.event("msg", f"Reminder ({REMIND_IDS.get(rid, rid)}) to Wearable {wid} sent (seq {seq})")
            return
        if not r or (r.get("seq") is not None and r["seq"] != seq):
            # An ack or a failure for a reminder this page didn't see go out
            # (the dashboard restarted, or an older one): log it only.
            self.event("msg", f"Reminder seq {seq} to Wearable {wid}: "
                              + ("played" if kind == "REMINDACK" else "not acknowledged"))
            return
        what = REMIND_IDS.get(r["id"], r["id"])
        if kind == "REMINDACK":
            if r.get("status") in ("played", "confirmed", "missed"):
                return  # every anchor that hears the beacon acks it
            r.update(seq=seq, status="played", t=now, played=now, a=int(kv["a"]) if "a" in kv else None)
            self.event("msg", f"Reminder ({what}) played on Wearable {wid}"
                              + (f" (via Anchor {kv['a']})" if "a" in kv else ""))
        else:
            r.update(seq=seq, status="failed", t=now)
            self.event("bad", f"Reminder ({what}) to Wearable {wid} not acknowledged in 60 s")

    def remind_ok(self, wid, seq, now):
        """ALERT kind=REMIND_OK: the wearer pressed green for the reminder that
        was repeating. Every relaying anchor reports it: once per (w, seq)."""
        if (wid, seq) in self.remind_oks:
            return
        self.remind_oks.add((wid, seq))
        w = self.wearables.setdefault(wid, {"moves": 0})
        r = w.get("remind")
        what = REMIND_IDS.get(r["id"], r["id"]) if r else "?"
        if r and r.get("status") in ("sent", "played", "missed"):
            r.update(status="confirmed", t=now, confirmed=now)
        for x in self.alerts:
            if x["w"] == wid and x["kind"] == "REMINDER" and not x["acked"]:
                x.update(acked=now, cancelled=True)
        self.event("root", f"Wearable {wid} confirmed the {what} reminder (green)")

    def reminder_alert(self, wid, r, why, now):
        """A nurse alert, not a fall: no family calls (on_alert isn't called)."""
        x = {"n": len(self.alerts) + 1, "w": wid, "seq": f"R{r.get('seq')}", "kind": "REMINDER",
             "rid": r["id"], "why": why, "anchor": r.get("a"), "located": bool(r.get("a")),
             "rssi": None, "wall": now, "acked": None, "sources": ["hub"]}
        self.alerts.append(x)
        self.event("bad", f"Wearable {wid}: {REMIND_IDS.get(r['id'], r['id'])} reminder {why}. "
                          "Please call the resident.")

    def remind_tick(self, now):
        """About every 5 s, under self.lock: scheduled reminders, retries, and
        reminders nobody confirmed."""
        try:
            sched = sn_schedule.load(self.schedule)
        except (OSError, ValueError) as e:
            sched = {}
            if not getattr(self, "_sched_err", None):
                self.event("bad", f"Reminder schedule unreadable: {e}")
            self._sched_err = str(e)
        else:
            self._sched_err = None
        changed = False
        due = {k: (wid, rid, t) for k, wid, rid, t in sn_schedule.due(sched, now, self.sched_done)}
        for k, (wid, rid, t) in due.items():
            job = self.sched_jobs.setdefault(k, {"wid": wid, "id": rid, "t": t, "last_send": None})
            r = self.wearables.get(wid, {}).get("remind")
            if r and r.get("slot") == k and r["status"] in ("played", "confirmed", "missed"):
                self.sched_done.add(k)
                changed = True
                continue
            busy = r and r.get("slot") == k and r["status"] in ("requested", "sent")
            if not busy and (job["last_send"] is None or now - job["last_send"] >= sn_schedule.RETRY_S):
                if self.remind(int(wid), rid, slot=k):
                    job["last_send"] = now
        for k, job in list(self.sched_jobs.items()):
            if k in self.sched_done or k in due:
                if k in self.sched_done:
                    del self.sched_jobs[k]
                continue
            # The window closed and the wearable never played it.
            del self.sched_jobs[k]
            self.sched_done.add(k)
            changed = True
            self.reminder_alert(job["wid"], {"id": job["id"], "seq": None},
                                f"scheduled for {time.strftime('%H:%M', time.localtime(job['t']))} "
                                "could not be delivered", now)
        if changed:
            try:
                sn_schedule.save_done(self.sched_done, now, self.sched_done_path)
            except OSError as e:
                self.event("bad", f"Cannot save the reminder schedule state: {e}")
        for wid, w in self.wearables.items():
            r = w.get("remind")
            if r and r.get("status") == "played" and now - r.get("played", r["t"]) >= REMIND_CONFIRM_S:
                r.update(status="missed", t=now)
                self.reminder_alert(wid, r, f"not confirmed in {REMIND_CONFIRM_S // 60} min", now)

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
        """Track the battery from SIGHT lines; log changes, not every report. The
        log, like the page, gives bars or the threshold, not the rough percentage."""
        prev = w.get("batt")
        w["batt"] = {"pct": pct, "mv": mv, "chg": chg, "wall": now}
        if prev is None or prev["chg"] != chg:
            if chg == "charging":
                self.event("batt", f"Wearable {wid} charging")
            elif chg == "full":
                self.event("batt", f"Wearable {wid} fully charged")
            elif chg == "fault":
                self.event("bad", f"Wearable {wid} charger fault ({mv / 1000:.2f} V): check the battery and its temperature")
            elif prev is not None and chg == "discharging":
                self.event("batt", f"Wearable {wid} unplugged ({bars(pct)} of 4 bars)")
        if chg == "discharging" and pct <= self.low_batt_pct and not w.get("low_logged"):
            w["low_logged"] = True
            self.event("bad", f"Wearable {wid} battery low: under {self.low_batt_pct} %")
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
                    dict(w, id=k, age=now - w["since"], seen_age=now - w.get("seen", w["since"]),
                         remind=dict(w["remind"]) if w.get("remind") else None,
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
                "removed": sorted(self.removed - set(self.wearables)),
                # Heard at some time, maybe not since this restart: the page keeps their cards (OFFLINE).
                "known": sorted(self.names["seen"], key=int),
                "notify": self.notify,
                "not_worn_s": self.not_worn_s,
                "low_batt_pct": self.low_batt_pct,
            }

    def snapshot_all(self):
        s = self.snapshot()
        s["setup"] = self.setup.snapshot() if self.setup else {"ok": False, "why": "off", "boards": []}
        company, name = load_site(self.registry_path)
        s["site"] = {"company": f"0x{company:04X}", "name": name} if company else None
        base, how = public_base_how(self.http_port)
        s["phone_base"] = {"url": base, "how": how}
        with self.lock:
            wids = set(self.wearables) | set(self.names["wearables"])
        try:
            s["schedule"] = sn_schedule.load(self.schedule)
        except (OSError, ValueError) as e:
            s["schedule"] = {}
            s["schedule_error"] = str(e)
        try:
            s["contacts"] = sn_contacts.view(self.site_numbers, wids, self.contacts)
        except Exception as e:  # never break the page over the contacts file
            s["contacts"] = {"wearables": {}, "site": [], "pin_set": False, "error": str(e)}
        return s


def phone_token(path=None):
    """The relay phone's webhook token, created (as the deploy README's
    openssl line would: folder 700, file 600) if there is none yet."""
    path = path or PHONE_TOKEN_PATH
    try:
        with open(path) as f:
            tok = f.read().strip()
        if len(tok) >= 16:
            return tok
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.chmod(path + ".tmp", 0o600)
    os.replace(path + ".tmp", path)
    return tok


def load_site(path):
    """(company, name) from provisioning.json, or (0, "") without a site."""
    try:
        with open(path) as f:
            d = json.load(f)
        return int(d.get("company", 0)), str(d.get("name", ""))
    except FileNotFoundError:
        return 0, ""
    except (OSError, ValueError, TypeError) as e:
        print(f"ignoring {path}: {e}", file=sys.stderr)
        return 0, ""


def public_url_path():
    """The address saved from the page (Setup, Phone app), next to the phone token."""
    return os.environ.get("SN_PUBLIC_URL_FILE") or os.path.join(
        os.path.dirname(PHONE_TOKEN_PATH), "public-url")


def public_base_how(http_port=8080):
    """(base, how): where the relay phone reaches this dashboard. how: "saved"
    (set on the page, checked through the tunnel when saved), "env"
    ($SN_PUBLIC_URL), or "lan": http://<this machine's IP>, which only works
    on the same network and breaks when the address changes (DHCP)."""
    try:
        with open(public_url_path()) as f:
            saved = f.read().strip()
        if saved:
            return saved.rstrip("/"), "saved"
    except OSError:
        pass
    env = os.environ.get("SN_PUBLIC_URL", "").strip()
    if env:
        return env.rstrip("/"), "env"
    ips = lan_ips()
    return f"http://{ips[0] if ips else '127.0.0.1'}:{http_port}", "lan"


def public_base(http_port=8080):
    return public_base_how(http_port)[0]


def check_public_url(url, token, timeout=8.0):
    """"" if url reaches this dashboard's phone path (GET <url>/phone/<token>/wearers
    answers 200 with a wearer list), else why not, for the user."""
    try:
        with urllib.request.urlopen(f"{url}/phone/{token}/wearers", timeout=timeout) as r:
            d = json.loads(r.read(65536))
        return "" if isinstance(d, dict) and "wearers" in d else "it answered, but not like this hub"
    except urllib.error.HTTPError as e:
        return (f"it answered {e.code}: " + ("not this hub, or the tunnel doesn't pass /phone/ here"
                                             if e.code == 404 else "the tunnel can't reach the hub"))
    except Exception as e:
        return f"it can't be reached ({getattr(e, 'reason', e)})"


def phone_token_ok(given, path=None):
    """The relay phone's token, checked in constant time. No token file (or a
    short one) turns the /phone/ paths off."""
    try:
        with open(path or PHONE_TOKEN_PATH) as f:
            token = f.read().strip()
    except OSError:
        return False
    return len(token) >= 16 and hmac.compare_digest(given.encode(), token.encode())


def phone_setup_uri(base, token, company, site, wearers, ntfy_topic="",
                    ntfy_server=NTFY_DEFAULT):
    """safenet://setup?u=<webhook URL>&c=<company hex>&s=<site>&w=<wid>:<name>,...
    [&n=<ntfy topic>[&ns=<ntfy server>]] (the contract with the Android app).
    wearers: {wid: name}, in ID order. n: the topic the phone pushes every alert
    to itself (the Pi's NTFY_TOPIC); ns only when the server is not ntfy.sh."""
    enc = lambda x: quote(str(x), safe="")
    ws = ",".join(f"{int(wid)}:{enc(name)}"
                  for wid, name in sorted(wearers.items(), key=lambda kv: int(kv[0])))
    uri = (f"safenet://setup?u={enc(base.rstrip('/') + '/phone/' + token)}"
           f"&c={company:04X}&s={enc(site)}&w={ws}")
    if ntfy_topic:
        uri += f"&n={enc(ntfy_topic)}"
        server = (ntfy_server or NTFY_DEFAULT).rstrip("/")
        if server != NTFY_DEFAULT:
            uri += f"&ns={enc(server)}"
    return uri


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


PHONE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">
<title>SafeNet phone setup</title><style>
body{margin:0;font:18px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f3f5f7;color:#16202a;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:24px;box-sizing:border-box}
@media (prefers-color-scheme:dark){body{background:#0d1215;color:#e5eaee}.box{background:#151b20!important}}
.box{background:#fff;border-radius:18px;padding:32px 26px;max-width:460px;width:100%;text-align:center;
box-shadow:0 10px 30px rgba(0,0,0,.12)}h1{font-size:26px;margin:0 0 8px}p{color:#5b6675;margin:0 0 24px}
a.go{display:block;padding:20px;border-radius:14px;background:#0b6b73;color:#fff;font-weight:700;font-size:22px;
text-decoration:none}code{display:block;margin-top:24px;font-size:12px;word-break:break-all;color:#5b6675;user-select:all}
</style></head><body><div class="box"><h1>SafeNet</h1>
<p>Set up the relay app on this phone. The SafeNet app must be installed.</p>
<a class="go" href="{URI}">Open in SafeNet app</a>
<code>{URI}</code></div></body></html>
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
            m = re.fullmatch(r"/remind/(\d+)", self.path)
            if m:
                self.post_remind(int(m[1]))
                return
            if self.path == "/room":
                self.post_room()
                return
            if self.path in ("/wearer", "/wearer/calls", "/wearer/remove"):
                self.post_wearer()
                return
            if self.path == "/schedule":
                self.post_schedule()
                return
            if self.path == "/setup/public-url":
                self.post_public_url()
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
             "lat": .., "lon": .., "accuracy_m": .., "loc_age_s": ..}. For "cancel", kind is the
            cancelled alert's and event_seq the green press's own. A wrong or
            missing token gets the same 404 as any unknown path."""
            if not phone_token_ok(self.path[len("/phone/"):].split("?", 1)[0]):
                self.send_error(404)
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 4096:
                    raise ValueError("bad length")
                d = json.loads(self.rfile.read(n))
                typ, kind = d["type"], str(d.get("kind", ""))
                if typ == "test":  # the app's Test alert: only type is needed
                    kind = kind if kind in PHONE_KINDS else "SOS"
                    w, seq = int(d.get("wearable", 0)), int(d.get("event_seq", 0))
                else:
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
                    if "loc_age_s" in d:  # app 0.3+: how old the phone's fix is
                        extra["loc_age_s"] = int(d["loc_age_s"])
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            with state.lock:
                if typ == "test":
                    state.event("msg", f"Phone test received from the relay app (Wearable {w})"
                                       + (" with location" if "lat" in extra else ""))
                elif typ == "cancel":
                    state.wearer_event(str(w), str(seq), "CANCEL", "phone")
                else:
                    state.wearer_event(str(w), str(seq), kind, "phone", extra)
            self.send_response(204)
            self.end_headers()

        def post_remind(self, wid):
            """/remind/<wid> {"id": 1|2|3}: meds, phone, nurse station."""
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 256:
                    raise ValueError("bad length")
                rid = int(json.loads(self.rfile.read(n))["id"])
                if rid not in REMIND_IDS or not 64 <= wid <= 254:
                    raise ValueError("bad id")
            except (ValueError, KeyError, TypeError):
                self.reply(400, "bad request")
                return
            with state.lock:
                ok = state.remind(wid, rid)
            self.reply(204 if ok else 503, "" if ok else "root not connected")

        def get_phone_wearers(self, path):
            """GET /phone/<token>/wearers: the relay app keeps its list of
            wearables in step with the hub (the QR is a snapshot). Through the
            tunnel like the webhook; a wrong token gets a 404.
            {"company": "FFFE", "site": "...", "wearers": [{"id": 91, "name": "Alice"}]}"""
            if not phone_token_ok(path[len("/phone/"):-len("/wearers")]):
                self.send_error(404)
                return
            company, site = load_site(state.registry_path)
            if not company:
                self.send_error(404)
                return
            ws = state.phone_wearers()
            body = {"company": f"{company:04X}", "site": site,
                    "wearers": [{"id": int(w), "name": n} for w, n in
                                sorted(ws.items(), key=lambda kv: int(kv[0]))]}
            self.send_body(json.dumps(body).encode(), "application/json")

        def post_public_url(self):
            """/setup/public-url {"url": "https://safenet.example.org", "pin": ...}:
            the address phones use (the QR's webhook base), with the setup PIN.
            Checked first: the hub fetches its own wearer list through it. An
            empty url goes back to $SN_PUBLIC_URL or the LAN address."""
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 1024:
                    raise ValueError("bad length")
                d = json.loads(self.rfile.read(n))
                url = str(d.get("url", "")).strip().rstrip("/")
            except (ValueError, TypeError):
                self.reply(400, "bad request")
                return
            why = state.pin_ok(d.get("pin"))
            if why:
                self.reply(429 if "try again" in why else 409 if "no setup PIN" in why else 403, why)
                return
            if url:
                u = urlsplit(url)
                if u.scheme not in ("http", "https") or not u.hostname or u.query or u.fragment \
                        or u.path not in ("", "/"):
                    self.reply(400, "give just the address, e.g. https://safenet.example.org")
                    return
                try:
                    tok = phone_token()
                except OSError as e:
                    self.reply(500, f"cannot create the phone token: {e}")
                    return
                why = check_public_url(url, tok)
                if why:
                    self.reply(409, f"{url} doesn't reach this hub: {why}. Not saved.")
                    return
            path = public_url_path()
            try:
                if url:
                    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                    with open(path + ".tmp", "w") as f:
                        f.write(url + "\n")
                    os.replace(path + ".tmp", path)
                elif os.path.exists(path):
                    os.remove(path)
            except OSError as e:
                self.reply(500, f"cannot save: {e}")
                return
            with state.lock:
                state.event("msg", f"Phones now reach the hub at {public_base(state.http_port)}"
                            + ("" if url else " (saved address cleared)"))
            self.reply(204)

        def get_phone_qr(self):
            """/setup/phone-qr?pin=<setup PIN> -> {"uri": "safenet://setup?..."}."""
            pin = (parse_qs(urlsplit(self.path).query).get("pin") or [""])[0]
            why = state.pin_ok(pin)
            if why:
                self.reply(429 if "try again" in why else 409 if "no setup PIN" in why else 403, why)
                return
            company, site = load_site(state.registry_path)
            if not company:
                self.reply(409, "this hub has no site yet: create it under Setup first")
                return
            wearers = state.phone_wearers()
            try:
                tok = phone_token()
            except OSError as e:
                self.reply(500, f"cannot create the phone token: {e}")
                return
            ncfg = sn_alert.Config()  # NTFY_TOPIC / NTFY_SERVER, so the phone pushes too
            uri = phone_setup_uri(public_base(state.http_port), tok, company, site, wearers,
                                  ncfg.ntfy_topic, ncfg.ntfy_server)
            # A short-lived key for the plain http page that links to uri, for
            # phone cameras that only show a safenet:// link as text. On the
            # LAN address: the tunnel only passes ^/phone/.
            key = secrets.token_urlsafe(12)
            now = time.time()
            with state.lock:
                state.page_keys = {k: v for k, v in state.page_keys.items() if v[1] > now}
                state.page_keys[key] = (uri, now + PAGE_KEY_S)
                state.event("msg", "Phone app setup code shown (PIN accepted)")
            ips = lan_ips()
            page = f"http://{ips[0] if ips else '127.0.0.1'}:{state.http_port}/setup/phone?k={key}"
            self.send_body(json.dumps({"uri": uri, "page": page, "page_valid_s": PAGE_KEY_S}).encode(),
                           "application/json")

        def get_phone_page(self):
            """/setup/phone?k=<key from /setup/phone-qr>: a big "Open in SafeNet
            app" link to the safenet://setup URI, valid PAGE_KEY_S."""
            key = (parse_qs(urlsplit(self.path).query).get("k") or [""])[0]
            with state.lock:
                hit = state.page_keys.get(key)
            if not key or not hit or hit[1] < time.time():
                self.reply(404, "This setup link has expired. Show a new code on the dashboard (Setup, Phone app).")
                return
            uri = hit[0].replace("&", "&amp;").replace('"', "&quot;")
            body = PHONE_PAGE.replace("{URI}", uri).encode()
            self.send_body(body, "text/html; charset=utf-8")

        def send_body(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def post_setup(self):
            """Guided setup: /setup/start {"port", "name", "move", "id"},
            /setup/retry {"port"}, /setup/reset {"port"} (factory reset),
            /setup/site {"name", "rename"}. 409 with the reason as text when
            refused (a number or wearer name another board has, among others)."""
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
                    want = d.get("id")
                    want = None if want in (None, "") else int(want)
                    port, name = str(d["port"]), " ".join(str(d.get("name", "")).split())[:40]
                    b = st.boards.get(port) or {}
                    with state.lock:
                        # The board keeps its name under its old and its new number.
                        holder = state.wearer_holder([want, b.get("new_id"), b.get("id")], name) \
                            if b.get("role") == "wearable" else None
                        taken = state.names["wearables"].get(holder, name) if holder else ""
                    why = (f"Wearable {holder} is already {taken}'s: pick another name" if holder
                           else st.start_setup(port, name, bool(d.get("move")), want_id=want))
                elif what == "retry":
                    st.retry(str(d["port"]))
                    why = ""
                elif what == "reset":
                    why = st.factory_reset(str(d["port"]))
                    if not why:
                        with state.lock:
                            state.event("msg", f"Factory reset of the board on {d['port']}")
                elif what == "site":
                    name = str(d.get("name", "")).strip()
                    if d.get("rename"):  # an empty name is allowed: the page then shows none
                        why = "" if st.rename_site(name) else "this hub has no site yet"
                    elif not name:
                        raise ValueError("no name")
                    else:
                        why = "" if st.create_site(name) else "this hub already has a site"
                else:
                    self.send_error(404)
                    return
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            if why:
                confirm = why.startswith("confirm: ")
                body = why[len("confirm: "):].encode() if confirm else why.encode()
                self.send_response(412 if confirm else 409)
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
                    try:
                        state.set_wearer(wid, name)
                    except NameTaken as e:
                        self.reply(409, str(e))
                        return
                    with state.lock:
                        state.event("root", f"Wearable {wid} is now " + (f"{name}'s" if name else "unnamed"))
                    self.reply(204)
                    return
                why = state.pin_ok(d.get("pin"))
                if why:
                    self.reply(429 if "try again" in why else 409 if "no setup PIN" in why else 403, why)
                    return
                if self.path == "/wearer/remove":
                    with state.lock:
                        busy = any(str(x["w"]) == str(wid) and not x["acked"] for x in state.alerts)
                        c = state.wearables.get(str(wid), {}).get("call")
                        busy = busy or bool(c and not c.get("final"))
                    if busy:
                        self.reply(409, "it has an open alert or a call: acknowledge or end it first")
                        return
                    state.forget_wearable(wid, "removed from the system")
                    self.reply(204)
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

        def post_schedule(self):
            """/schedule {"id": 91, "pin": "...", "items": [{"at": "08:00", "id": 1}]}:
            replaces the resident's reminder times; only with the setup PIN."""
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not 0 < n <= 4096:
                    raise ValueError("bad length")
                d = json.loads(self.rfile.read(n))
                wid = int(d["id"])
                if not 64 <= wid <= 254:
                    raise ValueError("bad wearable id")
            except (ValueError, KeyError, TypeError):
                self.reply(400, "bad request")
                return
            why = state.pin_ok(d.get("pin"))
            if why:
                self.reply(429 if "try again" in why else 409 if "no setup PIN" in why else 403, why)
                return
            try:
                items = sn_schedule.set_wearable(wid, d.get("items") or [], state.schedule)
            except ValueError as e:
                self.reply(400, str(e))
                return
            except OSError as e:
                self.reply(500, f"cannot save: {e}")
                return
            with state.lock:
                state.event("root", f"Wearable {wid}'s reminder times: "
                            + (", ".join(f"{x['at']} {REMIND_IDS[x['id']]}" for x in items) or "none"))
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
            except NameTaken as e:
                self.reply(409, str(e))
                return
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            except OSError as e:
                self.send_error(500, f"cannot save names: {e}")
                return
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/state":
                self.send_body(json.dumps(state.snapshot_all()).encode(), "application/json")
                return
            if path == "/setup/phone-qr":
                self.get_phone_qr()
                return
            if path.startswith("/phone/") and path.endswith("/wearers"):
                self.get_phone_wearers(path)
                return
            if path == "/setup/phone":
                self.get_phone_page()
                return
            # The page's static files (tools/dash/), nothing outside that folder.
            rel = ("index.html" if path in ("/", "") else
                   "dev.html" if path in ("/dev", "/dev/") else path.lstrip("/"))
            full = os.path.realpath(os.path.join(DASH_DIR, rel))
            ext = os.path.splitext(full)[1]
            if not full.startswith(os.path.realpath(DASH_DIR) + os.sep) or ext not in STATIC_TYPES:
                self.send_error(404)
                return
            try:
                with open(full, "rb") as f:
                    body = f.read()
            except OSError:
                self.send_error(404)
                return
            self.send_body(body, STATIC_TYPES[ext])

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
    state.http_port = args.http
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
            if role == "wearable":
                with state.lock:
                    state.unremove(wid)
                if name:
                    state.set_wearer(wid, name)
        def forgot(role, old, new):
            if role == "wearable":
                state.forget_wearable(old, f"set up again as {new}" if new else "factory reset",
                                      move_to=new)
            elif role == "anchor":
                state.forget_anchor(old, f"set up again as {new}" if new else "factory reset")
        state.setup = sn_setup.Setup(on_done=set_up, taken=state.ids_in_use, on_forget=forgot)
        state.setup.start()
    threading.Thread(target=reader, args=(state, log, not args.port), daemon=True).start()

    def remind_ticker():
        while True:
            time.sleep(5)
            try:
                with state.lock:
                    state.remind_tick(time.time())
                    state.remember_seen(time.time())
            except Exception as e:  # never stop the schedule over one bad tick
                print(f"remind_tick: {e!r}", flush=True)
    threading.Thread(target=remind_ticker, daemon=True).start()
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
