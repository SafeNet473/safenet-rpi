#!/usr/bin/env python3
"""Dashboard test for a green-button cancel (review F-01). No hardware, no Pi.

    python3 tools/test_safenet_dash.py

Feeds root console lines to safenet_dash.State and checks what the dashboard and
the alerter (sn_alert.Alerter) would do."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safenet_dash  # noqa: E402
import sn_alert  # noqa: E402


def new_state():
    st = safenet_dash.State("/dev/null", names_path="/nonexistent")
    st.opened = []
    st.on_alert = st.opened.append
    return st


def alert(w, a, seq, kind, rssi=-60):
    return f"SN t=10.0 ALERT w={w} a={a} seq={seq} kind={kind} rssi={rssi}"


def open_alerts(st):
    return [x for x in st.alerts if not x["acked"]]


# 1. A fall, then the wearer's cancel, relayed by two anchors. The cancel closes
# the fall and does not open a second alert.
st = new_state()
st.feed(alert(93, 2, 5, "FALL"))
assert len(st.alerts) == 1 and st.opened == [1]
st.feed(alert(93, 2, 6, "CANCEL"))
st.feed(alert(93, 3, 6, "CANCEL"))
assert len(st.alerts) == 1, "a cancel must not open an alert"
assert st.opened == [1], "a cancel must not call on_alert"
assert st.alerts[0]["acked"] and st.alerts[0]["cancelled"]
assert st.alert_view(1)["acked"], "sn_alert stops calling when alert_view says acked"
assert not open_alerts(st)
print("ok: cancel closes the fall, opens nothing")

# 2. The alerter sees the cancel: no push, no phone call, whatever the timing.
cfg = sn_alert.Config({})
log = []
sn_alert.Alerter(cfg, lambda kind, text: log.append(text), st.alert_view)._alert(1)
assert any("acknowledged before any call" in t for t in log), log
assert not any("would call" in t or "calling" in t.lower() for t in log), log
print("ok: the alerter makes no call for a cancelled fall")

# 3. A cancel with nothing open, and an unknown kind, change nothing.
st = new_state()
st.feed(alert(93, 2, 1, "CANCEL"))
st.feed(alert(93, 2, 2, "?"))
assert st.alerts == [] and st.opened == []
print("ok: stray CANCEL and unknown kinds open nothing")

# 4. The ALERT kind=CANCEL line was lost: CALL CANCELLED does the same.
st = new_state()
st.feed(alert(93, 2, 5, "FALL"))
st.feed("SN t=11.0 CALL CANCELLED w=93 a=0 stream=0 kind=FALL")
assert st.alerts[0]["acked"] and st.alerts[0]["cancelled"] and len(st.alerts) == 1
print("ok: CALL CANCELLED alone cancels the open alert")

# 5. One press, two lines (ALERT kind=CANCEL and CALL CANCELLED): only the
# newest open alert of that wearable is cancelled. An older one stays open.
st = new_state()
st.feed(alert(93, 2, 3, "FALL"))
st.feed(alert(93, 2, 5, "FALL"))
st.feed(alert(93, 2, 6, "CANCEL"))
st.feed("SN t=11.0 CALL CANCELLED w=93 a=0 stream=0 kind=FALL")
assert [bool(x["acked"]) for x in st.alerts] == [False, True], st.alerts
print("ok: one green press cancels one alert")

# 5b. The same press with its lines the other way round.
st = new_state()
st.feed(alert(93, 2, 3, "FALL"))
st.feed(alert(93, 2, 5, "FALL"))
st.feed("SN t=11.0 CALL CANCELLED w=93 a=0 stream=0 kind=FALL")
st.feed(alert(93, 2, 6, "CANCEL"))
assert [bool(x["acked"]) for x in st.alerts] == [False, True], st.alerts
print("ok: one green press cancels one alert, CALL CANCELLED first")

# 6. A cancel for one wearable leaves another wearable's alert open, and a new
# fall after a cancel opens normally.
st = new_state()
st.feed(alert(93, 2, 5, "FALL"))
st.feed(alert(94, 2, 1, "FALL"))
st.feed(alert(93, 2, 6, "CANCEL"))
assert [bool(x["acked"]) for x in st.alerts] == [True, False]
st.feed(alert(93, 2, 7, "FALL"))
assert len(st.alerts) == 3 and not st.alerts[2]["acked"] and st.opened == [1, 2, 3]
print("ok: other wearables and later falls are not affected")

# 7. A late copy of the same cancel (another anchor, after a mesh parent switch,
# more than 5 s later) must not close an older, genuine alert.
st = new_state()
st.feed(alert(93, 2, 3, "FALL"))
st.feed(alert(93, 2, 5, "FALL"))
st.feed(alert(93, 2, 6, "CANCEL"))
assert [bool(x["acked"]) for x in st.alerts] == [False, True]
st.last_cancel["93"] -= 10.0
st.feed(alert(93, 3, 6, "CANCEL"))
assert [bool(x["acked"]) for x in st.alerts] == [False, True], "a late copy closed an older alert"
print("ok: a late copy of a cancel closes nothing")

print("all ok")
