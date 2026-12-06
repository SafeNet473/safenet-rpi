"""Tests for each wearer's family numbers and name (sn_contacts.py, the dashboard's
/wearer endpoints, sn_alert.py's announcement calls, sn_pc_call.py's voice
call) against a fake Twilio. Standard library only:
    python3 tools/test_contacts.py"""
import io
import json
import os
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.parse
import urllib.request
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
A, B, S1, S2 = "+17345550101", "+17345550102", "+18005550001", "+18005550002"

# --- sn_contacts
check("clean_number strips formatting", c.clean_number("+1 (734) 555-0101") == A)
for bad in ("7345550101", "+0123456789", "+1734", "call me", "+1734555010112345"):
    try:
        c.clean_number(bad)
        check(f"refuses {bad!r}", False)
    except ValueError:
        check(f"refuses {bad!r}", True)
check("unknown wearer: the site list", c.numbers_for(91, [S1, S2], CF) == [S1, S2])
c.set_wearable(91, [A, B], "if_empty", CF)
check("family only when they have numbers (if_empty)", c.numbers_for(91, [S1], CF) == [A, B])
c.set_wearable(91, [A, B, A], "also", CF)
check("also: family then site, no repeats", c.numbers_for(91, [S1, B], CF) == [A, B, S1])
c.set_wearable(92, [], "never", CF)
check("never + no numbers: nobody", c.numbers_for(92, [S1], CF) == [])
c.set_wearable(93, [], "if_empty", CF)
check("if_empty + no numbers: site", c.numbers_for(93, [S1], CF) == [S1])
try:
    c.set_wearable(91, [A, "nope"], "if_empty", CF)
    check("a bad number saves nothing", False)
except ValueError:
    check("a bad number saves nothing", c.numbers_for(91, [], CF) == [A, B])
try:
    c.set_wearable(91, [A], "sometimes", CF)
    check("bad site_list refused", False)
except ValueError:
    check("bad site_list refused", True)
try:
    c.set_wearable(91, [f"+1734555{i:04d}" for i in range(6)], "also", CF)
    check("at most 5 numbers", False)
except ValueError:
    check("at most 5 numbers", True)
check("file is mode 600", (os.stat(CF).st_mode & 0o777) == 0o600)
v = c.view([S1], [91, 64], CF)
blob = json.dumps(v)
check("view: masked only", "0101" in blob and A not in blob and S1 not in blob
      and v["wearables"]["91"]["numbers"] == ["…0101", "…0102"])
check("view: wearables seen but not configured are listed", "64" in v["wearables"]
      and v["wearables"]["64"]["calls"] == ["…0001"])
check("no PIN yet", not v["pin_set"] and not c.check_pin("1234", CF))
for bad in ("12", "abcd", "1234567890123"):
    try:
        c.set_pin(bad, CF)
        check(f"PIN {bad!r} refused", False)
    except ValueError:
        check(f"PIN {bad!r} refused", True)
c.set_pin("4321", CF)
check("PIN checks", c.check_pin("4321", CF) and not c.check_pin("4322", CF)
      and not c.check_pin(None, CF) and "4321" not in Path(CF).read_text())

# --- fake Twilio: records who was called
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
       "TWILIO_TO": f"{S1},{S2}", "SN_TWILIO_API": f"http://127.0.0.1:{tw.server_address[1]}",
       "SN_CONTACTS": CF, "SN_CALL_REPEAT_S": "0", "SN_LOCATE_WAIT_S": "0"}

# --- announcement calls (sn_alert)
import sn_alert  # noqa: E402

cfg = sn_alert.Config(env)
log = []
c.set_wearable(91, [A, B], "if_empty", CF)


def alert_for(w, who):
    return lambda n: {"kind": "FALL", "who": who, "place": "the kitchen", "located": True,
                      "acked": False, "w": w}


al = sn_alert.Alerter(cfg, lambda k, t: log.append((k, t)), alert_for("91", "Grandma"))
al._alert(1)
check("fall from 91 calls 91's family, in order", [x[0] for x in calls] == [A, B])
check("the call says the wearer's name", "Grandma" in calls[0][1])
calls.clear()
sn_alert.Alerter(cfg, lambda k, t: log.append((k, t)), alert_for("93", "Grandpa"))._alert(2)
check("93 has none: the site list", [x[0] for x in calls] == [S1, S2])
calls.clear()
log.clear()
sn_alert.Alerter(cfg, lambda k, t: log.append((k, t)), alert_for("92", "Aunt"))._alert(3)
check("92 'never' with none: nobody called, and the log says so",
      not calls and any(k == "bad" and "nobody to call" in t for k, t in log))
check("log lines never hold a whole number", all(A not in t and S1 not in t for _, t in log))
check("summary mentions families, masks the site list",
      "family" in cfg.summary() and S1 not in cfg.summary() and "…0001" in cfg.summary())
calls.clear()

# --- the voice bridge (sn_pc_call): numbers and name per wearer
fake = types.ModuleType("cryptography.hazmat.primitives.ciphers.aead")
fake.AESCCM = object
for name in ("cryptography", "cryptography.hazmat", "cryptography.hazmat.primitives",
             "cryptography.hazmat.primitives.ciphers"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["cryptography.hazmat.primitives.ciphers.aead"] = fake
import sn_pc_call as pc  # noqa: E402

names = T / "names.json"
names.write_text(json.dumps({"rooms": {}, "wearables": {"91": "Grandma"}}))
call = pc.Call.__new__(pc.Call)  # no serial port or audio: only the phone side
call.twilio = pc.Twilio("sip:x@example.com", "alice", env)
call.numbers_file, call.contacts, call.names_file = str(T / "none.txt"), CF, str(names)
out = io.StringIO()
real_stdout, sys.stdout = sys.stdout, out
try:
    n91, n93, n92 = call.numbers(91), call.numbers(93), call.numbers(92)
finally:
    sys.stdout = real_stdout
check("voice call: 91's family", n91 == [A, B])
check("voice call: 93 the site list", n93 == [S1, S2])
check("voice call: 92 nobody", n92 == [])
check("voice call output masks numbers", A not in out.getvalue() and "0101" in out.getvalue())
check("voice call greets by name", call.wearer(91) == "Grandma" and call.wearer(93) == "Wearable 93")
check("Twilio ready without TWILIO_TO", pc.Twilio("sip:x", "alice", dict(env, TWILIO_TO="")).ok)

# --- the dashboard's /wearer endpoints
import safenet_dash as d  # noqa: E402

state = d.State("/dev/null", str(T / "dash_names.json"))
state.contacts, state.site_numbers = CF, [S1]
srv = ThreadingHTTPServer(("127.0.0.1", 0), d.make_handler(state))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"


def post(path, body):
    r = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                               headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(r, timeout=10).status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def snap():
    return json.loads(urllib.request.urlopen(base + "/state", timeout=5).read())


check("name: 204", post("/wearer", {"id": 91, "name": "  Grandma\n"})[0] == 204)
check("name saved and shown", snap()["wnames"].get("91") == "Grandma")
check("empty name clears it", post("/wearer", {"id": 91, "name": ""})[0] == 204 and "91" not in snap()["wnames"])
post("/wearer", {"id": 91, "name": "Grandma"})
check("not a wearable id -> 400", post("/wearer", {"id": 5, "name": "x"})[0] == 400)
s = snap()
check("page JSON: masked numbers only", A not in json.dumps(s) and S1 not in json.dumps(s)
      and s["contacts"]["wearables"]["91"]["calls"] == ["…0101", "…0102"] and s["contacts"]["pin_set"])
good = {"id": 93, "pin": "4321", "numbers": ["+1 734 555 0102"], "site_list": "also"}
code, why = post("/wearer/calls", dict(good, pin="0000"))
check(f"wrong PIN -> 403 ({why})", code == 403 and "wrong PIN" in why)
check("nothing changed", c.numbers_for(93, [S1], CF) == [S1])
code, why = post("/wearer/calls", dict(good, numbers=["12"]))
check(f"bad number -> 400 ({why})", code == 400)
check("right PIN -> 204", post("/wearer/calls", good)[0] == 204)
check("saved: family then site", c.numbers_for(93, [S1], CF) == [B, S1])
for _ in range(d.PIN_TRIES - 1):
    post("/wearer/calls", dict(good, pin="0000"))
code, why = post("/wearer/calls", dict(good, pin="0000"))
check(f"{d.PIN_TRIES} wrong PINs: locked ({why})", code == 429)
check("locked: even the right PIN waits", post("/wearer/calls", good)[0] == 429)
check("the lock is logged", any("wrong setup PINs" in e["text"] for e in snap()["events"]))
state.pin_locked_until = 0
os.remove(CF)
code, why = post("/wearer/calls", good)
check(f"no PIN set -> 409 with how to set one ({why})", code == 409 and "sn_contacts.py pin" in why)
check("page says no PIN", not snap()["contacts"]["pin_set"])
check("page has the family contacts form", b"Family contacts" in urllib.request.urlopen(base + "/app.js", timeout=5).read())

srv.shutdown()
tw.shutdown()
print("all passed" if ok else "FAILED")
sys.exit(0 if ok else 1)
