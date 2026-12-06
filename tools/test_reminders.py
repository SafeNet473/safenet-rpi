"""Tests for repeating reminders and the reminder schedule (sn_schedule.py and
safenet_dash.State.remind_tick / remind_ok / POST /schedule). Standard library
only, no hardware:
    python3 tools/test_reminders.py"""
import datetime
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

T = tempfile.mkdtemp()
os.environ["SN_CONTACTS"] = os.path.join(T, "contacts.json")
os.environ["SN_SCHEDULE"] = os.path.join(T, "schedule.json")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash as d  # noqa: E402
import sn_contacts  # noqa: E402
import sn_schedule  # noqa: E402

ok = True


def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)


# --- sn_schedule ------------------------------------------------------------
check("clean sorts, pads and dedups",
      sn_schedule.clean([{"at": "20:00", "id": 1}, {"at": "8:00", "id": 4}, {"at": "08:00", "id": 4}])
      == [{"at": "08:00", "id": 4}, {"at": "20:00", "id": 1}])
for bad in ([{"at": "25:00", "id": 1}], [{"at": "08:00", "id": 9}], [{"at": "8am", "id": 1}]):
    try:
        sn_schedule.clean(bad)
        check(f"rejects {bad}", False)
    except ValueError:
        check(f"rejects {bad}", True)

day = datetime.date(2026, 12, 6)
t8 = sn_schedule.slot_time(day, "08:00")
sched = {"91": [{"at": "08:00", "id": 1}], "92": [{"at": "23:50", "id": 4}]}
check("not due before its time", sn_schedule.due(sched, t8 - 1, set()) == [])
due = sn_schedule.due(sched, t8 + 60, set())
check("due at its time", [(w, i) for _, w, i, _ in due] == [("91", 1)])
check("not due once done", sn_schedule.due(sched, t8 + 60, {due[0][0]}) == [])
check("not due after the window", sn_schedule.due(sched, t8 + sn_schedule.DUE_WINDOW_S, set()) == [])
late = sn_schedule.slot_time(day, "23:50") + 20 * 60  # 00:10 the next day
check("23:50 still due after midnight", [w for _, w, _, _ in sn_schedule.due(sched, late, set())] == ["92"])

# --- the dashboard ----------------------------------------------------------
st = d.State("/dev/null", os.path.join(T, "names.json"))
st.contacts = os.environ["SN_CONTACTS"]
st.schedule = os.environ["SN_SCHEDULE"]
sent = []
st.command = lambda line: sent.append(line) or True
st.sched_done_path = os.path.join(T, "done.json")
st.sched_done = set()

st.feed("SN t=1.0 SIGHT w=91 a=1 avg=-60 max=-55 n=5 seq=0 worn=1")
with st.lock:
    st.remind(91, 4)
st.feed("SN t=1.3 REMIND w=91 id=4 seq=9 sent")
st.feed("SN t=2.0 REMINDACK w=91 seq=9 a=1")
r = st.wearables["91"]["remind"]
check("water reminder played", sent == ["remind 91 4"] and r["status"] == "played")
st.feed("SN t=3.0 ALERT w=91 a=1 seq=41 kind=REMIND_OK rssi=-60")
st.feed("SN t=3.0 ALERT w=91 a=2 seq=41 kind=REMIND_OK rssi=-70")
check("REMIND_OK confirms it", r["status"] == "confirmed")
check("REMIND_OK is not an alarm", st.alerts == [])
check("REMIND_OK logged once", sum("confirmed the water" in e["text"] for e in st.events) == 1)

st.feed("SN t=4.0 ALERT w=91 a=1 seq=43 kind=? rssi=-60")
check("unknown event kind is not an alarm", st.alerts == [])

# Not confirmed: after REMIND_CONFIRM_S the nurse is asked to call.
with st.lock:
    st.remind(91, 1)
st.feed("SN t=10 REMIND w=91 id=1 seq=10 sent")
st.feed("SN t=11 REMINDACK w=91 seq=10 a=1")
r = st.wearables["91"]["remind"]
with st.lock:
    st.remind_tick(r["played"] + d.REMIND_CONFIRM_S - 1)
check("no alert before the limit", st.alerts == [])
with st.lock:
    st.remind_tick(r["played"] + d.REMIND_CONFIRM_S)
check("missed: one REMINDER alert", r["status"] == "missed" and len(st.alerts) == 1
      and st.alerts[0]["kind"] == "REMINDER" and st.alerts[0]["w"] == "91")
with st.lock:
    st.remind_tick(r["played"] + d.REMIND_CONFIRM_S + 10)
check("only once", len(st.alerts) == 1)
st.feed("SN t=20 ALERT w=91 a=1 seq=42 kind=REMIND_OK rssi=-60")
check("a late green closes it", st.alerts[0]["acked"] and r["status"] == "confirmed")

# The schedule: sent at its time, retried, then done once played.
sn_schedule.save({"91": [{"at": "08:00", "id": 1}]}, st.schedule)
sent.clear()
with st.lock:
    st.remind_tick(t8 + 5)
check("schedule sends at 08:00", sent == ["remind 91 1"] and st.wearables["91"]["remind"]["slot"])
with st.lock:
    st.remind_tick(t8 + 60)
check("no resend while in flight", sent == ["remind 91 1"])
st.feed("SN t=30 REMIND w=91 id=1 seq=11 sent")
st.feed("SN t=90 REMINDFAIL w=91 seq=11")
with st.lock:
    st.remind_tick(t8 + 100)
check("no resend before RETRY_S", sent == ["remind 91 1"])
with st.lock:
    st.remind_tick(t8 + 5 + sn_schedule.RETRY_S)
check("resent after RETRY_S", sent == ["remind 91 1", "remind 91 1"])
st.feed("SN t=300 REMIND w=91 id=1 seq=12 sent")
st.feed("SN t=301 REMINDACK w=91 seq=12 a=1")
with st.lock:
    st.remind_tick(t8 + 400)
check("done once played", len(st.sched_done) == 1 and not st.sched_jobs)
with st.lock:
    st.remind_tick(t8 + 400 + sn_schedule.RETRY_S)
check("not sent again that day", sent.count("remind 91 1") == 2)
check("done slots saved", json.load(open(st.sched_done_path)) == sorted(st.sched_done))

# Never delivered inside its window: the nurse is told.
sn_schedule.save({"92": [{"at": "08:00", "id": 4}]}, st.schedule)
st.alerts.clear()
with st.lock:
    st.remind_tick(t8 + 5)
    st.remind_tick(t8 + sn_schedule.DUE_WINDOW_S + 5)
check("undelivered slot: REMINDER alert", len(st.alerts) == 1 and st.alerts[0]["w"] == "92"
      and "could not be delivered" in st.alerts[0]["why"])

# POST /schedule needs the PIN.
sn_contacts.set_pin("1234", st.contacts)
srv = ThreadingHTTPServer(("127.0.0.1", 0), d.make_handler(st))
threading.Thread(target=srv.serve_forever, daemon=True).start()


def post(body):
    r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/schedule",
                               data=json.dumps(body).encode(), method="POST",
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


check("schedule: wrong PIN refused", post({"id": 93, "pin": "0000", "items": [{"at": "09:00", "id": 4}]}) == 403)
check("schedule: bad time refused", post({"id": 93, "pin": "1234", "items": [{"at": "99:00", "id": 4}]}) == 400)
check("schedule: saved with the PIN", post({"id": 93, "pin": "1234", "items": [{"at": "9:00", "id": 4}]}) == 204
      and sn_schedule.load(st.schedule)["93"] == [{"at": "09:00", "id": 4}])
check("schedule in the page state", st.snapshot_all()["schedule"]["93"] == [{"at": "09:00", "id": 4}])

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
