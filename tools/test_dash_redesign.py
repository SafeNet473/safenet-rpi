"""Tests for the redesigned dashboard's server side: the static page, reminders
(POST /remind/<wid> and the root's REMIND / REMINDACK / REMINDFAIL lines),
CALL NO_VOICE, the phone app QR (GET /setup/phone-qr, the safenet://setup URI,
the phone token) and its /setup/phone page, and the app's test alert.
Standard library only, no hardware:
    python3 tools/test_dash_redesign.py"""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

T = tempfile.mkdtemp()
TOKEN = os.path.join(T, "cfg", "safenet", "phone-token")  # folder doesn't exist yet
os.environ["SN_PHONE_TOKEN_FILE"] = TOKEN
os.environ["SN_CONTACTS"] = os.path.join(T, "contacts.json")
os.environ.pop("SN_PUBLIC_URL", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash as d  # noqa: E402
import sn_contacts  # noqa: E402

ok = True


def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)


st = d.State("/dev/null", os.path.join(T, "names.json"))
st.registry_path = os.path.join(T, "provisioning.json")
st.contacts = os.environ["SN_CONTACTS"]
st.http_port = 8080
srv = ThreadingHTTPServer(("127.0.0.1", 0), d.make_handler(st))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"


def req(path, body=None, method=None):
    data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
    r = urllib.request.Request(base + path, data=data, method=method or ("POST" if data is not None else "GET"),
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, resp.read().decode(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace"), ""


def wear(wid):
    return next((w for w in json.loads(req("/state")[1])["wearables"] if w["id"] == str(wid)), None)


# --- static page
code, body, ctype = req("/")
check("/ serves index.html titled SafeNet", code == 200 and "<title>SafeNet</title>" in body and "text/html" in ctype)
for f, t in (("/app.js", "javascript"), ("/app.css", "text/css"), ("/vendor/qrcode.js", "javascript")):
    code, body, ctype = req(f)
    check(f"{f} served as {t}", code == 200 and t in ctype and len(body) > 1000)
check("qrcode.js is the vendored MIT generator", "Kazuhiko Arase" in req("/vendor/qrcode.js")[1])
for bad in ("/../safenet_dash.py", "/%2e%2e/safenet_dash.py", "/vendor/../../sn_contacts.py",
            "/safenet_dash.py", "/nope.html", "/index.txt"):
    check(f"{bad} -> 404", req(bad)[0] == 404)
check("/state still answers with a query string", req("/state?t=1")[0] == 200)

# --- reminders: no root
check("remind without the root -> 503", req("/remind/64", {"id": 1})[0] == 503)
r, wfd = os.pipe()
st.fd = wfd
check("remind bad id -> 400", req("/remind/64", {"id": 16})[0] == 400)
check("remind bad wearable -> 400", req("/remind/12", {"id": 1})[0] == 400)
check("remind no body -> 400", req("/remind/64", b"")[0] == 400)
check("remind meds -> 204", req("/remind/64", {"id": 1})[0] == 204)
check("remind typed on the root console", os.read(r, 100) == b"remind 64 1\n")
st.feed("SN t=1.0 SIGHT w=64 a=1 avg=-60 max=-55 n=5 seq=0 worn=1")
w = wear(64)
check("state: remind requested", w and w["remind"]["status"] == "requested" and w["remind"]["id"] == 1)
st.feed("SN t=1.3 REMIND w=64 id=1 seq=7 sent")
w = wear(64)
check("REMIND -> sent with seq", w["remind"]["status"] == "sent" and w["remind"]["seq"] == 7)
st.feed("SN t=2.0 REMINDACK w=64 seq=6 a=2")
check("REMINDACK for another seq leaves it", wear(64)["remind"]["status"] == "sent")
st.feed("SN t=3.0 REMINDACK w=64 seq=7 a=2")
w = wear(64)
check("REMINDACK -> played, anchor kept", w["remind"]["status"] == "played" and w["remind"]["a"] == 2
      and abs(w["remind"]["t"] - time.time()) < 5)
check("remind {id, seq, status, t}", {"id", "seq", "status", "t"} <= set(w["remind"]))
req("/remind/64", {"id": 3})
os.read(r, 100)
st.feed("SN t=4.0 REMIND w=64 id=3 seq=8 sent")
st.feed("SN t=64.0 REMINDFAIL w=64 seq=8")
w = wear(64)
check("REMINDFAIL -> failed", w["remind"]["status"] == "failed" and w["remind"]["id"] == 3)
st.feed("SN t=65.0 REMINDACK w=70 seq=1 a=1")
check("ack for an unknown reminder is only logged",
      any("Reminder seq 1 to Wearable 70" in e["text"] for e in json.loads(req("/state")[1])["events"]))
os.close(wfd)
os.close(r)
st.fd = None
check("/call still works (root gone -> 503)", req("/call/64", b"", "POST")[0] == 503)

# --- CALL NO_VOICE: final for the call, the alert stays open
st.feed("SN t=70 ALERT w=91 a=2 seq=40 kind=FALL rssi=-60")
st.feed("SN t=71 CALL GRACE w=91 a=2 stream=1 kind=FALL")
check("GRACE is not final", wear(91)["call"]["final"] is False)
st.feed("SN t=75 CALL NO_VOICE w=91 a=2 stream=1 kind=FALL")
w = wear(91)
x = st.alerts[-1]
check("NO_VOICE is final for the call", w["call"]["phase"] == "NO_VOICE" and w["call"]["final"] is True)
check("NO_VOICE leaves the alert open", x["w"] == "91" and not x["acked"])
check("NO_VOICE logged", any("No voice link to Wearable 91" in e["text"] for e in st.events))
st.feed("SN t=76 CALL ENDED w=91 a=2 stream=1 kind=FALL")
check("ENDED is final", wear(91)["call"]["final"] is True)

# --- the URI builder
uri = d.phone_setup_uri("https://safenet.example.org/", "tok_ABC-123", 0xFFFE, "Maple House, East",
                        {"91": "Walter: Brooks, Jr.", "64": "Ada", "100": "Zoë"})
q = parse_qs(urlsplit(uri).query)
check("uri scheme and path", uri.startswith("safenet://setup?u="))
check("uri u = webhook incl. /phone/<token>", q["u"] == ["https://safenet.example.org/phone/tok_ABC-123"])
check("uri u fully encoded", "u=https%3A%2F%2Fsafenet.example.org%2Fphone%2Ftok_ABC-123&" in uri)
check("uri c = FFFE", q["c"] == ["FFFE"])
check("uri s = site", q["s"] == ["Maple House, East"])
ws = [p.split(":", 1) for p in uri.split("&w=", 1)[1].split(",")]
check("uri w sorted by id, names encoded", [(a, unquote(b)) for a, b in ws]
      == [("64", "Ada"), ("91", "Walter: Brooks, Jr."), ("100", "Zoë")])
check("uri c pads small company ids", "&c=00A1&" in d.phone_setup_uri("http://x", "t", 0xA1, "s", {}))
check("uri without ntfy has no n=", "&n=" not in uri)
un = d.phone_setup_uri("http://x", "t", 0xFFFE, "s", {}, "safenet-g17")
check("uri n = ntfy topic, no ns for ntfy.sh", un.endswith("&n=safenet-g17") and "&ns=" not in un)
uns = d.phone_setup_uri("http://x", "t", 0xFFFE, "s", {}, "g17", "https://ntfy.example.org/")
check("uri ns = own ntfy server", parse_qs(urlsplit(uns).query)["ns"] == ["https://ntfy.example.org"])

# --- GET /setup/phone-qr
code, why, _ = req("/setup/phone-qr?pin=1234")
check(f"no PIN set -> 409 ({why})", code == 409 and "sn_contacts.py pin" in why)
sn_contacts.set_pin("1234", st.contacts)
code, why, _ = req("/setup/phone-qr?pin=1234")
check(f"no site -> 409 ({why})", code == 409 and "site" in why)
with open(st.registry_path, "w") as f:
    json.dump({"company": 0xFFFE, "company_hex": "0xFFFE", "name": "Maple House", "devices": []}, f)
check("wrong PIN -> 403", req("/setup/phone-qr?pin=9999")[0] == 403)
check("no PIN -> 403", req("/setup/phone-qr")[0] == 403)
check("no token file yet", not os.path.exists(TOKEN))
st.set_wearer(91, "Walter Brooks")
code, body, ctype = req("/setup/phone-qr?pin=1234")
check("right PIN -> 200 json", code == 200 and "application/json" in ctype)
res = json.loads(body)
tok = open(TOKEN).read().strip()
check("token created, url-safe, >= 32 chars", len(tok) >= 32 and all(c.isalnum() or c in "-_" for c in tok))
check("token file 600, folder 700", stat.S_IMODE(os.stat(TOKEN).st_mode) == 0o600
      and stat.S_IMODE(os.stat(os.path.dirname(TOKEN)).st_mode) == 0o700)
q = parse_qs(urlsplit(res["uri"]).query)
check("no SN_PUBLIC_URL: LAN base on the http port", q["u"][0].startswith("http://")
      and q["u"][0].endswith(":8080/phone/" + tok))
check("uri has site, company, wearers incl. unnamed", q["c"] == ["FFFE"] and q["s"] == ["Maple House"]
      and "64:Wearable%2064" in res["uri"] and "91:Walter%20Brooks" in res["uri"]
      and "70:Wearable%2070" in res["uri"])
check("the webhook accepts the token in the uri",
      req("/phone/" + tok, {"type": "test", "wearable": 91, "event_seq": 0, "kind": "SOS"})[0] == 204)
os.environ["SN_PUBLIC_URL"] = "https://safenet.example.org/"
res2 = json.loads(req("/setup/phone-qr?pin=1234")[1])
check("SN_PUBLIC_URL is the base, token reused",
      parse_qs(urlsplit(res2["uri"]).query)["u"] == [f"https://safenet.example.org/phone/{tok}"])

# --- /setup/phone?k= : the page for cameras that don't open safenet://
check("page link issued, on the LAN, valid 10 min", res2["page"].startswith("http://")
      and "/setup/phone?k=" in res2["page"] and res2["page_valid_s"] == 600)
k = parse_qs(urlsplit(res2["page"]).query)["k"][0]
code, body, ctype = req("/setup/phone?k=" + k)
check("page shows Open in SafeNet app", code == 200 and "Open in SafeNet app" in body and "text/html" in ctype)
check("page links to the uri", 'href="' + res2["uri"].replace("&", "&amp;") + '"' in body)
check("wrong key -> 404", req("/setup/phone?k=nope")[0] == 404)
check("no key -> 404", req("/setup/phone")[0] == 404)
st.page_keys[k] = (st.page_keys[k][0], time.time() - 1)
check("expired key -> 404", req("/setup/phone?k=" + k)[0] == 404)

# --- PIN lockout is shared with the numbers form
for _ in range(d.PIN_TRIES):
    code, why, _ = req("/setup/phone-qr?pin=0000")
check(f"{d.PIN_TRIES} wrong PINs lock the QR ({why})", code == 429)
check("locked: the right PIN waits too", req("/setup/phone-qr?pin=1234")[0] == 429)
st.pin_locked_until = 0

# --- the app's test alert: kind SOS, event_seq 0, never an alert
n = len(st.alerts)
check("app test (SOS, seq 0) -> 204", req("/phone/" + tok, {"type": "test", "source": "phone", "wearable": 91,
                                                            "kind": "SOS", "event_seq": 0,
                                                            "company": "0xFFFE"})[0] == 204)
check("minimal test {type} -> 204", req("/phone/" + tok, {"type": "test"})[0] == 204)
check("tests open no alert", len(st.alerts) == n)
check("System log says Phone test received",
      sum("Phone test received" in e["text"] for e in st.events) >= 3)

# --- room names: by MAC for the page, by anchor ID for the call bridge
st.feed("SN t=80 HELLO mac=aa:bb:cc:dd:ee:01 a=7 layer=2 rssi=-60 q=0 up=1 uok=1 ubad=0")
check("POST /room -> 204", req("/room", {"mac": "aa:bb:cc:dd:ee:01", "name": "Kitchen"})[0] == 204)
saved = json.load(open(os.path.join(T, "names.json")))
check("room saved by MAC and anchor ID", saved["rooms"]["aa:bb:cc:dd:ee:01"] == "Kitchen"
      and saved["anchor_rooms"] == {"7": "Kitchen"} and saved["wearables"]["91"] == "Walter Brooks")
req("/room", {"mac": "00:70:07:ad:7a:20", "name": "Hall"})  # inventory anchor, never heard
check("KNOWN anchor ID used when not heard", json.load(open(os.path.join(T, "names.json")))["anchor_rooms"]["1"] == "Hall")
st.set_wearer(64, "Ada")
check("anchor_rooms survives other saves", json.load(open(os.path.join(T, "names.json")))["anchor_rooms"]["7"] == "Kitchen")
req("/room", {"mac": "aa:bb:cc:dd:ee:01", "name": ""})
saved = json.load(open(os.path.join(T, "names.json")))
check("clearing a room clears both", "aa:bb:cc:dd:ee:01" not in saved["rooms"] and "7" not in saved["anchor_rooms"])
st.feed("SN t=81 CALL NO_VOICE w=91 a=2 stream=2 kind=FALL reason=3")
check("NO_VOICE with reason logged", "(reason 3)" in st.events[0]["text"] and wear(91)["call"]["final"])

# --- site in /state
s = json.loads(req("/state")[1])
check("state has the site", s["site"] == {"company": "0xFFFE", "name": "Maple House"})

srv.shutdown()
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
