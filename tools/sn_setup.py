"""Guided setup on the dashboard: plug a new anchor or wearable into the Pi's USB,
and the dashboard offers to set it up.

The watcher looks for our nRF images' USB consoles (Zephyr's USB VID) as they
appear, asks each one `SN?` once, and lists it on the page. Pressing "Set up"
runs the same steps as `provision/safenet_provision.py run` (the board's ID,
this site's company ID and, for a wearable, a fresh voice key), then checks what
the board reports after its reboot and records it in ~/.safenet/.

Only nRF boards (anchors' nRF and wearables). ESP32s on their own USB are left
alone: the root's port belongs to safenet-mux, and the voice link's FTDI looks
like an ESP32 to USB. Set those up with the setup tool. An anchor's own ESP32
(the Argon's, which has no USB) is asked through its nRF ("SN ESP?"): the card
shows whether it has taken the company and found the mesh. A board that doesn't answer SN? runs
firmware from before provisioning and has to be flashed first.

The site (company ID) comes from ~/.safenet/provisioning.json. Without one the
page offers to create it with a random company ID; for the team's bench, create
it with `safenet_provision.py init --bench` instead (0xFFFE, the bench builds').
"""
from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "provision"))
try:
    import safenet_provision as sp
    from serial.tools import list_ports
except (ImportError, SystemExit) as e:  # pyserial missing: safenet_provision exits
    sp = None
    IMPORT_ERROR = str(e) or "pyserial is missing"
else:
    IMPORT_ERROR = ""

ROLES = ("anchor", "wearable")


def node_id(port):
    """Changes whenever the device node is made again: a board that rebooted
    (SN SET, SN ERASE, a reflash) between two scans keeps its port name."""
    try:
        st = os.stat(port)
    except OSError:
        return None
    return (st.st_ino, st.st_ctime_ns)


def nrf_ports():
    """{device: usb serial} of every USB console our nRF images open."""
    return {p.device: p.serial_number or "" for p in list_ports.comports() if sp.classify(p) == "nrf"}


class Setup:
    """Boards on the Pi's USB that can be set up. Every board is a dict:
       port, state, role, id (what it reports), new_id (what it will get),
       company, fw, board, uid, msg, steps (the setup's progress lines).
    States: checking, ready, other (another site's board), already (set up for
    this site), working, done, failed, no_reply (old firmware), busy (port in
    use), unsupported (not an anchor or wearable)."""

    def __init__(self, registry=None, keys=None, ports=None, on_done=None, poll_s=1.0,
                 settle_s=3.0, taken=None, esp_wait_s=40.0, on_forget=None):
        self.ok = sp is not None
        self.why_off = IMPORT_ERROR
        self.lock = threading.Lock()
        self.boards = {}  # port -> dict
        if not self.ok:
            return
        self.registry_path = registry or sp.DEFAULT_REGISTRY
        self.keys = sp.Keys(keys or sp.DEFAULT_KEYS)
        self.ports = ports or nrf_ports
        self.on_done = on_done  # (role, id, name) after a board is set up
        # (role, old_id, new_id): a board of this hub gave up old_id, by a
        # factory reset (new_id None) or by being set up under a new number.
        self.on_forget = on_forget
        self.poll_s, self.settle_s = poll_s, settle_s
        self.esp_wait_s = esp_wait_s  # an anchor's ESP32 takes the company in ~15 s
        # role -> IDs in use outside the registry (the dashboard: anchors and
        # wearables heard on the mesh). A factory board's build ID can be one.
        self.taken = taken or (lambda role: set())

    # ------------------------------------------------------------------ registry
    def registry(self):
        return sp.Registry.load(self.registry_path)

    def site(self):
        """{"company": "0xFFFE", "name": ...}, or None before the site exists."""
        if not self.ok:
            return None
        try:
            reg = self.registry()
        except (OSError, ValueError):
            return None
        if not reg.company:
            return None
        return {"company": f"0x{reg.company:04X}", "name": reg.name, "boards": len(reg.devices)}

    def create_site(self, name):
        """First run: a random company ID for this site. False if one exists."""
        with self.lock:
            if self.site():
                return False
            rc = sp.main(["--registry", str(self.registry_path), "--keys", str(self.keys.path),
                          "init", "--name", name[:60]])
        self.recheck_all()
        return rc == 0

    def forget(self, role, dev_id):
        """This hub forgets role dev_id: its registry entries and its voice key
        (a wearable removed from the system). The board itself is untouched."""
        with self.lock:
            reg = self.registry()
            n = len(reg.devices)
            reg.devices = [d for d in reg.devices
                           if not (d["kind"] == "nrf" and d["role"] == role and d["id"] == dev_id)]
            if len(reg.devices) != n:
                reg.save()
            if role == "wearable":
                self.keys.drop(dev_id)

    def _forgotten(self, role, old, new=None):
        if old is None or not self.on_forget:
            return
        try:
            self.on_forget(role, old, new)
        except Exception as e:  # the dashboard's files must never fail a board
            print(f"setup: forget {role} {old}: {e}", file=sys.stderr, flush=True)

    def rename_site(self, name):
        """The site's name, as the page and the phone app show it. False before
        the site exists (create it instead)."""
        with self.lock:
            reg = self.registry()
            if not reg.company:
                return False
            reg.name = name[:60]
            reg.save()
        return True

    # ------------------------------------------------------------------ watching
    def start(self):
        if self.ok:
            threading.Thread(target=self._watch, daemon=True, name="sn-setup").start()

    def _watch(self):
        while True:
            try:
                self.scan()
            except Exception as e:  # never let a USB oddity end the thread
                print(f"setup watcher: {e}", file=sys.stderr, flush=True)
            time.sleep(self.poll_s)

    def scan(self):
        """One pass: new consoles get probed, unplugged ones are dropped, and one
        that came back under the same name (it rebooted) is probed again. A
        board being set up reboots on its own: its entry stays as it is."""
        now = self.ports()
        nodes = {port: node_id(port) for port in now}
        new = []
        with self.lock:
            for port in list(self.boards):
                b = self.boards[port]
                if b["state"] in ("working", "checking"):
                    continue
                if port not in now:
                    del self.boards[port]
                elif nodes[port] != b.get("node"):
                    b.update(state="checking", node=nodes[port], steps=[], msg="")
                    new.append(port)
            for port, serial_no in now.items():
                if port not in self.boards:
                    self.boards[port] = {"port": port, "usb": serial_no, "state": "checking",
                                         "since": time.time(), "steps": [], "msg": "",
                                         "node": nodes[port]}
                    new.append(port)
        for port in new:
            threading.Thread(target=self._probe, args=(port, self.settle_s), daemon=True).start()

    def recheck_all(self):
        with self.lock:
            ports = [p for p, b in self.boards.items() if b["state"] not in ("working", "checking")]
            for p in ports:
                self.boards[p]["state"] = "checking"
        for p in ports:
            threading.Thread(target=self._probe, args=(p, 0), daemon=True).start()

    def _set(self, port, **kv):
        with self.lock:
            b = self.boards.get(port)
            if b is not None:
                b.update(kv)

    def _probe(self, port, settle):
        time.sleep(settle)  # let it finish booting: its boot log can crowd out the reply
        try:
            info = sp.query_port(port, "nrf", 4.0)
        except sp.PortBusy as e:
            self._set(port, state="busy", msg=f"another program has this port open ({e})")
            return
        except Exception as e:  # unplugged mid-probe, permissions...
            self._set(port, state="failed", msg=f"could not open the board: {e}")
            return
        if not info:
            self._set(port, state="no_reply",
                      msg="it doesn't answer SN?: its firmware is from before guided setup")
            return
        out = self._classify(info)
        if out.get("role") == "anchor" and out["state"] not in ("failed", "unsupported"):
            out["esp"] = self._esp(port, sp.esp_status, 3.0)
        self._set(port, **out)

    def _esp(self, port, how, *args):
        """An anchor's ESP32, as the card shows it: {state, company, mesh, text}."""
        try:
            reg = self.registry()
            st, info = how(port, *args)
        except Exception as e:  # the ESP32 is extra: never fail a board over it
            return {"state": "no_reply", "text": f"couldn't ask its ESP32 ({e})"}
        info = info or {}
        mesh = info.get("mesh", "")
        return {"state": st, "company": info.get("company"), "prov": info.get("prov") == "1",
                "mesh": int(mesh) if str(mesh).isdigit() else None,
                "text": sp.esp_summary(st, info, reg.company)}

    def _classify(self, info):
        role = info.get("role")
        out = {"role": role, "id": _int(info.get("id")), "company": info.get("company"),
               "prov": info.get("prov") == "1", "fw": info.get("fw"), "board": info.get("board"),
               "uid": info.get("uid"), "info": info, "new_id": None, "msg": ""}
        if not info.get("uid") or not info.get("board"):
            return dict(out, state="failed", msg="incomplete reply from the board: try again")
        if role not in ROLES:
            return dict(out, state="unsupported", msg=f"a {role} board: use the setup tool")
        reg = self.registry()
        if not reg.company:
            # Its build ID for now: the ID is planned again when it is set up.
            return dict(out, state="ready", new_id=out["id"], msg="create the site first")
        if sp.is_set_up(info, reg, self.keys):
            return dict(out, state="already", new_id=out["id"])
        try:
            _, new_id, _, _ = sp.plan_nrf(info, reg, self.keys, new_key=False,
                                          taken=self._taken(info))
        except sp.SetupError as e:
            return dict(out, state="failed", msg=str(e))
        held, heard = self.blocked_ids(info)
        out["taken"] = sorted(held | heard)  # the page turns the number box red on these
        other = sp.company_of(info)
        if out["prov"] and other != reg.company:
            return dict(out, state="other", new_id=new_id,
                        msg=f"set up for another site (company 0x{other:04X})")
        return dict(out, state="ready", new_id=new_id)

    def _taken(self, info):
        try:
            return set(self.taken(info.get("role")))
        except Exception as e:  # the dashboard's state must never stop a setup
            print(f"setup: taken IDs: {e}", file=sys.stderr, flush=True)
            return set()

    # ------------------------------------------------------------------ setting up
    def blocked_ids(self, info):
        """The IDs this board may not take: given to another board set up on this
        hub, or heard from another board (the dashboard's taken()). Its own ID
        for this company is never blocked: the board heard may be itself."""
        role = info.get("role")
        reg = self.registry()
        uid = info.get("uid")
        held = {d["id"] for d in reg.devices
                if d["kind"] == "nrf" and d["role"] == role and d["uid"] != uid}
        heard = self._taken(info)
        if reg.company and sp.company_of(info) == reg.company:
            heard.discard(_int(info.get("id")))
        return held, heard - held

    def id_conflict(self, info, want):
        """Why this board can't have ID want ("" if it can). Two boards with one
        number get mixed up (locations, alerts, calls), so this is a refusal,
        not a question: free the number first."""
        role = info.get("role")
        ids = sp.ANCHOR_IDS if role == "anchor" else sp.WEARABLE_IDS
        if want not in ids:
            return f"a {role} number is {ids.start} to {ids.stop - 1}"
        held, heard = self.blocked_ids(info)
        if want in held:
            how = ("remove it from the system (its panel) or factory reset it first"
                   if role == "wearable" else "factory reset it first")
            return (f"{role.capitalize()} {want} is already another {role} set up on this hub: "
                    f"pick another number, or {how}")
        if want in heard:
            return (f"another {role} is already using number {want}: pick another number "
                    f"(two {role}s with one number get mixed up)")
        return ""

    def start_setup(self, port, name="", move=False, want_id=None):
        """Returns "" when started, else why not. want_id: the ID the user chose
        (None = the one the card offers); one another board has is refused."""
        with self.lock:
            b = self.boards.get(port)
            info, offered = (b.get("info"), b.get("new_id")) if b else (None, None)
        if want_id is not None and want_id != offered and info:
            # Outside the lock: the dashboard's taken() takes its own.
            why = self.id_conflict(info, want_id)
            if why:
                return why
        else:
            want_id = None
        with self.lock:
            b = self.boards.get(port)
            if b is None:
                return "that board is gone"
            if b["state"] == "other" and not move:
                return "it belongs to another site: confirm moving it"
            if b["state"] not in ("ready", "other", "failed"):
                return f"it is {b['state']}"
            if not b.get("info"):
                return "check it again first"
            if b["info"] is not info:
                return "it changed while you were choosing: look at it again"
            if not self.site():
                return "create the site first"
            b.update(state="working", steps=[], msg="")
        threading.Thread(target=self._run, args=(port, info, name.strip()[:40], want_id),
                         daemon=True).start()
        return ""

    def factory_reset(self, port):
        """SN ERASE: the board forgets its ID, site and voice key (an anchor's
        ESP32 too) and goes back to its firmware's defaults; the hub forgets
        it. Returns "" when started, else why not."""
        with self.lock:
            b = self.boards.get(port)
            if b is None:
                return "that board is gone"
            if b["state"] in ("working", "checking"):
                return f"it is {b['state']}"
            info = b.get("info")
            if not info or info.get("role") not in ROLES:
                return "only an anchor or a wearable that answers can be reset here"
            b.update(state="working", steps=[], msg="", resetting=True)
        threading.Thread(target=self._reset, args=(port, info), daemon=True).start()
        return ""

    def _reset(self, port, info):
        def step(text):
            with self.lock:
                b = self.boards.get(port)
                if b is not None:
                    b["steps"].append(text.strip())
        role = info.get("role")
        step(f"Erasing its settings{' (and its ESP32)' if role == 'anchor' else ''}")
        try:
            dev, _ = sp.open_any(port, "nrf")
            if not dev:
                raise RuntimeError("lost the board")
            try:
                reply = dev.command("SN ERASE", 5.0)
            finally:
                dev.close()
            if reply and not reply.startswith("SN-OK"):
                raise RuntimeError(f"the board refused: {reply}")
            new = sp.wait_back(port, "nrf")
            if not new:
                raise RuntimeError("the board did not come back after erasing")
            if new.get("prov") == "1":
                raise RuntimeError(f"it still reports company {new.get('company')} id {new.get('id')}")
            with self.lock:
                reg = self.registry()
                known = reg.find(info.get("uid", "?"), "nrf")
                # The number it had here: from the registry, else what it said
                # it was, if that was this site's.
                old = known["id"] if known else (
                    _int(info.get("id")) if info.get("prov") == "1"
                    and sp.company_of(info) == reg.company else None)
                n = len(reg.devices)
                reg.devices = [d for d in reg.devices
                               if not (d["kind"] == "nrf" and d["uid"] == info.get("uid"))]
                if len(reg.devices) != n:
                    reg.save()
                if old is not None and any(d["kind"] == "nrf" and d["role"] == role and d["id"] == old
                                           for d in reg.devices):
                    old = None  # another board has that number now: keep its name and numbers
        except Exception as e:
            step(f"error: {e}")
            with self.lock:
                b = self.boards.get(port)
                last = b["steps"][-1] if b and b["steps"] else "reset failed"
            self._set(port, state="failed", msg=last, resetting=False)
            return
        self._forgotten(role, old)
        if role == "wearable" and old is not None:
            self.keys.drop(old)
        step(f"Done: it is back to factory settings ({role} {new.get('id')}, not set up)"
             + (f". The hub forgot {role} {old}" if old is not None else ""))
        out = self._classify(new)
        if out.get("role") == "anchor" and out["state"] not in ("failed", "unsupported"):
            out["esp"] = self._esp(port, sp.esp_status, 3.0)
        self._set(port, **out, resetting=False, node=node_id(port))

    @staticmethod
    def _beacon_id(info, reg):
        """The number a board not in the registry beacons under at this site:
        a bench build keeps its built-in company and ID after SN ERASE, so the
        dashboard hears it (and lists it again) until it is set up. None for a
        factory image (company 0xFFFF) or a number another board holds here."""
        if not reg.company or sp.company_of(info) != reg.company:
            return None
        wid = _int(info.get("id"))
        if wid is None or any(d["kind"] == "nrf" and d["role"] == info.get("role")
                              and d["id"] == wid for d in reg.devices):
            return None
        return wid

    def _run(self, port, info, name, want_id=None):
        def step(text):
            with self.lock:
                b = self.boards.get(port)
                if b is not None:
                    b["steps"].append(text.strip())
        old = None
        try:
            reg = self.registry()
            known = reg.find(info.get("uid", "?"), "nrf")
            old = known["id"] if known else self._beacon_id(info, reg)
            role, dev_id, key_hex, cmd = sp.plan_nrf(info, reg, self.keys, taken=self._taken(info),
                                                     want_id=want_id)
            step(f"Giving it {role} ID {dev_id} and company 0x{reg.company:04X}"
                 + (", with a new voice key" if role == "wearable" and not self.keys.get(dev_id) else ""))
            ok = sp.apply_identity(port, "nrf", info, reg, self.keys, role, dev_id, key_hex, cmd,
                                   log=step)
        except Exception as e:
            ok, role, dev_id = False, info.get("role"), None
            step(f"error: {e}")
        if ok:
            step("Checked: the board reports its new identity")
            if role == "anchor":
                step("Waiting for its ESP32 to take the company (it restarts once)")
                esp = self._esp(port, sp.wait_esp_company, reg.company, self.esp_wait_s)
                good = esp["state"] == "ok"
                step(("Checked: " if good else "Note: ") + esp["text"])
                self._set(port, esp=esp)
            if old is not None and old != dev_id:
                # Set up again under a new number: its name and numbers move with it.
                self._forgotten(role, old, dev_id)
                if role == "wearable":
                    self.keys.drop(old)
            if self.on_done:
                try:
                    self.on_done(role, dev_id, name)
                except Exception as e:
                    step(f"(could not save the name: {e})")
            # Its own reboot made the node again: this is the board we just checked.
            self._set(port, state="done", new_id=dev_id, id=dev_id, name=name, prov=True,
                      node=node_id(port))
        else:
            with self.lock:
                b = self.boards.get(port)
                last = b["steps"][-1] if b and b["steps"] else "setup failed"
            self._set(port, state="failed", msg=last)

    def retry(self, port):
        with self.lock:
            b = self.boards.get(port)
            if b is None or b["state"] in ("working", "checking"):
                return
            b["state"] = "checking"
        threading.Thread(target=self._probe, args=(port, 0), daemon=True).start()

    def snapshot(self):
        if not self.ok:
            return {"ok": False, "why": self.why_off, "site": None, "boards": []}
        with self.lock:
            boards = [{k: v for k, v in b.items() if k not in ("info", "node")}
                      for b in self.boards.values()]
        return {"ok": True, "site": self.site(), "boards": sorted(boards, key=lambda b: b["since"])}


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
