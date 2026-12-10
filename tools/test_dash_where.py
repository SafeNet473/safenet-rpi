"""safenet_dash: the root's WHERE summary must not bring back a wearable the
hub forgot or renumbered (the root lists every wearable heard since its boot).
No hardware needed:
    python3 tools/test_dash_where.py"""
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
json.dump({"wearables": {"93": "joe"}}, open(names, "w"))
st = d.State("/dev/null", names)
st.registry_path = os.path.join(T, "provisioning.json")
json.dump({"company": 0xFFFE, "devices": [
    {"kind": "nrf", "role": "wearable", "uid": "aa", "id": 91}]}, open(st.registry_path, "w"))

st.feed("SN t=10.0 WHERE w=64 a=0 rssi=-58 age=27 seen=3:-58x")
check("unknown silent wearable (renumbered 64) not listed", "64" not in st.wearables)
st.feed("SN t=10.0 WHERE w=93 a=0 rssi=-58 age=27 seen=-")
check("named wearable lost after a dashboard restart: listed as lost",
      st.wearables.get("93", {}).get("state") == "lost")
st.feed("SN t=10.0 WHERE w=91 a=0 rssi=-58 age=27 seen=-")
check("set-up (registry) wearable lost: listed as lost",
      st.wearables.get("91", {}).get("state") == "lost")
st.feed("SN t=10.0 WHERE w=95 a=3 rssi=-60 age=0 seen=3:-60")
check("unknown but located wearable: listed as attached",
      st.wearables.get("95", {}).get("state") == "attached" and st.wearables["95"]["anchor"] == 3)
st.forget_wearable("95", "removed from the system")
check("removed wearable gone", "95" not in st.wearables)
st.feed("SN t=20.0 WHERE w=95 a=0 rssi=-60 age=10 seen=3:-60x")
check("removed wearable, root still lists it lost: stays gone", "95" not in st.wearables)
st.feed("SN t=21.0 SIGHT w=95 a=3 avg=-60 max=-58 n=2 seq=5 worn=1 batt=80 vbat=3900 chg=discharging")
check("removed wearable heard again: stays hidden (bench build still beacons it)", "95" not in st.wearables)
check("removed but on the air: its number isn't handed out", 95 in st.ids_in_use("wearable"))
st.feed("SN t=22.0 ALERT w=95 a=3 seq=6 kind=SOS rssi=-60")
st.feed("SN t=22.5 SIGHT w=95 a=3 avg=-60 max=-58 n=2 seq=6 worn=1 batt=80 vbat=3900 chg=discharging")
check("a fall/SOS brings it back", "95" in st.wearables and "95" not in st.removed)
st.wearables["95"]["state"] = "lost"
st.feed("SN t=30.0 WHERE w=95 a=0 rssi=-60 age=9 seen=-")
check("listed wearable keeps its entry on a=0", "95" in st.wearables)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
