"""End-to-end test of safenet_provision.py against fake boards on pseudo-terminals.
The fakes (fake_board.c) answer with the real sn_prov_parse.c.
Run: python3 tools/provision/test/test_provision.py"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import tty
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))
import safenet_provision as sp  # noqa: E402

TMP = Path(tempfile.mkdtemp())
FAKE = TMP / "fake_board"
subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(REPO / "common" / "sn_prov"),
                "-o", str(FAKE), str(HERE / "fake_board.c"),
                str(REPO / "common" / "sn_prov" / "sn_prov_parse.c")], check=True)
procs = []


def board(kind, name, **env):
    master, slave = os.openpty()
    tty.setraw(slave)
    e = dict(os.environ, **{k.upper(): str(v) for k, v in env.items()})
    procs.append(subprocess.Popen([str(FAKE), kind, str(TMP / f"{name}.state"), str(master)],
                                  pass_fds=(master,), env=e))
    return os.ttyname(slave)


reg_path, keys_path = TMP / "reg.json", TMP / "keys.json"
fails = 0


def run(*argv):
    return sp.main(["--registry", str(reg_path), "--keys", str(keys_path), *argv])


def check(cond, what):
    global fails
    print(("ok   " if cond else "FAIL ") + what)
    fails += 0 if cond else 1


check(run("run", "--port", "/nonexistent") == 1, "run before init is refused")
check(run("init", "--company", "0xFFFE") == 1, "the bench company 0xFFFE is refused")
check(run("init", "--company", "0x1234", "--name", "Test House") == 0, "init company 0x1234")
check(run("init", "--company", "7") == 1, "a second init needs --force")

root = board("esp32", "root", fake_esp_image="root")
check(run("run", "--port", root, "--yes") == 0, "first ESP32 set up")
check(sp.query_port(root, "esp32").get("role") == "root", "it became the root")
esp2 = board("esp32", "esp2", fake_uid="aabbccddeeff")
check(run("run", "--port", esp2, "--yes") == 0, "second ESP32 set up")
check(sp.query_port(esp2, "esp32").get("role") == "anchor", "the second ESP32 is an anchor")
# The image is the role: an anchor image refuses to become the root, and with
# no root image to flash the tool stops instead of setting it up as root.
esp3 = board("esp32", "esp3", fake_uid="cccccccccccc")
dev, _ = sp.open_any(esp3, "esp32")
check((dev.command("SN SET company=0x1234 role=root") or "").startswith("SN-ERR"),
      "an anchor-image ESP32 refuses role=root")
dev.close()
os.rename(reg_path, str(reg_path) + ".bak")
check(run("init", "--company", "0x4321", "--name", "Other House") == 0, "init a second company")
check(run("run", "--port", esp3, "--yes") != 0, "no root image: the anchor image isn't made a root")
os.replace(str(reg_path) + ".bak", reg_path)

# An Argon anchor built as ID 3 keeps ID 3; a Pro Micro anchor built as 1 keeps 1.
argon = board("anchor", "argon", fake_id=3, fake_board="particle_argon", fake_uid="aaaa000000000003")
check(run("run", "--port", argon) == 0, "Argon anchor set up")
pm = board("anchor", "pm", fake_uid="bbbb000000000001")
check(run("run", "--port", pm) == 0, "Pro Micro anchor set up")
pm2 = board("anchor", "pm2", fake_id=3, fake_uid="cccc000000000002")
check(run("run", "--port", pm2) == 0, "a third anchor also built as 3")

# Wearable PCBs built as 91 and 92 keep their IDs and get a key each.
w91 = board("wearable", "w91", fake_id=91, fake_board="safenet_wearable", fake_uid="22645b0c88839bc1")
check(run("run", "--port", w91) == 0, "wearable PCB 91 set up")
w92 = board("wearable", "w92", fake_id=92, fake_board="safenet_wearable", fake_uid="8ac3c6774fb34b27")
check(run("run", "--port", w92) == 0, "wearable PCB 92 set up")
check(run("run", "--port", w91) == 0, "running wearable 91 again changes nothing")

reg = sp.Registry.load(reg_path)
ids = {(d["role"], d["uid"]): d["id"] for d in reg.devices if d["kind"] == "nrf"}
check(ids.get(("anchor", "aaaa000000000003")) == 3, "the Argon kept ID 3")
check(ids.get(("anchor", "bbbb000000000001")) == 1, "the Pro Micro kept ID 1")
check(ids.get(("anchor", "cccc000000000002")) == 2, "the clashing anchor got the free ID 2")
check(ids.get(("wearable", "22645b0c88839bc1")) == 91 and ids.get(("wearable", "8ac3c6774fb34b27")) == 92,
      "the wearables kept 91 and 92")
check(sum(1 for d in reg.devices if d["role"] == "root") == 1, "exactly one root")

for port, want in ((argon, {"company": "0x1234", "id": "3", "prov": "1"}),
                   (w91, {"company": "0x1234", "id": "91", "prov": "1", "key": "1"}),
                   (root, {"company": "0x1234", "role": "root", "prov": "1"})):
    info = sp.query_port(port)
    check(info is not None and all(info.get(k) == v for k, v in want.items()),
          f"{port} reports {want}")

keys = json.loads(keys_path.read_text())
check(set(keys) == {"91", "92"} and all(len(k) == 32 for k in keys.values()), "a key per wearable")
check(keys["91"] != keys["92"], "the keys differ")
check(stat.S_IMODE(keys_path.stat().st_mode) == 0o600, "the key file is private (600)")
k91 = keys["91"]
run("run", "--port", w91)
check(json.loads(keys_path.read_text())["91"] == k91, "re-running keeps wearable 91's key")

d = sp.Device(argon)
r = d.command("SN SET company=0x1234 id=99")
d.close()
check(r is not None and r.startswith("SN-ERR"), f"the anchor refuses id 99 ({r})")

for p in procs:
    p.kill()
print("FAILED" if fails else "all passed", f"({fails} failures)")
sys.exit(1 if fails else 0)
