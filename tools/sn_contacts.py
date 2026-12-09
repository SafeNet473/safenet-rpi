#!/usr/bin/env python3
"""Who is called when a wearable reports a fall: each wearer's family, in order.

~/.safenet/contacts.json (mode 600), read at every call by the alerter
(sn_alert.py, inside safenet_dash.py) and the voice bridge (sn_pc_call.py):

    {"wearables": {"91": {"numbers": ["+17345550101", "+17345550102"],
                          "site_list": "if_empty"}},
     "pin": {"salt": "<hex>", "hash": "<hex>"}}

site_list says whether the site-wide TWILIO_TO numbers are called too:
    if_empty  only when this wearable has no numbers of its own (the default)
    also      after the family, every time
    never     never: a wearable with no numbers calls nobody

The dashboard shows numbers masked (…0101) and changes them only with the
setup PIN, because anyone on the Pi's network can open it. Set the PIN here:

    python3 tools/sn_contacts.py pin          # asks for it twice
    python3 tools/sn_contacts.py show         # masked
    python3 tools/sn_contacts.py set 91 +17345550101 +17345550102 [--site-list also]
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading

DEFAULT_PATH = os.path.expanduser(os.environ.get("SN_CONTACTS", "~/.safenet/contacts.json"))
SITE_LIST = ("if_empty", "also", "never")
MAX_NUMBERS = 5
E164 = re.compile(r"\+[1-9]\d{7,14}")
PIN_RE = re.compile(r"\d{4,12}")
_lock = threading.Lock()


def mask(number: str) -> str:
    """+17345551234 -> …1234: phone numbers stay out of logs and the page."""
    return "…" + number[-4:] if len(number) > 4 else "…"


def clean_number(s: str) -> str:
    """'+1 (734) 555-0101' -> '+17345550101'. ValueError unless E.164."""
    n = re.sub(r"[\s\-().]", "", str(s))
    if not E164.fullmatch(n):
        raise ValueError(f"{mask(n)} is not a phone number in +<country><number> form")
    return n


def load(path: str = DEFAULT_PATH) -> dict:
    try:
        with open(path) as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    except (OSError, ValueError) as e:
        print(f"contacts: ignoring {path}: {e}", file=sys.stderr, flush=True)
        d = {}
    ws = {}
    for wid, w in (d.get("wearables") or {}).items():
        nums = [n for n in (w.get("numbers") or []) if isinstance(n, str) and E164.fullmatch(n)]
        pol = w.get("site_list") if w.get("site_list") in SITE_LIST else "if_empty"
        ws[str(wid)] = {"numbers": nums[:MAX_NUMBERS], "site_list": pol}
    pin = d.get("pin") if isinstance(d.get("pin"), dict) else None
    return {"wearables": ws, "pin": pin}


def _save(d: dict, path: str) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)  # a power cut never leaves half a file


def numbers_for(wid, site: list, path: str = DEFAULT_PATH) -> list:
    """Who to call for wearable wid, in order, no repeats. site: TWILIO_TO."""
    w = load(path)["wearables"].get(str(wid), {"numbers": [], "site_list": "if_empty"})
    own, pol = w["numbers"], w["site_list"]
    if pol == "also" or (pol == "if_empty" and not own):
        own = own + list(site)
    return list(dict.fromkeys(own))


def view(site: list, wids, path: str = DEFAULT_PATH) -> dict:
    """What the dashboard may show: masked numbers only."""
    d = load(path)
    out = {}
    for wid in sorted({str(w) for w in wids} | set(d["wearables"]), key=lambda x: int(x) if x.isdigit() else 0):
        w = d["wearables"].get(wid, {"numbers": [], "site_list": "if_empty"})
        out[wid] = {"numbers": [mask(n) for n in w["numbers"]], "site_list": w["site_list"],
                    "calls": [mask(n) for n in numbers_for(wid, site, path)]}
    return {"wearables": out, "site": [mask(n) for n in site], "pin_set": bool(d["pin"])}


def set_wearable(wid, numbers, site_list: str, path: str = DEFAULT_PATH) -> None:
    """ValueError on a bad number or policy (nothing is saved then)."""
    if site_list not in SITE_LIST:
        raise ValueError(f"site_list must be one of {', '.join(SITE_LIST)}")
    nums = list(dict.fromkeys(clean_number(n) for n in numbers if str(n).strip()))
    if len(nums) > MAX_NUMBERS:
        raise ValueError(f"at most {MAX_NUMBERS} numbers per wearer")
    if not re.fullmatch(r"\d{1,3}", str(wid)):
        raise ValueError("bad wearable id")
    with _lock:
        d = load(path)
        d["wearables"][str(wid)] = {"numbers": nums, "site_list": site_list}
        _save(d, path)


def remove_wearable(wid, path: str = DEFAULT_PATH):
    """Forgets wearable wid's numbers. Returns what it had ({"numbers",
    "site_list"}) or None."""
    with _lock:
        d = load(path)
        old = d["wearables"].pop(str(wid), None)
        if old is not None:
            _save(d, path)
    return old


def _hash(pin: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 200_000)


def set_pin(pin: str, path: str = DEFAULT_PATH) -> None:
    if not PIN_RE.fullmatch(pin):
        raise ValueError("the PIN is 4 to 12 digits")
    salt = secrets.token_bytes(16)
    with _lock:
        d = load(path)
        d["pin"] = {"salt": salt.hex(), "hash": _hash(pin, salt).hex()}
        _save(d, path)


def check_pin(pin, path: str = DEFAULT_PATH) -> bool:
    p = load(path)["pin"]
    if not p or not isinstance(pin, str) or not PIN_RE.fullmatch(pin):
        return False
    try:
        return hmac.compare_digest(_hash(pin, bytes.fromhex(p["salt"])), bytes.fromhex(p["hash"]))
    except (KeyError, ValueError):
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default=DEFAULT_PATH)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pin", help="set the dashboard's setup PIN")
    sub.add_parser("show", help="who each wearer calls (masked)")
    s = sub.add_parser("set", help="a wearer's numbers, in calling order")
    s.add_argument("wearable")
    s.add_argument("numbers", nargs="*")
    s.add_argument("--site-list", choices=SITE_LIST, default="if_empty")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "pin":
            p1 = getpass.getpass("New setup PIN (4-12 digits): ")
            if p1 != getpass.getpass("Again: "):
                print("They don't match; nothing changed.")
                return 1
            set_pin(p1, a.file)
            print(f"PIN saved in {a.file}")
        elif a.cmd == "set":
            set_wearable(a.wearable, a.numbers, a.site_list, a.file)
            print(f"wearable {a.wearable}: {', '.join(mask(n) for n in a.numbers) or 'no numbers'}, "
                  f"site list {a.site_list}")
        else:
            site = [n.strip() for n in os.environ.get("TWILIO_TO", "").split(",") if n.strip()]
            v = view(site, [], a.file)
            print(f"PIN {'set' if v['pin_set'] else 'NOT set'}; site list {', '.join(v['site']) or '(TWILIO_TO not in this shell)'}")
            for wid, w in v["wearables"].items():
                print(f"  wearable {wid}: {', '.join(w['numbers']) or '-'} (site list {w['site_list']})")
    except ValueError as e:
        print(e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
