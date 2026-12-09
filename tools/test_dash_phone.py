"""Tests for safenet_dash's relay-phone webhook (/phone/<token>) and its shared
FALL / SOS / CANCEL handling, root and phone together. No hardware needed:
    python3 tools/test_dash_phone.py"""
import json, os, sys, tempfile, threading, urllib.request, urllib.error
T = tempfile.mkdtemp()
tok = "a" * 48
open(os.path.join(T, "tok"), "w").write(tok + "\n")
os.environ["SN_PHONE_TOKEN_FILE"] = os.path.join(T, "tok")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash as d, sn_alert
from http.server import ThreadingHTTPServer

st = d.State("/dev/null", os.path.join(T, "names.json"))
fired = []
st.on_alert = fired.append
srv = ThreadingHTTPServer(("127.0.0.1", 0), d.make_handler(st))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

def post(path, body):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    r = urllib.request.Request(base + path, data=data, method="POST",
                               headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(r, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code

def phone(typ, w, seq, kind, **kw):
    return post("/phone/" + tok, dict(type=typ, source="phone", wearable=w, event_seq=seq,
                                      kind=kind, company="0xFFFE", rssi=-70, **kw))

ok = True
def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)

# --- auth / validation
check("wrong token -> 404", post("/phone/" + "b" * 48, {"type": "test"}) == 404)
check("no token -> 404", post("/phone/", {"type": "test"}) == 404)
check("bad json -> 400", post("/phone/" + tok, b"{nope") == 400)
check("bad kind -> 400", phone("alert", 91, 5, "PANIC") == 400)
check("wearable out of range -> 400", phone("alert", 300, 5, "FALL") == 400)
check("too big -> 400", post("/phone/" + tok, b"{" + b" " * 5000 + b"}") == 400)
check("test -> 204, no alert", phone("test", 91, 5, "FALL") == 204 and not st.alerts and not fired)

# --- root reports the FALL, three anchors relay it; then the phone 13 s later
for a in (1, 2, 3):
    st.feed(f"SN t=1.0 ALERT w=91 a={a} seq=155 kind=FALL rssi=-45")
st.feed("SN t=1.5 ALERTAT w=91 a=2 seq=155 rssi=-44 mac=20:50:0d:17:ff:88")
check("root fall: one alert, one notify", len(st.alerts) == 1 and fired == [1])
check("phone duplicate -> 204", phone("alert", 91, 155, "FALL", lat=42.29, lon=-83.71, accuracy_m=12) == 204)
x = st.alerts[0]
check("phone dup merged, not re-notified", len(st.alerts) == 1 and fired == [1]
      and x["sources"] == ["anchors", "phone"] and x["anchor"] == 2 and x["lat"] == 42.29)

# --- root CANCEL (the bug: used to open a second "FALL" alert)
for a in (1, 2):
    st.feed("SN t=2.0 ALERT w=91 a=%d seq=156 kind=CANCEL rssi=-72" % a)
check("root cancel closes the fall, no new alert", len(st.alerts) == 1 and x["acked"] and x.get("cancelled")
      and fired == [1])

# --- phone-only SOS (wearer away), then phone cancel
check("phone SOS -> 204", phone("alert", 91, 157, "SOS", battery_pct=55) == 204)
y = st.alerts[-1]
check("phone-only alert opened and notified", len(st.alerts) == 2 and fired == [1, 2]
      and y["anchor"] is None and y["sources"] == ["phone"] and "lat" not in y)
v = st.alert_view(2)
check("call text says away", v["away"] and "away from home" in sn_alert.alert_text(v))
check("root call text unchanged", "near Anchor 2" in sn_alert.alert_text(st.alert_view(1)))
check("phone cancel -> 204", phone("cancel", 91, 158, "SOS") == 204)
check("phone cancel closes it", y["acked"] and y.get("cancelled") and len(st.alerts) == 2)

# --- root arrives after the phone for a new fall: anchor info fills in
phone("alert", 92, 7, "FALL")
st.feed("SN t=9.0 ALERT w=92 a=3 seq=7 kind=FALL rssi=-60")
z = st.alerts[-1]
check("root after phone fills anchor", len(st.alerts) == 3 and z["anchor"] == 3 and z["rssi"] == "-60"
      and z["sources"] == ["phone", "anchors"] and fired == [1, 2, 3])
check("away cleared once anchors heard it", not st.alert_view(3)["away"])

# --- cancel for another wearable / stale cancel doesn't touch open alerts
phone("cancel", 93, 1, "FALL")
check("cancel of other wearable leaves 92 open", not z["acked"])
st.feed("SN t=9.5 ALERT w=92 a=3 seq=6 kind=CANCEL rssi=-60")
check("older cancel (seq before the fall) leaves it open", not z["acked"])
st.feed("SN t=9.6 ALERT w=92 a=3 seq=8 kind=CANCEL rssi=-60")
check("newer cancel closes it", z["acked"] and z.get("cancelled"))

# --- seq wrap
st.feed("SN t=10 ALERT w=94 a=1 seq=65535 kind=FALL rssi=-50")
st.feed("SN t=11 ALERT w=94 a=1 seq=0 kind=CANCEL rssi=-50")
check("cancel across the 16-bit wrap", st.alerts[-1]["acked"])

# --- phone alert handled, then the wearer walks back into range: the anchors'
#     late report must end the root's call; an unhandled one must not
r, wfd = os.pipe()
st.fd = wfd
phone("alert", 95, 20, "FALL")
st.alerts[-1]["acked"] = 1.0  # someone pressed Acknowledge
for a in (1, 2):
    st.feed(f"SN t=20 ALERT w=95 a={a} seq=20 kind=FALL rssi=-92")
os.close(wfd); st.fd = None
sent = os.read(r, 1000).decode(); os.close(r)
check("late anchor report of acked alert ends the root's call once", sent == "end 95\n")
r, wfd = os.pipe()
st.fd = wfd
phone("alert", 96, 3, "SOS")
st.feed("SN t=21 ALERT w=96 a=1 seq=3 kind=SOS rssi=-70")
os.close(wfd); st.fd = None
os.set_blocking(r, False)
try:
    sent = os.read(r, 1000)
except BlockingIOError:
    sent = b""
os.close(r)
check("late anchor report of an open alert lets the call go ahead", sent == b"")

# --- state JSON serialises and the page has the new bits
s = json.loads(urllib.request.urlopen(base + "/state").read())
check("/state ok", len(s["alerts"]) == 6)
page = urllib.request.urlopen(base + "/app.js").read().decode()
check("page has phoneWhere", "phoneWhere" in page and "cancelled by the wearer" in page)

# --- HANDOFF 2026-12-06: the phone's fix reaches the Pi's push (map link + Click)
check("loc_age_s accepted", phone("alert", 97, 8, "FALL", lat=42.29, lon=-83.71, accuracy_m=9,
                                  loc_age_s=150) == 204)
n97 = next(x["n"] for x in st.alerts if x["w"] == "97")
v = st.alert_view(n97)
check("alert_view passes the phone's fix", v["lat"] == 42.29 and v["lon"] == -83.71
      and v["accuracy_m"] == 9 and v["loc_age_s"] == 150 and v["away"])
check("alert_view without a fix has no lat", "lat" not in st.alert_view(1) or st.alerts[0].get("lat") is not None)
link = sn_alert.map_link(v)
check("map link", link == "https://maps.google.com/?q=42.290000,-83.710000")
txt = sn_alert.push_text(v)
check("push text has the link, accuracy and age", link in txt and "±9 m" in txt and "2 min old" in txt)
check("no fix: plain call text", sn_alert.push_text({**v, "lat": None, "lon": None}) == sn_alert.alert_text(v))

got = {}
class FakeResp:
    def __enter__(self): return self
    def __exit__(self, *e): return False
def fake_urlopen(req, timeout=None):
    got["url"], got["headers"], got["data"] = req.full_url, dict(req.header_items()), req.data
    return FakeResp()
real = sn_alert.urllib.request.urlopen
sn_alert.urllib.request.urlopen = fake_urlopen
try:
    cfg = sn_alert.Config({"NTFY_TOPIC": "g17", "SN_DASH_URL": "http://pi:8080"})
    sn_alert.push(cfg, "SafeNet: possible fall", txt, click=link)
    check("push Click = map link", got["headers"].get("Click") == link and got["url"] == "https://ntfy.sh/g17")
    sn_alert.push(cfg, "SafeNet: possible fall", "x")
    check("push without a fix still links the dashboard", got["headers"].get("Click") == "http://pi:8080")
finally:
    sn_alert.urllib.request.urlopen = real

# --- the address phones use (2026-12-09): saved from the page, checked first
d.PHONE_TOKEN_PATH = os.path.join(T, "tok")
os.environ["SN_PUBLIC_URL_FILE"] = os.path.join(T, "public-url")
os.environ.pop("SN_PUBLIC_URL", None)
check("no address saved: the LAN one", d.public_base_how(8080)[1] == "lan")
check("check fails for a dead address", "can't be reached" in d.check_public_url("http://127.0.0.1:9", "x" * 24, 2))


def pub(body):
    r = urllib.request.Request(base + "/setup/public-url", data=json.dumps(body).encode(), method="POST")
    try:
        return urllib.request.urlopen(r, timeout=15).status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


import sn_contacts  # noqa: E402
st.contacts = os.path.join(T, "contacts.json")
sn_contacts.set_pin("1234", st.contacts)
check("save without the PIN -> 403", pub({"url": base, "pin": "0"})[0] == 403)
check("a path in it -> 400", pub({"url": base + "/x", "pin": "1234"})[0] == 400)
code, why = pub({"url": "http://127.0.0.1:9", "pin": "1234"})
check("an address that doesn't reach the hub -> 409, not saved", code == 409 and "Not saved" in why
      and d.public_base_how()[1] == "lan")
st.registry_path = os.path.join(T, "provisioning.json")
json.dump({"company": 0xFFFE, "name": "Test", "devices": []}, open(st.registry_path, "w"))
check("this hub's own address reaches it -> 204", pub({"url": base + "/", "pin": "1234"})[0] == 204)
check("saved, without the slash", d.public_base_how() == (base, "saved"))
s2 = json.loads(urllib.request.urlopen(base + "/state").read())
check("/state shows it", s2["phone_base"] == {"url": base, "how": "saved"})
os.environ["SN_PUBLIC_URL"] = "https://env.example.org"
check("saved beats SN_PUBLIC_URL", d.public_base() == base)
check("clear -> 204", pub({"url": "", "pin": "1234"})[0] == 204)
check("cleared: SN_PUBLIC_URL again", d.public_base_how() == ("https://env.example.org", "env"))
os.environ.pop("SN_PUBLIC_URL")

# --- missing token file turns the path off
os.remove(os.path.join(T, "tok"))
check("no token file -> 404", phone("test", 91, 1, "FALL") == 404)
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
