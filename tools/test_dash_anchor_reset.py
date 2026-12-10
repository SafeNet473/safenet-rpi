"""safenet_dash: a factory reset anchor's number is free at once. Its ESP32
leaves the mesh, so no HELLO ever says it gave the number up.
No hardware needed:
    python3 tools/test_dash_anchor_reset.py"""
import json, os, sys, tempfile
T = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash as d

ok = True
def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)

names = os.path.join(T, "names.json")
json.dump({"wearables": {}}, open(names, "w"))
st = d.State("/dev/null", names)
hello = "SN t={t} HELLO mac={mac} a={a} layer=2 rssi=-40 q=0 up=1 uok=1 ubad=0 parent=root"
st.feed(hello.format(t=1, mac="7c:87:ce:4c:97:84", a=2))
st.feed(hello.format(t=1, mac="7c:87:ce:4c:9a:d4", a=3))
check("both anchors' numbers taken", st.ids_in_use("anchor") == {2, 3})
st.forget_anchor(2, "factory reset")
check("reset anchor 2: 2 free, 3 still taken", st.ids_in_use("anchor") == {3})
st.feed(hello.format(t=4, mac="7c:87:ce:4c:97:84", a=2))
check("an anchor still saying a=2 takes it again", st.ids_in_use("anchor") == {2, 3})
st.forget_anchor(5, "factory reset")
check("an unknown number: nothing changes", st.ids_in_use("anchor") == {2, 3})
sys.exit(0 if ok else 1)
