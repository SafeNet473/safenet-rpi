#!/usr/bin/env python3
"""SafeNet setup on the totem (Raspberry Pi): one firmware per board type, IDs set here.

Gives each board its identity over USB (protocol: common/sn_prov/sn_prov_proto.h):

  * the customer's company ID (chosen once with `init`): the manufacturer ID in
    the wearable's advertisement and the anchors' filter, and part of the mesh
    ID, so customers never hear or join each other
  * anchor nRF: an anchor ID 1-63. Its ESP32 copies the company ID from it
    (an Argon's ESP32 has no USB), so plug in only the nRF's USB.
  * wearable: a wearable ID 64-254 and its own voice key. The key is also
    written to ~/.safenet/voice_keys.json for the call bridge (sn_pc_call.py).
  * root ESP32 (the DevKit on the Pi): role root

    python3 safenet_provision.py init --name "Maple House"
    python3 safenet_provision.py run       # plug boards in one at a time
    python3 safenet_provision.py list

The dashboard (tools/safenet_dash.py, via tools/sn_setup.py) does the same for
anchor and wearable nRFs plugged into the Pi: guided setup, no terminal.

The root ESP32's port is normally held by safenet-mux. Stop the services while
you provision it:  sudo systemctl stop safenet-dash safenet-voice safenet-mux

Needs: pip install pyserial esptool. JLinkExe for wearable PCBs (SWD).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    sys.exit("pyserial is missing: pip install pyserial")

HERE = Path(__file__).resolve().parent
DEFAULT_FW_DIR = HERE / "firmware"
SAFENET_DIR = Path.home() / ".safenet"
DEFAULT_REGISTRY = SAFENET_DIR / "provisioning.json"
DEFAULT_KEYS = SAFENET_DIR / "voice_keys.json"

COMPANY_MIN, COMPANY_MAX = 0x0001, 0xFFFE
COMPANY_RESERVED = {0xFFFE}  # the team's bench value: never hand it to a customer
BENCH_COMPANY = 0xFFFE      # ...except with `init --bench`, to join the bench builds
ANCHOR_IDS = range(1, 64)
WEARABLE_IDS = range(64, 255)

# USB IDs -> what is probably on the other end.
ESP_USB = {(0x10C4, 0xEA60), (0x1A86, 0x7523), (0x1A86, 0x55D4), (0x0403, 0x6001)}
ZEPHYR_CDC_VID = 0x2FE3  # Zephyr's default USB VID: our nRF images
SEGGER_VID = 0x1366      # J-Link
UF2_BOOT_VIDS = {0x239A}  # Adafruit nRF52 UF2 bootloader

# The root's console moves from 115200 to the Pi link's 921600 a second after boot.
BAUDS = {"esp32": (115200, 921600), "nrf": (115200,), "unknown": (115200, 921600)}

# Whole lines only: USB can split a reply across reads (seen on the Pi 5:
# "board=safenet_weara" and no uid), so a match must reach the line's end.
PROV_RE = re.compile(r"SN-PROV v=\d+ [^\r\n]*(?=[\r\n])")
OK_RE = re.compile(r"SN-OK[^\r\n]*(?=[\r\n])")
ERR_RE = re.compile(r"SN-ERR[^\r\n]*(?=[\r\n])")


def say(msg: str = "") -> None:
    print(msg, flush=True)


class SetupError(Exception):
    """A board can't be set up (e.g. no free IDs left); the message says why."""


def company_of(info: dict) -> int:
    try:
        return int(info.get("company", "0"), 16)
    except ValueError:
        return 0


# --------------------------------------------------------------------------- registry
@dataclass
class Registry:
    path: Path
    company: int = 0
    name: str = ""
    devices: list = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "Registry":
        if not path.exists():
            return cls(path)
        d = json.loads(path.read_text())
        return cls(path, d.get("company", 0), d.get("name", ""), d.get("devices", []))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"company": self.company, "company_hex": f"0x{self.company:04X}",
                                   "name": self.name, "devices": self.devices}, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def find(self, uid: str, kind: str):
        for d in self.devices:
            if d["uid"] == uid and d["kind"] == kind:
                return d
        return None

    def root(self):
        for d in self.devices:
            if d["kind"] == "esp32" and d["role"] == "root":
                return d
        return None

    def used_ids(self, role: str) -> set:
        return {d["id"] for d in self.devices if d["kind"] == "nrf" and d["role"] == role}

    def pick_id(self, role: str, current: int, provisioned: bool, taken=()) -> int:
        """A board seen before keeps its ID. A new one keeps the ID it reports
        (built with, or set by an earlier run whose reply was lost) if that is
        free, so boards already labelled keep their labels; else it gets the
        lowest free one. `taken`: IDs in use by boards the registry doesn't
        know (heard on the mesh, built in before provisioning existed). They
        don't count against a board already provisioned for this company: the
        ID it reports was given to it, and it may be the one heard."""
        ids = ANCHOR_IDS if role == "anchor" else WEARABLE_IDS
        used = self.used_ids(role) | (set() if provisioned else set(taken))
        if current in ids and current not in used:
            return current
        for i in ids:
            if i not in used:
                return i
        raise SetupError(f"no free {role} IDs left for this company")

    def record(self, kind: str, role: str, uid: str, dev_id: int, board: str, port: str) -> None:
        d = self.find(uid, kind)
        entry = {"kind": kind, "role": role, "uid": uid, "id": dev_id, "board": board,
                 "port": stable_port(port), "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        if d:
            d.update(entry)
        else:
            self.devices.append(entry)
        self.save()


def stable_port(port: str) -> str:
    """The /dev/serial/by-id name of port (USB maker, product and serial), which
    names the same board next time; /dev/ttyACMn only says what was plugged in
    first. port itself when there is no such link (a pty, Windows)."""
    byid = Path("/dev/serial/by-id")
    try:
        real = os.path.realpath(port)
        for link in sorted(byid.iterdir()):
            if os.path.realpath(link) == real:
                return str(link)
    except OSError:
        pass
    return port


class Keys:
    """Voice keys for the call bridge: {"<wearable id>": "<32 hex>"}, mode 600."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def get(self, wid: int):
        return self.load().get(str(wid))

    def drop(self, wid: int) -> None:
        d = self.load()
        if d.pop(str(wid), None) is not None:
            self._write(d)

    def put(self, wid: int, key_hex: str) -> None:
        d = self.load()
        d[str(wid)] = key_hex
        self._write(d)

    def _write(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- device link
def parse_kv(line: str) -> dict:
    return dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv)


SN_ESP_WAIT_S = 3.0  # the nRF answers SN ESP within SN_PROV_ESP_TIMEOUT_MS (2 s)

PROV_CHECKS = {
    "kind": re.compile(r"nrf|esp32"),
    "role": re.compile(r"anchor|wearable|root"),
    "company": re.compile(r"0x[0-9a-fA-F]{4}"),
    "prov": re.compile(r"[01]"),
    "fw": re.compile(r"\d+(\.\d+)*"),
    "board": re.compile(r"[A-Za-z0-9_/]+"),
    "uid": re.compile(r"[0-9a-fA-F]+"),
}
NRF_CHECKS = {"id": re.compile(r"\d{1,3}"), "key": re.compile(r"[01]")}


def prov_ok(info: dict) -> bool:
    """A whole, well-formed SN-PROV. A board's USB console drops bytes when its
    transmit buffer overflows (the boot log, seen on the Pi 5 2026-12-02:
    "role=wear=2.0.0"), so a damaged reply is asked for again, never used."""
    checks = dict(PROV_CHECKS, **(NRF_CHECKS if info.get("kind") == "nrf" else {}))
    return all(k in info and pat.fullmatch(info[k]) for k, pat in checks.items())


class Device:
    """One board's console. Log lines may interleave; replies start with SN-."""

    def __init__(self, port: str, baud: int = 115200):
        self.port, self.baud = port, baud
        s = serial.Serial()
        s.port, s.baudrate, s.timeout = port, baud, 0.1
        s.dtr = False  # don't pulse an ESP32 DevKit's auto-reset on open
        s.rts = False
        s.open()
        self.s = s
        self.buf = ""

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass

    def send(self, line: str) -> None:
        """In small pieces: images before 2026-12-02 have a 16-byte console input
        ring, and overflowing it hangs their USB console until a reset."""
        data = (line + "\r\n").encode()
        for i in range(0, len(data), 8):
            self.s.write(data[i:i + 8])
            self.s.flush()
            time.sleep(0.01)

    def wait_for(self, patterns, timeout: float):
        end = time.time() + timeout
        while time.time() < end:
            try:
                chunk = self.s.read(256)
            except serial.SerialException:
                return None  # rebooted or unplugged
            if chunk:
                self.buf += chunk.decode("latin1", "replace")
                for pat in patterns:
                    m = pat.search(self.buf)
                    if m:
                        self.buf = self.buf[m.end():]
                        return m.group(0)
                self.buf = self.buf[-4096:]
        return None

    def query(self, timeout: float):
        end = time.time() + timeout
        while time.time() < end:
            self.send("SN?")
            line = self.wait_for([PROV_RE], 1.0)
            if line:
                info = parse_kv(line)
                if prov_ok(info):
                    return info
                time.sleep(0.3)  # damaged: let the console drain, ask again
        return None

    def command(self, line: str, timeout: float = 5.0):
        self.send(line)
        return self.wait_for([OK_RE, ERR_RE], timeout)

    def query_esp(self, timeout: float = 8.0):
        """The anchor nRF's own ESP32, through the nRF (SN ESP?, common
        2026-12-02). Returns (state, info): ("ok", its SN-PROV dict),
        ("old_esp", None) when the nRF says the ESP32 didn't answer (ESP32
        firmware from before SN ESP, or rebooting), ("old_nrf", None) when the
        nRF doesn't know SN ESP, ("none", None) for an nRF with no ESP32, or
        ("no_reply", None)."""
        end = time.time() + timeout
        state = "no_reply"
        while time.time() < end:
            self.send("SN ESP?")
            line = self.wait_for([PROV_RE, ERR_RE], SN_ESP_WAIT_S)
            if not line:
                continue
            if line.startswith("SN-PROV"):
                info = parse_kv(line)
                if prov_ok(info) and info.get("kind") == "esp32":
                    return "ok", info
                time.sleep(0.3)  # damaged: ask again
            elif "no ESP32" in line:
                return "none", None
            elif "unknown command" in line:
                return "old_nrf", None
            elif "did not answer" in line:
                state = "old_esp"  # or rebooting right now: ask until the time is up
            else:
                return "no_reply", None
        return state, None


class PortBusy(Exception):
    pass


def open_any(port: str, kind: str, timeout: float = 4.0):
    """Opens the port at whichever baud the board answers on. Returns (Device, info)."""
    for baud in BAUDS.get(kind, BAUDS["unknown"]):
        try:
            dev = Device(port, baud)
        except serial.SerialException as e:
            if "busy" in str(e).lower() or "denied" in str(e).lower() or "lock" in str(e).lower():
                raise PortBusy(str(e))
            return None, None
        info = dev.query(timeout)
        if info:
            return dev, info
        dev.close()
    return None, None


def query_port(port: str, kind: str = "unknown", timeout: float = 4.0):
    dev, info = open_any(port, kind, timeout)
    if dev:
        dev.close()
    return info


def esp_status(port: str, timeout: float = 8.0):
    """(state, info) of the anchor nRF on port's ESP32: see Device.query_esp."""
    dev, info = open_any(port, "nrf")
    if not dev:
        return "no_reply", None
    try:
        return dev.query_esp(timeout)
    finally:
        dev.close()


def wait_esp_company(port: str, company: int, timeout: float = 40.0):
    """After an anchor nRF is set up its ESP32 takes the company from the nRF's
    status frame and reboots once: up to ~15 s. Returns the last (state, info);
    state "ok" means it has the company."""
    end = time.time() + timeout
    last = ("no_reply", None)
    while time.time() < end:
        try:
            last = esp_status(port, min(8.0, max(1.0, end - time.time())))
        except PortBusy:
            last = ("no_reply", None)
        state, info = last
        if state in ("none", "old_nrf"):
            return last
        if state == "ok" and info.get("prov") == "1" and company_of(info) == company:
            return last
        time.sleep(2.0)
    if last[0] == "ok":
        return "other_company", last[1]
    return last


def esp_summary(state: str, info, company: int) -> str:
    """One line about an anchor's ESP32 for a person."""
    if state == "ok":
        if info.get("prov") != "1":
            return "its ESP32 isn't set up yet"
        c = company_of(info)
        if company and c != company:
            return f"its ESP32 still has company 0x{c:04X}"
        mesh = int(info["mesh"]) if str(info.get("mesh", "")).isdigit() else 0
        where = (f"on the mesh (layer {mesh})" if mesh > 0 else
                 "not on the mesh yet: is the root set up for this company?")
        return f"its ESP32 has company 0x{c:04X}, {where}"
    if state == "other_company":
        return f"its ESP32 kept company 0x{company_of(info):04X}"
    return {"old_esp": "its ESP32 runs firmware from before SN ESP: update it to join this site's mesh",
            "old_nrf": "its nRF firmware can't reach the ESP32 (before SN ESP)",
            "none": "no ESP32 on this board",
            }.get(state, "its ESP32 didn't answer")


def wait_back(port: str, kind: str, timeout: float = 20.0):
    end = time.time() + timeout
    time.sleep(1.0)
    while time.time() < end:
        try:
            info = query_port(port, kind, 2.5)
        except PortBusy:
            info = None
        if info:
            return info
        time.sleep(0.5)
    return None


# --------------------------------------------------------------------------- flashing
def manifest(fw_dir: Path) -> dict:
    m = fw_dir / "manifest.json"
    return json.loads(m.read_text()) if m.exists() else {}


def version_tuple(v: str):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0"))


def image_for(fw_dir: Path, role: str, board: str):
    """manifest.json maps "<role>/<board>" to an image file."""
    name = manifest(fw_dir).get("images", {}).get(f"{role}/{board}")
    return fw_dir / name if name else None


def flash_esp32(port: str, fw_dir: Path, role: str) -> bool:
    """The root and the anchors run different ESP32 images (safenet-root,
    safenet-anchor/esp): firmware/esp32_root/ or firmware/esp32_anchor/."""
    args = fw_dir / f"esp32_{role}" / "flash_args"
    if not args.exists():
        say(f"  no ESP32 {role} image in {args.parent}")
        return False
    say(f"  flashing the ESP32 {role} image (about 30 s)...")
    r = subprocess.run([sys.executable, "-m", "esptool", "--chip", "esp32", "-p", port,
                        "-b", "115200", "write_flash", "@flash_args"], cwd=args.parent)
    return r.returncode == 0


def find_uf2_drive(timeout: float):
    """A mounted UF2 bootloader drive holds INFO_UF2.TXT. A headless Pi mounts
    nothing by itself, so new FAT partitions get mounted with udisksctl."""
    end = time.time() + timeout
    tried = set()
    while time.time() < end:
        cands = []
        if os.name == "nt":
            cands = [Path(f"{c}:/") for c in "DEFGHIJKLMNOPQRSTUVWXYZ"]
        else:
            try:
                for line in Path("/proc/mounts").read_text().splitlines():
                    cands.append(Path(line.split()[1].replace("\\040", " ")))
            except OSError:
                pass
        for c in cands:
            try:
                if (c / "INFO_UF2.TXT").exists():
                    return c
            except OSError:
                pass
        if os.name != "nt" and shutil.which("lsblk") and shutil.which("udisksctl"):
            out = subprocess.run(["lsblk", "-rno", "PATH,FSTYPE,MOUNTPOINT"],
                                 capture_output=True, text=True).stdout
            for row in out.splitlines():
                p = row.split()
                if len(p) == 2 and p[1] == "vfat" and p[0] not in tried:
                    tried.add(p[0])
                    subprocess.run(["udisksctl", "mount", "-b", p[0]], capture_output=True)
        time.sleep(0.5)
    return None


def flash_uf2(dev, image: Path) -> bool:
    if not image or not image.exists():
        say(f"  no image {image}")
        return False
    if dev is not None:
        reply = dev.command("SN BOOT", 3.0)
        dev.close()
        if not reply or not reply.startswith("SN-OK"):
            say("  the board did not jump into its bootloader by itself.")
            dev = None
    if dev is None:
        say("  double-tap the board's reset button now...")
    drive = find_uf2_drive(60)
    if not drive:
        say("  no UF2 drive appeared")
        return False
    say(f"  copying {image.name} to {drive} ...")
    try:
        shutil.copyfile(image, drive / image.name)
    except OSError:
        pass  # the drive vanishes as the board reboots mid-copy: normal
    time.sleep(5)
    return True


def flash_pcb_jlink(hexfile: Path) -> bool:
    """The team's rules for the wearable PCB (.claude/skills/flash-wearable-pcb):
    JLinkExe loadfile at 100 kHz, never a full erase (it would reset REGOUT0
    and wipe the factory BLE MAC). loadfile leaves the settings page, so the
    IDs and voice key survive."""
    exe = shutil.which("JLinkExe")
    if not exe:
        say("  JLinkExe is not installed: flash the PCB by hand, then plug its USB in again")
        return False
    if not hexfile or not hexfile.exists():
        say(f"  no PCB image {hexfile}")
        return False
    with tempfile.TemporaryDirectory() as t:
        cmd = Path(t) / "flash.jlink"
        cmd.write_text(f"connect\nr\nh\nloadfile {hexfile.resolve()}\nr\ng\nexit\n")
        for attempt in range(1, 4):
            r = subprocess.run([exe, "-device", "NRF52840_XXAA", "-if", "SWD", "-speed", "100",
                                "-autoconnect", "1", "-NoGui", "1", "-CommandFile", str(cmd)],
                               capture_output=True, text=True, timeout=120)
            if "Verifying flash" in r.stdout and "Done" in r.stdout and "O.K." in r.stdout:
                return True
            say(f"  JLink attempt {attempt} failed; reseat the clip")
    return False


# --------------------------------------------------------------------------- provisioning
def classify(p) -> str:
    vid = p.vid or 0
    if (vid, p.pid or 0) in ESP_USB:
        return "esp32"
    if vid == ZEPHYR_CDC_VID:
        return "nrf"
    if vid == SEGGER_VID:
        return "jlink"
    if vid in UF2_BOOT_VIDS:
        return "uf2boot"
    return "unknown"


def ask(prompt: str, choices: list, default=None, auto: bool = False) -> str:
    if auto and default:
        say(f"{prompt} -> {default}")
        return default
    opts = "/".join(c.upper() if c == default else c for c in choices)
    while True:
        a = input(f"{prompt} [{opts}] ").strip().lower() or (default or "")
        if a in choices:
            return a


def matches(info: dict, company: int, kind: str, role: str, dev_id: int, want_key: bool) -> bool:
    try:
        ok = info.get("prov") == "1" and int(info.get("company", "0"), 16) == company
    except ValueError:
        return False
    if kind == "esp32":
        return ok and info.get("role") == role
    return ok and int(info.get("id", 0)) == dev_id and (info.get("key") == "1" or not want_key)


def esp32_role(known, reg: Registry, args, uid: str = None) -> str:
    """Root or anchor for this ESP32: as recorded, as asked, or the first one
    of a company is offered as its root. Only one root per company."""
    root = reg.root()
    if known:
        role = known["role"]
    elif args.role in ("root", "anchor"):
        role = args.role
    elif root is None:
        role = ask("  this company has no root yet. Is this the root (the ESP32 on the Pi)?",
                   ["root", "anchor"], "root", args.yes)
    else:
        role = "anchor"
    if role == "root" and root and root["uid"] != uid:
        say(f"  there is already a root ({root['uid']}); this one becomes an anchor")
        role = "anchor"
    return role


def is_set_up(info: dict, reg: Registry, keys: Keys) -> bool:
    """An nRF that already carries this company's identity, as the registry
    knows it (and, for a wearable, with a voice key on both sides)."""
    known = reg.find(info.get("uid", "?"), "nrf")
    if not known or not matches(info, reg.company, "nrf", info.get("role"), known["id"], False):
        return False
    return info.get("role") != "wearable" or (info.get("key") == "1" and bool(keys.get(known["id"])))


def plan_nrf(info: dict, reg: Registry, keys: Keys, new_key: bool = True, taken=(),
             want_id=None):
    """The ID, voice key and SN SET line for an anchor or wearable nRF that
    answered SN?. Asks nothing. Returns (role, dev_id, key_hex, cmd); with
    new_key=False a new wearable's key is left out (key_hex None), to show
    the plan before running it. taken: see Registry.pick_id. want_id: an ID
    the user chose (the caller has checked it), instead of the planned one."""
    role = info["role"]
    known = reg.find(info.get("uid", "?"), "nrf")
    prov = info.get("prov") == "1" and company_of(info) == reg.company
    if want_id is not None:
        dev_id = want_id
    else:
        dev_id = known["id"] if known else reg.pick_id(role, int(info.get("id", 0)), prov, taken)
    cmd = f"SN SET company=0x{reg.company:04X} id={dev_id}"
    key_hex = None
    if role == "wearable":
        # A key only for the same board under the same ID: a new ID (or an ID
        # taken from another board) gets a fresh one.
        key_hex = keys.get(dev_id) if known and known["id"] == dev_id else None
        if not key_hex and new_key:
            key_hex = secrets.token_hex(16)
        cmd += f" key={key_hex}"
    return role, dev_id, key_hex, cmd


def apply_identity(port: str, kind: str, info: dict, reg: Registry, keys: Keys, role: str,
                   dev_id: int, key_hex, cmd: str, log=say) -> bool:
    """Writes cmd unless the board already matches, waits for the reboot,
    checks what it reports and records it. The caller has asked about moving
    a board from another company."""
    uid, board = info.get("uid", "?"), info.get("board", "?")
    if matches(info, reg.company, kind, role, dev_id, want_key=False) and \
            (kind != "nrf" or role != "wearable" or (info.get("key") == "1" and keys.get(dev_id))):
        log("  already set up for this company")
    else:
        dev, _ = open_any(port, kind)
        if not dev:
            log("  lost the board")
            return False
        if key_hex:
            # Before sending: SET reboots the board, and firmware before
            # 2026-12-02 reboots before its SN-OK leaves (printk waits up to 1 s
            # in the log thread), so a missing reply can still mean the board
            # took the key. A key that didn't take is replaced on the next run.
            keys.put(dev_id, key_hex)
        try:
            reply = dev.command(cmd, 5.0)
        finally:
            dev.close()
        if reply and not reply.startswith("SN-OK"):
            log(f"  the board refused: {reply}")
            return False
        if not reply:
            log("  no reply (it may have rebooted first): checking what it reports")
        info = wait_back(port, kind)
        if not info:
            log("  the board did not come back after saving")
            return False

    if not matches(info, reg.company, kind, role, dev_id, want_key=key_hex is not None):
        log(f"  VERIFY FAILED: the board reports {info}")
        return False
    reg.record(kind, role, uid, dev_id, board, port)
    return True


def provision(port: str, hint: str, reg: Registry, keys: Keys, fw_dir: Path, args) -> bool:
    say(f"\n== {port} ({hint})")
    try:
        dev, info = open_any(port, hint, 6.0)
    except PortBusy as e:
        say(f"  {port} is in use ({e}). On the totem: "
            "sudo systemctl stop safenet-dash safenet-voice safenet-mux")
        return False

    if info is None:
        say("  no reply to SN? (blank board, or firmware from before provisioning)")
        if hint == "esp32":
            role = esp32_role(None, reg, args)
            if ask(f"  flash the ESP32 {role} firmware?", ["y", "n"], "y", args.yes) == "n":
                return False
            if not flash_esp32(port, fw_dir, role):
                return False
        elif hint == "nrf":
            role = args.role or ask("  anchor or wearable?", ["anchor", "wearable"])
            board = ask("  which board?", ["promicro_nrf52840", "particle_argon"],
                        "promicro_nrf52840", args.yes)
            if not flash_uf2(None, image_for(fw_dir, role, board)):
                return False
        else:
            return False
        info = wait_back(port, hint)
        if info is None:
            say("  still no reply after flashing; check the board and try again")
            return False
        dev = None
    elif args.update and version_tuple(info.get("fw")) < version_tuple(manifest(fw_dir).get("fw", "0")):
        say(f"  firmware {info.get('fw')} is older than {manifest(fw_dir).get('fw')}: updating")
        kind, board = info.get("kind"), info.get("board", "")
        if kind == "esp32":
            dev.close()
            flash_esp32(port, fw_dir, info.get("role"))
        elif board == "safenet_wearable":
            dev.close()
            flash_pcb_jlink(image_for(fw_dir, info.get("role"), board))
        else:
            flash_uf2(dev, image_for(fw_dir, info.get("role"), board))
        dev = None
        info = wait_back(port, info.get("kind", hint)) or info

    if dev:
        dev.close()
    kind, uid, board = info.get("kind"), info.get("uid", "?"), info.get("board", "?")
    say(f"  found {kind} {info.get('role')} on {board}, fw {info.get('fw')}, uid {uid}, "
        f"company {info.get('company')}, id {info.get('id')}, provisioned {info.get('prov')}")

    known = reg.find(uid, kind)
    key_hex = None
    if kind == "esp32":
        role = esp32_role(known, reg, args, uid)
        if info.get("role") != role:
            # The image is the role: a root needs the root image.
            say(f"  this ESP32 runs the {info.get('role')} image; it needs the {role} image")
            if ask(f"  flash the ESP32 {role} firmware?", ["y", "n"], "y", args.yes) == "n":
                return False
            if not flash_esp32(port, fw_dir, role):
                return False
            info = wait_back(port, kind)
            if info is None:
                say("  still no reply after flashing; check the board and try again")
                return False
        cmd, dev_id = f"SN SET company=0x{reg.company:04X} role={role}", 0
    else:
        try:
            role, dev_id, key_hex, cmd = plan_nrf(info, reg, keys)
        except SetupError as e:
            say(f"  {e}")
            return False

    other = company_of(info)
    if info.get("prov") == "1" and other != reg.company and not args.yes:
        if ask(f"  this board belongs to company 0x{other:04X}. Move it to "
               f"0x{reg.company:04X}?", ["y", "n"], "n") == "n":
            return False
    if not apply_identity(port, kind, info, reg, keys, role, dev_id, key_hex, cmd):
        return False
    label = f"ESP32 {role.upper()}" if kind == "esp32" else f"{role.upper()} {dev_id}"
    say(f"  OK  {label}  company 0x{reg.company:04X}  (write this on the board)")
    if kind == "nrf" and role == "anchor":
        say("  waiting for its ESP32 to take the company (it restarts once by itself)...")
        st, einfo = wait_esp_company(port, reg.company)
        say(f"  {esp_summary(st, einfo, reg.company)}")
    return True


def ports_now() -> dict:
    return {p.device: p for p in list_ports.comports()}


def cmd_run(args) -> int:
    reg = Registry.load(args.registry)
    if not reg.company:
        say('No company yet. Run:  safenet_provision.py init --name "<customer>"')
        return 1
    keys = Keys(args.keys)
    fw_dir = Path(args.firmware)
    say(f"Company 0x{reg.company:04X} {reg.name!r}: {len(reg.devices)} boards so far.")

    if args.port:
        hint = "unknown"
        for p in list_ports.comports():
            if p.device == args.port:
                hint = classify(p)
        if hint in ("unknown", "jlink"):
            info = query_port(args.port, "unknown")
            hint = info["kind"] if info else hint
        return 0 if provision(args.port, hint, reg, keys, fw_dir, args) else 2

    seen = set(ports_now())
    say("Plug in one board at a time (Ctrl+C to finish).")
    try:
        while True:
            now = ports_now()
            for dev, p in now.items():
                if dev in seen:
                    continue
                kind = classify(p)
                if kind == "uf2boot":
                    say(f"\n{dev}: a board in UF2 bootloader mode. Press its reset once.")
                elif kind == "jlink":
                    say(f"\n{dev}: a J-Link. Plug the wearable PCB's own USB in to set it up; "
                        "--update reflashes it over SWD")
                elif kind != "unknown":
                    time.sleep(1.5)  # let it boot
                    provision(dev, kind, reg, keys, fw_dir, args)
                    say("\nNext board (Ctrl+C to finish).")
            seen = set(ports_now())
            time.sleep(0.5)
    except KeyboardInterrupt:
        say("")
    return cmd_list(args)


def cmd_init(args) -> int:
    reg = Registry.load(args.registry)
    if reg.company and not args.force:
        say(f"Company 0x{reg.company:04X} ({reg.name}) is already set up in {args.registry}. "
            "Use --force to start over.")
        return 1
    if args.bench:
        company = BENCH_COMPANY
    elif args.company is not None:
        company = int(args.company, 0)
    else:
        company = random.choice([c for c in range(COMPANY_MIN, COMPANY_MAX + 1)
                                 if c not in COMPANY_RESERVED])
    if not COMPANY_MIN <= company <= COMPANY_MAX or (company in COMPANY_RESERVED and not args.bench):
        say("company must be 0x0001..0xFFFD (0xFFFE is the bench value, 0xFFFF the default)")
        return 1
    reg = Registry(args.registry, company, args.name or "", [])
    reg.save()
    say(f"Company ID 0x{company:04X} ({reg.name or 'unnamed'}) saved to {args.registry}")
    return 0


def cmd_list(args) -> int:
    reg = Registry.load(args.registry)
    keys = Keys(args.keys).load()
    say(f"Company 0x{reg.company:04X} {reg.name!r}")
    for d in sorted(reg.devices, key=lambda d: (d["kind"], d["role"], d["id"])):
        ident = d["role"] if d["kind"] == "esp32" else f"{d['role']} {d['id']}"
        extra = ""
        if d["role"] == "wearable":
            extra = "  key ok" if str(d["id"]) in keys else "  NO KEY on the Pi"
        say(f"  {d['kind']:6} {ident:14} {d.get('board', ''):20} uid={d['uid']}  {d['time']}{extra}")
    if reg.devices and not reg.root():
        say("  WARNING: no root ESP32 yet")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    ap.add_argument("--keys", type=Path, default=DEFAULT_KEYS,
                    help="voice keys for the call bridge (sn_pc_call.py --keys)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("init", help="choose this customer's company ID")
    a.add_argument("--company", help="0x0001..0xFFFD (default: random)")
    a.add_argument("--name", help="customer / site name")
    a.add_argument("--force", action="store_true")
    a.add_argument("--bench", action="store_true",
                   help="use the bench company 0xFFFE, so boards set up here keep working "
                        "with bench builds (-DCONFIG_SN_COMPANY_ID=0xFFFE)")
    a.set_defaults(fn=cmd_init)

    a = sub.add_parser("run", help="set up boards as they are plugged in")
    a.add_argument("--port", help="only this serial port, then exit")
    a.add_argument("--firmware", default=str(DEFAULT_FW_DIR))
    a.add_argument("--role", choices=["root", "anchor", "wearable"],
                   help="skip the question (ESP32: root/anchor; blank nRF: anchor/wearable)")
    a.add_argument("--update", action="store_true", help="reflash boards with older firmware")
    a.add_argument("--yes", action="store_true", help="accept the defaults without asking")
    a.set_defaults(fn=cmd_run)

    a = sub.add_parser("list", help="this company's boards")
    a.set_defaults(fn=cmd_list)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
