#!/usr/bin/env python3
"""Demo of the SafeNet dashboard with no hardware: a simulated root on a
pseudo-terminal (three anchors, four residents) feeding the real
safenet_dash.py, with its own names, site, setup PIN and phone token in a
temporary folder. Nothing outside that folder is read or written, no serial
port is opened and no alert is pushed or phoned.

    python3 tools/sn_demo.py                 # http://localhost:8090/
    python3 tools/sn_demo.py --http 8091 --scenario fall

Then type in this terminal (+ Enter):
    f <id>   fall          s <id>   SOS            c <id>   wearer presses green
    n <id>   no voice link (CALL NO_VOICE)          w <id>   take off / put on
    b        a new board appears under Setup / goes away
    q        quit
Ids: 64, 91, 93 (starts off the skin), 94 (95 is named but never seen). The setup PIN is 1234.
The simulated root answers the page's Call, End call and Send reminder
buttons like the real one (REMIND ... sent, then REMINDACK, or REMINDFAIL
for a wearable that is off the skin).
"""
import argparse
import json
import os
import pty
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="sn_demo_")
# Before safenet_dash is imported: it reads these at import time.
os.environ["SN_PHONE_TOKEN_FILE"] = os.path.join(TMP, "phone-token")
os.environ["SN_REGISTRY"] = os.path.join(TMP, "provisioning.json")
os.environ["SN_CONTACTS"] = os.path.join(TMP, "contacts.json")
sys.path.insert(0, HERE)
import safenet_dash as dash  # noqa: E402
import sn_contacts  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

ANCHORS = {1: "00:70:07:ad:7a:20", 2: "20:50:0d:17:ff:88", 3: "04:b2:47:54:bd:2c"}
ROOMS = {1: "Living room", 2: "Room 12", 3: "Dining hall"}
NAMES = {"64": "Margaret Lee", "91": "Walter Brooks", "93": "Rosa Martinez",
         "94": "Henry Okafor", "95": "Ada Novak"}
# id: [anchor, rssi, worn, battery %, charger]
WEAR = {64: [1, -58, 1, 82, "discharging"], 91: [2, -66, 1, 14, "discharging"],
        93: [3, -61, 0, 67, "discharging"], 94: [1, -71, 1, 96, "charging"]}


class FakeSetup:
    """Stands in for sn_setup.Setup: the site from the demo registry and, on
    'b', one new wearable plugged in. Never looks at USB."""
    ok = True
    why_off = ""

    def __init__(self):
        self.board = None

    def site(self):
        company, name = dash.load_site(os.environ["SN_REGISTRY"])
        return {"company": f"0x{company:04X}", "name": name, "boards": 9}

    def snapshot(self):
        return {"ok": True, "site": self.site(), "boards": [self.board] if self.board else []}

    def toggle(self):
        self.board = None if self.board else {
            "port": "/dev/serial/by-id/usb-ZEPHYR_SafeNet_wearable_DEMO-if00", "board": "safenet_wearable",
            "fw": "1.4.0", "role": "wearable", "new_id": 96, "state": "ready", "since": time.time(),
            "msg": "", "steps": []}

    def start_setup(self, port, name, move, want_id=None, force=False):
        b = self.board
        if not b:
            return "that board is gone"
        wid = want_id or b["new_id"]
        if wid in WEAR and not force:
            return (f"confirm: The hub has heard a wearable {wid} recently. If that was this board "
                    "before a reset, go ahead; if it is another board, the two will be mixed up.")
        b.update(state="working", new_id=wid,
                 steps=[f"Giving it wearable ID {wid} and company 0xFFFE", "Making its voice key"])

        def finish():
            time.sleep(3)
            b.update(state="done", steps=b["steps"] + [f"It restarted and reports ID {wid}: done"])
        threading.Thread(target=finish, daemon=True).start()
        return ""

    def factory_reset(self, port):
        b = self.board
        if not b:
            return "that board is gone"
        b.update(state="working", resetting=True, steps=["Erasing its settings"])

        def finish():
            time.sleep(3)
            b.update(state="ready", resetting=False, id=64, new_id=96,
                     steps=b["steps"] + ["Done: it is back to factory settings (wearable 64, not set up)"])
        threading.Thread(target=finish, daemon=True).start()
        return ""

    def forget(self, role, wid):
        pass

    def rename_site(self, name):
        with open(os.environ["SN_REGISTRY"]) as f:
            d = json.load(f)
        d["name"] = name
        with open(os.environ["SN_REGISTRY"], "w") as f:
            json.dump(d, f)
        return True

    def retry(self, port):
        pass

    def create_site(self, name):
        return False


class Root:
    """The simulated root ESP: writes its console lines into a pty and reads
    the dashboard's commands from it."""

    def __init__(self):
        self.master, slave = pty.openpty()
        self.path = os.ttyname(slave)
        self.t0 = time.monotonic()
        self.lock = threading.Lock()
        self.seq = {w: 100 for w in WEAR}
        self.rseq = 0
        self.calls = {}  # wid -> stream

    def send(self, line):
        with self.lock:
            os.write(self.master, f"SN t={time.monotonic() - self.t0:.1f} {line}\r\n".encode())

    def raw(self, line):
        with self.lock:
            os.write(self.master, (line + "\r\n").encode())

    def run(self):
        threading.Thread(target=self.beacons, daemon=True).start()
        threading.Thread(target=self.commands, daemon=True).start()

    def beacons(self):
        for w, (a, rssi, *_rest) in WEAR.items():
            self.send(f"LOC FOUND w={w} a={a} from=0 rssi={rssi} mac={ANCHORS[a]}")
        while True:
            up = int(time.monotonic() - self.t0)
            for a, mac in ANCHORS.items():
                self.send(f"HELLO mac={mac} a={a} layer={2 if a < 3 else 3} rssi={-52 - 6 * a} q=0 "
                          f"up={up + 3600 * a} uok={up * 3} ubad=0")
            for w, (a, rssi, worn, pct, chg) in WEAR.items():
                if w in self.calls:
                    continue  # a wearable in a call doesn't beacon
                mv = 3300 + pct * 9
                self.send(f"SIGHT w={w} a={a} avg={rssi} max={rssi + 4} n=5 seq=0 worn={worn} "
                          f"batt={pct} vbat={mv} chg={chg}")
            self.raw(f"STAT role=ROOT rx={up * 7} dup={up // 9} stale=0")
            time.sleep(1)

    def commands(self):
        buf = b""
        while True:
            try:
                chunk = os.read(self.master, 1024)
            except OSError:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self.command(line.decode(errors="replace").strip())

    def command(self, line):
        p = line.split()
        if len(p) >= 2 and p[0] == "call":
            self.call(int(p[1]), "REMOTE")
        elif len(p) >= 2 and p[0] == "end":
            self.end_call(int(p[1]), "ENDED")
        elif len(p) == 3 and p[0] == "remind":
            threading.Thread(target=self.remind, args=(int(p[1]), int(p[2])), daemon=True).start()

    def remind(self, w, rid):
        self.rseq += 1
        seq = self.rseq
        time.sleep(0.3)
        self.send(f"REMIND w={w} id={rid} seq={seq} sent")
        if w in WEAR and WEAR[w][2]:
            time.sleep(2.5)
            self.send(f"REMINDACK w={w} seq={seq} a={WEAR[w][0]}")
        else:
            time.sleep(6)  # the real root waits 60 s
            self.send(f"REMINDFAIL w={w} seq={seq}")

    def call(self, w, kind):
        if w not in WEAR:
            return
        a = WEAR[w][0]
        stream = len(self.calls) + 1
        self.calls[w] = stream
        self.send(f"CALL GRACE w={w} a={a} stream={stream} kind={kind}")

        def live():
            time.sleep(2)
            if self.calls.get(w) != stream:
                return
            self.send(f"CALL LIVE w={w} a={a} stream={stream} kind={kind}")
            n = 0
            while self.calls.get(w) == stream:
                n += 1
                self.send(f"CALLSTAT w={w} stream={stream} audio={n * 50} pi_rx={n * 50 - n // 7} "
                          f"pi_gaps={n // 7} wear_rx={n * 50} wear_miss={n // 11}")
                time.sleep(1)
        threading.Thread(target=live, daemon=True).start()

    def end_call(self, w, phase):
        stream = self.calls.pop(w, None)
        if stream is not None or phase == "NO_VOICE":
            self.send(f"CALL {phase} w={w} a={WEAR.get(w, [0])[0]} stream={stream or 0} kind=FALL")

    def alert(self, w, kind):
        self.seq[w] += 1
        a, rssi = WEAR[w][0], WEAR[w][1]
        self.send(f"ALERT w={w} seq={self.seq[w]} kind={kind} a={a} rssi={rssi}")
        time.sleep(0.5)
        self.send(f"ALERTAT w={w} seq={self.seq[w]} a={a} rssi={rssi} mac={ANCHORS[a]}")


def setup_files():
    names = {"rooms": {ANCHORS[a]: r for a, r in ROOMS.items()}, "wearables": NAMES}
    with open(os.path.join(TMP, "names.json"), "w") as f:
        json.dump(names, f)
    with open(os.environ["SN_REGISTRY"], "w") as f:
        json.dump({"company": 0xFFFE, "company_hex": "0xFFFE", "name": "Maple House", "devices": []}, f)
    sn_contacts.set_pin("1234", os.environ["SN_CONTACTS"])
    sn_contacts.set_wearable(64, ["+17345550101", "+17345550102"], "if_empty", os.environ["SN_CONTACTS"])
    sn_contacts.set_wearable(91, ["+17345550177"], "also", os.environ["SN_CONTACTS"])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--http", type=int, default=8090)
    ap.add_argument("--scenario", choices=("idle", "fall", "sos", "novoice"), default="idle",
                    help="state to reach a few seconds after start (for screenshots)")
    ap.add_argument("--not-worn-s", type=float, default=15, help="NOT WORN after this long off the skin")
    ap.add_argument("--no-input", action="store_true", help="don't read commands from stdin")
    ap.add_argument("--board", action="store_true", help="start with a new wearable plugged in")
    args = ap.parse_args()

    setup_files()
    root = Root()
    state = dash.State(root.path, os.path.join(TMP, "names.json"), not_worn_s=args.not_worn_s, low_batt_pct=20)
    state.notify = "OFF (demo)"
    state.http_port = args.http
    state.contacts = os.environ["SN_CONTACTS"]
    state.site_numbers = ["+17345550199"]
    setup = FakeSetup()
    state.setup = setup
    if args.board:
        setup.toggle()
    log = open(os.path.join(TMP, "root.log"), "a")
    threading.Thread(target=dash.reader, args=(state, log, False), daemon=True).start()
    time.sleep(0.5)  # let the reader open the pty first
    root.run()
    server = ThreadingHTTPServer(("0.0.0.0", args.http), dash.make_handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"SafeNet demo: http://localhost:{args.http}/   (files in {TMP}, setup PIN 1234)", flush=True)

    def scenario():
        time.sleep(3)
        if args.scenario == "fall":
            root.alert(91, "FALL")
        elif args.scenario == "sos":
            root.alert(64, "SOS")
        elif args.scenario == "novoice":
            root.alert(93, "FALL")
            time.sleep(1)
            root.end_call(93, "NO_VOICE")
    threading.Thread(target=scenario, daemon=True).start()

    if args.no_input:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return
    for line in sys.stdin:
        p = line.split()
        if not p:
            continue
        if p[0] == "q":
            break
        if p[0] == "b":
            setup.toggle()
            continue
        try:
            w = int(p[1])
            if w not in WEAR:
                raise ValueError
        except (IndexError, ValueError):
            print("which wearable? 64, 91, 93 or 94")
            continue
        if p[0] in ("f", "s"):
            root.alert(w, "FALL" if p[0] == "f" else "SOS")
        elif p[0] == "c":
            root.seq[w] += 1
            root.send(f"ALERT w={w} seq={root.seq[w]} kind=CANCEL a={WEAR[w][0]} rssi={WEAR[w][1]}")
        elif p[0] == "n":
            root.end_call(w, "NO_VOICE")
        elif p[0] == "w":
            WEAR[w][2] ^= 1
            print(f"{w}: {'worn' if WEAR[w][2] else 'not worn'}")


if __name__ == "__main__":
    main()
