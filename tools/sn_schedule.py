#!/usr/bin/env python3
"""Each resident's reminder schedule (medicine, water, ...): times of day at
which the dashboard sends a reminder to their wearable by itself.

File (default ~/.safenet/schedule.json, $SN_SCHEDULE):
    {"91": [{"at": "08:00", "id": 1}, {"at": "14:00", "id": 4}], ...}
"at" is local time, HH:MM; "id" a reminder id (1 meds, 2 phone, 3 nurse
station, 4 water). Editing it from the dashboard needs the setup PIN.

The dashboard calls due() about every few seconds: a slot is due from its time
until DUE_WINDOW_S after it, once per day. If the wearable doesn't take it (out
of range: the anchors give up after 60 s), the dashboard sends it again every
RETRY_S inside that window. Slots already sent are kept in DONE_PATH, so a
dashboard restart neither repeats this morning's medicine nor drops it.
"""

import datetime
import json
import os
import re

DEFAULT_PATH = os.path.expanduser(os.environ.get("SN_SCHEDULE", "~/.safenet/schedule.json"))
DONE_PATH = os.path.join(os.path.dirname(DEFAULT_PATH), "schedule_done.json")
IDS = (1, 2, 3, 4)
MAX_SLOTS = 12
DUE_WINDOW_S = 30 * 60
RETRY_S = 3 * 60


def clean(items):
    """Validated, sorted copy of one resident's slots. Raises ValueError."""
    if not isinstance(items, list) or len(items) > MAX_SLOTS:
        raise ValueError(f"at most {MAX_SLOTS} times per resident")
    out = []
    for it in items:
        at, rid = str(it.get("at", "")).strip(), int(it.get("id", 0))
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", at)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            raise ValueError(f"bad time {at!r}: use HH:MM")
        if rid not in IDS:
            raise ValueError(f"bad reminder id {rid}")
        out.append({"at": f"{int(m[1]):02d}:{m[2]}", "id": rid})
    return sorted({(x["at"], x["id"]): x for x in out}.values(), key=lambda x: (x["at"], x["id"]))


def load(path=DEFAULT_PATH):
    try:
        with open(path) as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    return {str(k): clean(v) for k, v in d.items() if str(k).isdigit()}


def save(sched, path=DEFAULT_PATH):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({k: v for k, v in sched.items() if v}, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def set_wearable(wid, items, path=DEFAULT_PATH):
    sched = load(path)
    sched[str(wid)] = clean(items)
    save(sched, path)
    return sched[str(wid)]


def slot_time(day, at):
    h, m = map(int, at.split(":"))
    return datetime.datetime.combine(day, datetime.time(h, m)).timestamp()


def key(wid, day, slot):
    return f"{wid} {day.isoformat()} {slot['at']} {slot['id']}"


def due(sched, now, done):
    """[(key, wid, id, slot_epoch)] of slots due at epoch now that aren't in
    done (a set of keys the caller keeps). Looks at today and yesterday, so a
    slot at 23:50 is still due at 00:10."""
    today = datetime.datetime.fromtimestamp(now).date()
    out = []
    for day in (today - datetime.timedelta(days=1), today):
        for wid, slots in sched.items():
            for s in slots:
                t = slot_time(day, s["at"])
                k = key(wid, day, s)
                if t <= now < t + DUE_WINDOW_S and k not in done:
                    out.append((k, wid, s["id"], t))
    return out


def load_done(path=DONE_PATH):
    try:
        with open(path) as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return set()


def save_done(done, now, path=DONE_PATH):
    """Keeps the last two days' keys only."""
    days = {(datetime.datetime.fromtimestamp(now).date() - datetime.timedelta(days=d)).isoformat()
            for d in (0, 1)}
    keep = sorted(k for k in done if k.split()[1] in days)
    done.intersection_update(keep)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(keep, f)
    os.replace(tmp, path)
