"""safenet_dash: a wearable heard once stays on the hub's list (and the relay
phone's) across dashboard restarts, until a Factory reset or Remove. The heard
list itself starts empty on a restart, and a wearable away from the anchors is
the one the phone must keep watching (92, 2026-12-09). No hardware needed:
    python3 tools/test_dash_seen.py"""
import json, os, sys, tempfile, time
T = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash as d

ok = True
def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)

names = os.path.join(T, "names.json")
json.dump({"wearables": {"93": "joe"}}, open(names, "w"))
reg = os.path.join(T, "provisioning.json")
json.dump({"company": 0xFFFE, "devices": []}, open(reg, "w"))


def new_state():
    st = d.State("/dev/null", names)
    st.registry_path = reg
    st.contacts, st.schedule = os.path.join(T, "contacts.json"), os.path.join(T, "sched.json")
    return st


st = new_state()
check("old names.json without 'seen' loads", st.names["seen"] == {})
st.feed("SN t=1.0 SIGHT w=92 a=3 avg=-60 max=-58 n=2 seq=5 worn=1 batt=80 vbat=3900 chg=discharging")
with st.lock:
    st.remember_seen(1000.0)
check("heard wearable saved", "92" in json.load(open(names))["seen"])
with st.lock:
    st.remember_seen(2000.0)
check("first-heard time kept", json.load(open(names))["seen"]["92"] == 1000.0)

st = new_state()  # the dashboard restarts; 92 is away from the anchors
check("after a restart: not heard yet", "92" not in st.wearables)
check("after a restart: still on the phone's list", "92" in st.phone_wearers())
check("after a restart: /state lists it as known (an OFFLINE card)", "92" in st.snapshot()["known"])
st.feed("SN t=10.0 WHERE w=92 a=0 rssi=-58 age=27 seen=-")
check("after a restart: the root's WHERE brings it back as lost", st.wearables.get("92", {}).get("state") == "lost")

# A relay phone's alert counts as heard (the phone hears what the anchors can't).
with st.lock:
    st.alerts.append({"n": 1, "w": "97", "seq": 1, "kind": "FALL", "acked": None, "anchor": None,
                      "sources": ["phone"], "wall": time.time()})
    st.remember_seen(3000.0)
check("phone-only alert: saved too", "97" in st.names["seen"])

st.forget_wearable("92", "removed from the system")
check("Remove: gone from seen, the phone's list and known", "92" not in json.load(open(names))["seen"]
      and "92" not in st.phone_wearers() and "92" not in st.snapshot()["known"])
st.feed("SN t=20.0 WHERE w=92 a=0 rssi=-60 age=10 seen=-")
check("Remove: the root's stale WHERE doesn't bring it back", "92" not in st.wearables)
st.alerts[-1]["acked"] = time.time()
st.forget_wearable("97", "removed from the system")
with st.lock:
    st.remember_seen(4000.0)
check("Remove: its old alerts don't bring it back", "97" not in st.names["seen"])
st.feed("SN t=21.0 SIGHT w=92 a=3 avg=-60 max=-58 n=2 seq=6 worn=1 batt=80 vbat=3900 chg=discharging")
with st.lock:
    st.remember_seen(5000.0)
check("heard again: still hidden", "92" not in st.names["seen"] and "92" not in st.phone_wearers())
st2 = d.State("/dev/null", names)
st2.feed("SN t=1.0 SIGHT w=92 a=3 avg=-60 max=-58 n=2 seq=6 worn=1 batt=80 vbat=3900 chg=discharging")
check("after a restart: still removed, still hidden", "92" in st2.removed and "92" not in st2.wearables)
with st.lock:
    st.unremove("92")  # set up again from the dashboard
st.feed("SN t=22.0 SIGHT w=92 a=3 avg=-60 max=-58 n=2 seq=7 worn=1 batt=80 vbat=3900 chg=discharging")
with st.lock:
    st.remember_seen(5000.0)
check("set up again: back on the list", "92" in st.names["seen"] and "92" in st.phone_wearers()
      and "92" not in json.load(open(names))["removed"])
check("names kept", json.load(open(names))["wearables"] == {"93": "joe"})

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
