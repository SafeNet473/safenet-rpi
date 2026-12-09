"""safenet_dash: two wearables can't share a wearer name and two anchors can't
share a room name (the page turns the box red; the hub refuses with 409).
No hardware needed:
    python3 tools/test_dash_names.py"""
import json, os, sys, tempfile, threading, urllib.request, urllib.error
T = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash as d
from http.server import ThreadingHTTPServer

st = d.State("/dev/null", os.path.join(T, "names.json"))
srv = ThreadingHTTPServer(("127.0.0.1", 0), d.make_handler(st))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

def post(path, body):
    r = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=5) as x:
            return x.status, x.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()

ok = True
def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)

saved = lambda: json.load(open(os.path.join(T, "names.json")))

# --- wearer names
check("name 93 -> 204", post("/wearer", {"id": 93, "name": "Joe"})[0] == 204)
code, why = post("/wearer", {"id": 95, "name": "  joe "})
check("same name on 95 (case, spaces) -> 409 naming 93", code == 409 and "Wearable 93" in why)
check("95 not saved", "95" not in saved()["wearables"])
check("renaming 93 to its own name again -> 204", post("/wearer", {"id": 93, "name": "JOE"})[0] == 204)
check("a different name on 95 -> 204", post("/wearer", {"id": 95, "name": "Joey"})[0] == 204)
check("clearing a name is never a clash", post("/wearer", {"id": 95, "name": ""})[0] == 204)
try:
    st.set_wearer(94, "Joe")
    check("set_wearer refuses directly too", False)
except d.NameTaken:
    check("set_wearer refuses directly too", True)

# --- room names
for mac, aid in (("7c:87:ce:4c:97:84", 2), ("7c:87:ce:4c:9a:d4", 3)):
    st.feed(f"SN t=1.0 HELLO mac={mac} a={aid} layer=2 rssi=-50 q=0 up=1 uok=1 ubad=0 parent=root")
check("room for anchor 2 -> 204", post("/room", {"mac": "7c:87:ce:4c:97:84", "name": "373 Lab"})[0] == 204)
code, why = post("/room", {"mac": "7c:87:ce:4c:9a:d4", "name": "373  LAB"})
check("same room on anchor 3 -> 409 naming Anchor 2", code == 409 and "Anchor 2" in why)
check("anchor 3 not saved", "7c:87:ce:4c:9a:d4" not in saved()["rooms"] and "3" not in saved()["anchor_rooms"])
check("same anchor, same name again -> 204", post("/room", {"mac": "7c:87:ce:4c:97:84", "name": "373 lab"})[0] == 204)
check("another room on anchor 3 -> 204", post("/room", {"mac": "7c:87:ce:4c:9a:d4", "name": "CAEN Lab"})[0] == 204)
check("clearing a room -> 204", post("/room", {"mac": "7c:87:ce:4c:9a:d4", "name": ""})[0] == 204)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
