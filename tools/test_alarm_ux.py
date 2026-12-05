"""Tests for the call wording and the root's NO_VOICE phase: sn_pc_call.py's
opening line and event handling, sn_alert.py's announcement calls when no voice
line opens. Fake Twilio, no serial port or audio. Standard library only:
    python3 tools/test_alarm_ux.py"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
T = Path(tempfile.mkdtemp())
os.environ["SN_CONTACTS"] = str(T / "contacts.json")

import sn_contacts as c  # noqa: E402

ok = True


def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)


CF = str(T / "contacts.json")
A, B, S1 = "+17345550101", "+17345550102", "+18005550001"
c.set_wearable(91, [A, B], "if_empty", CF)

# --- fake Twilio: records who was called and the TwiML
calls = []


class FakeTwilio(BaseHTTPRequestHandler):
    def do_POST(self):
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        calls.append((form["To"][0], form.get("Twiml", [""])[0]))
        self._json({"sid": f"CA{len(calls)}", "status": "queued"})

    def do_GET(self):
        self._json({"status": "completed"})

    def _json(self, d):
        b = json.dumps(d).encode()
        self.send_response(201)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


tw = ThreadingHTTPServer(("127.0.0.1", 0), FakeTwilio)
threading.Thread(target=tw.serve_forever, daemon=True).start()
env = {"TWILIO_ACCOUNT_SID": "ACtest", "TWILIO_AUTH_TOKEN": "x", "TWILIO_FROM": "+15550000000",
       "TWILIO_TO": S1, "SN_TWILIO_API": f"http://127.0.0.1:{tw.server_address[1]}",
       "SN_CONTACTS": CF, "SN_CALL_REPEAT_S": "0", "SN_LOCATE_WAIT_S": "0"}

# --- the voice bridge (sn_pc_call)
fake = types.ModuleType("cryptography.hazmat.primitives.ciphers.aead")
fake.AESCCM = object
for name in ("cryptography", "cryptography.hazmat", "cryptography.hazmat.primitives",
             "cryptography.hazmat.primitives.ciphers"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["cryptography.hazmat.primitives.ciphers.aead"] = fake
import sn_pc_call as pc  # noqa: E402

names = T / "names.json"
names.write_text(json.dumps({"rooms": {}, "wearables": {"91": "Grandma"},
                             "anchor_rooms": {"2": "the kitchen"}}))
STATE = T / "voice_state.json"


def bridge():
    call = pc.Call.__new__(pc.Call)  # no serial port or audio: only the phone side
    call.twilio = pc.Twilio("sip:x@example.com", "alice", env)
    call.numbers_file, call.contacts, call.names_file = str(T / "none.txt"), CF, str(names)
    call.state_file = str(STATE)
    call.sip, call.lock, call.seq = True, threading.Lock(), 0
    call.stream_id = call.wearable_id = call.live_since = call.end_phase = call.dialing = None
    call.live = call.hung_up = False
    call.use_key = lambda w: None
    call.dialled = []
    call.phone = lambda *a: call.dialled.append(a)
    return call


def event(stream, wearable, anchor, kind, phase, reason=0):
    payload = pc.EVENT.pack(stream, wearable, anchor, kind, phase, reason)
    return pc.HDR.pack(pc.PROTO_VER, 0, wearable, pc.T_CALL_EVENT, 1, len(payload)) + payload


def quiet(fn, *a):
    real, sys.stdout = sys.stdout, io.StringIO()
    try:
        return fn(*a)
    finally:
        sys.stdout = real


b = bridge()
check("fall: name and room",
      b.call_text(91, 1, 2) == "This is SafeNet. Grandma may have fallen near the kitchen. "
                               "Connecting you now so you can talk to them.")
check("fall, room unknown: no 'near'",
      b.call_text(91, 1, 3) == "This is SafeNet. Grandma may have fallen. "
                               "Connecting you now so you can talk to them.")
check("SOS: help button",
      b.call_text(93, 2, 2) == "This is SafeNet. Wearable 93 pressed their help button. "
                               "Connecting you now so you can talk to them.")
check("'Speak normally' is gone", "Speak normally" not in Path(pc.__file__).read_text())
calls.clear()
b.twilio.call(A, b.call_text(91, 1, 2))
check("TwiML says the line, then dials baresip",
      calls and "may have fallen near the kitchen" in calls[0][1] and "<Sip>" in calls[0][1])

# LIVE dials (with the anchor, for the room); NO_VOICE does not.
b = bridge()
quiet(b.on_body, event(7, 91, 2, 1, pc.PH_LIVE))
check("LIVE: dials, with the anchor", len(b.dialled) == 1 and b.dialled[0][3] == 2)
time.sleep(0.1)  # the dial thread ran the stub
b = bridge()
quiet(b.on_body, event(8, 91, 2, 1, pc.PH_NO_VOICE, 4))
time.sleep(0.1)
v = json.loads(STATE.read_text())
check("NO_VOICE: no dial", not b.dialled and b.dialing is None and not b.live)
check("NO_VOICE: state file says no_voice", v["state"] == "no_voice" and v["wearable"] == "91")
check("NO_VOICE has a name", pc.PH_NAMES[7] == "NO_VOICE")

# --- announcement calls (sn_alert) after NO_VOICE
import sn_alert  # noqa: E402

cfg = sn_alert.Config(dict(env, SN_VOICE_WAIT_S="5", SN_VOICE_STATE=str(STATE)))
log = []


def alert(n):
    return {"kind": "FALL", "who": "Grandma", "place": "Anchor 2 (kitchen)", "located": True,
            "acked": False, "w": "91"}


def bridge_says(state, delay):
    def go():
        time.sleep(delay)
        STATE.write_text(json.dumps({"wearable": "91", "stream": 9, "state": state,
                                     "t": time.time()}))
    threading.Thread(target=go, daemon=True).start()


STATE.unlink()
calls.clear()
bridge_says("no_voice", 1.0)
sn_alert.Alerter(cfg, lambda k, t: log.append((k, t)), alert)._alert(1)
check("no_voice: announcement calls to the family", [x[0] for x in calls] == [A, B])
check("no_voice: the call says to check in person",
      calls and "could not open a voice line to Grandma. Please check on them in person"
      in calls[0][1])
check("no_voice: logged", any("no voice line" in t for _, t in log))

STATE.unlink()
calls.clear()
bridge_says("answered", 1.0)
sn_alert.Alerter(cfg, lambda k, t: None, alert)._alert(2)
check("voice call answered: no announcement calls", not calls)
check("normal text has no 'could not open'",
      "could not open" not in sn_alert.alert_text(alert(0)))

tw.shutdown()
print("all passed" if ok else "FAILED")
sys.exit(0 if ok else 1)
