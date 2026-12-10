"""Tests for the dashboard's guided setup (sn_setup.py + safenet_dash's /setup/
endpoints) against fake boards on pseudo-terminals, which answer through the
real common/sn_prov parser (provision/test/fake_board.c). Needs pyserial and a
C compiler:
    python3 tools/test_setup.py"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tty
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import safenet_dash as d  # noqa: E402
import sn_setup  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

sp = sn_setup.sp
assert sp, sn_setup.IMPORT_ERROR
T = Path(tempfile.mkdtemp())
FAKE = T / "fake_board"
subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(REPO / "common" / "sn_prov"),
                "-o", str(FAKE), str(HERE / "provision" / "test" / "fake_board.c"),
                str(REPO / "common" / "sn_prov" / "sn_prov_parse.c")], check=True)
procs, plugged = [], {}


def board(kind, name, **env):
    master, slave = os.openpty()
    tty.setraw(slave)
    e = dict(os.environ, **{k.upper(): str(v) for k, v in env.items()})
    procs.append(subprocess.Popen([str(FAKE), kind, str(T / f"{name}.state"), str(master)],
                                  pass_fds=(master,), env=e))
    return os.ttyname(slave)


def silent():
    """A port where nothing answers: firmware from before provisioning."""
    master, slave = os.openpty()
    tty.setraw(slave)
    plugged.setdefault("_keep", []).append(master)
    return os.ttyname(slave)


ok = True


def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name)


def wait(port, states, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        st.scan()
        b = next((b for b in st.snapshot()["boards"] if b["port"] == port), None)
        if b and b["state"] in states:
            return b
        time.sleep(0.1)
    return b


reg_path, keys_path = T / "reg.json", T / "keys.json"
done = []
st = sn_setup.Setup(registry=reg_path, keys=keys_path, ports=lambda: dict(plugged_ports),
                    on_done=lambda *a: done.append(a), settle_s=0, esp_wait_s=8)
plugged_ports = {}

state = d.State("/dev/null", str(T / "names.json"))
state.setup = st
srv = ThreadingHTTPServer(("127.0.0.1", 0), d.make_handler(state))
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"


def post(path, body):
    r = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                               headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(r, timeout=5).status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def snap():
    return json.loads(urllib.request.urlopen(base + "/state", timeout=5).read())["setup"]


# --- no site yet: a wearable is listed, but can't be set up until the site exists
w91 = board("wearable", "w91", fake_id=91, fake_board="safenet_wearable", fake_uid="22645b0c88839bc1")
plugged_ports[w91] = "91"
b = wait(w91, ("ready",))
check("no site: page asks for one", snap()["site"] is None)
check("new wearable listed as ready, keeps its build ID 91", b["state"] == "ready" and b["new_id"] == 91
      and b["role"] == "wearable")
check("set up before the site exists -> 409", post("/setup/start", {"port": w91})[0] == 409)

# --- the team's bench: init --bench (0xFFFE), refused without --bench
check("0xFFFE needs --bench", sp.main(["--registry", str(reg_path), "init", "--company", "0xFFFE"]) == 1)
check("init --bench", sp.main(["--registry", str(reg_path), "init", "--bench", "--name", "Bench"]) == 0)
check("site is 0xFFFE", snap()["site"]["company"] == "0xFFFE" and "bench" not in snap()["site"])
check("a second site from the page -> 409", post("/setup/site", {"name": "Other"})[0] == 409)

# --- set up wearable 91 from the page
check("start -> 204", post("/setup/start", {"port": w91, "name": "Grandma"})[0] == 204)
b = wait(w91, ("done", "failed"), 30)
check(f"wearable 91 set up ({b['state']}: {b['msg']})", b["state"] == "done" and b["new_id"] == 91)
info = sp.query_port(w91, "nrf")
check("board reports company 0xfffe, id 91, key, provisioned",
      info and info["company"].lower() == "0xfffe" and info["id"] == "91" and info["key"] == "1"
      and info["prov"] == "1")
keys = json.loads(keys_path.read_text())
check("Pi keeps its voice key", len(keys.get("91", "")) == 32)
check("on_done got the wearer's name", done == [("wearable", 91, "Grandma")])
reg = sp.Registry.load(reg_path)
check("registry has it", any(x["uid"] == "22645b0c88839bc1" and x["id"] == 91 for x in reg.devices))
check("the steps were shown", len(b["steps"]) >= 2)

# --- unplug, plug in again: already set up, nothing to do
del plugged_ports[w91]
st.scan()
check("unplugged: gone from the page", not snap()["boards"])
plugged_ports[w91] = "91"
b = wait(w91, ("already",))
check("plugged in again: already set up", b["state"] == "already" and b["new_id"] == 91)
check("start on an already set up board -> 409", post("/setup/start", {"port": w91})[0] == 409)

# --- a second wearable also built as 91 gets the next free ID
w91b = board("wearable", "w91b", fake_id=91, fake_board="safenet_wearable", fake_uid="aaaabbbbccccdddd")
plugged_ports[w91b] = "x"
b = wait(w91b, ("ready",))
check("clashing build ID: offered 64, the lowest free", b["new_id"] == 64)
check("start -> 204", post("/setup/start", {"port": w91b})[0] == 204)
b = wait(w91b, ("done", "failed"), 30)
check("second wearable set up as 64", b["state"] == "done" and b["new_id"] == 64)
keys = json.loads(keys_path.read_text())
check("its own key", keys.get("64") and keys["64"] != keys["91"])
check("no name: on_done with an empty name", done[-1] == ("wearable", 64, ""))

# --- firmware that reboots before its SN-OK leaves: set up by read-back, key kept
ws = board("wearable", "ws", fake_id=95, fake_board="safenet_wearable", fake_uid="5151515151515151",
           fake_silent_ok=1)
plugged_ports[ws] = "s"
b = wait(ws, ("ready",))
check("start -> 204", post("/setup/start", {"port": ws})[0] == 204)
b = wait(ws, ("done", "failed"), 30)
check(f"no SN-OK: still set up by read-back ({b['state']}: {b['msg']})", b["state"] == "done")
check("no SN-OK: the Pi kept its key", len(json.loads(keys_path.read_text()).get("95", "")) == 32)

# --- set up on the board but not in the registry (a lost reply): keeps its ID
wl = board("wearable", "wl", fake_id=96, fake_board="safenet_wearable", fake_uid="6161616161616161")
dev, _ = sp.open_any(wl, "nrf")
dev.command("SN SET company=0xFFFE id=96 key=" + "ab" * 16)
dev.close()
time.sleep(0.5)
plugged_ports[wl] = "l"
b = wait(wl, ("ready",))
check("provisioned but unregistered: offered its own ID 96", b["new_id"] == 96)
check("start -> 204", post("/setup/start", {"port": wl})[0] == 204)
b = wait(wl, ("done", "failed"), 30)
k96 = json.loads(keys_path.read_text()).get("96", "")
check("it gets a key the Pi knows (not the unknown one)", b["state"] == "done" and len(k96) == 32
      and k96 != "ab" * 16)

# --- a board that reboots between two scans (SN ERASE, a reflash) is probed again
dev, _ = sp.open_any(w91, "nrf")
dev.command("SN ERASE")
dev.close()
time.sleep(0.5)
st.scan()
check("erased, same node: the card doesn't know yet", wait(w91, ("already",), 2)["state"] == "already")
os.utime(w91)  # stands in for the node being made again: new ctime
b = wait(w91, ("ready",))
check("node made again: probed, ready, keeps 91 (known board)", b["state"] == "ready" and b["new_id"] == 91)
check("start -> 204", post("/setup/start", {"port": w91})[0] == 204)
b = wait(w91, ("done", "failed"), 30)
check("set up again: done", b["state"] == "done")
check("done survives the next scans", wait(w91, ("ready", "already"), 2)["state"] == "done")
check("node not in the page's JSON", "node" not in snap()["boards"][0])

# --- a board from another site needs an explicit move
other = board("anchor", "other", fake_uid="0101010101010101")
dev, _ = sp.open_any(other, "nrf")
dev.command("SN SET company=0x1234 id=5")
dev.close()
time.sleep(0.5)
plugged_ports[other] = "o"
b = wait(other, ("other",))
check("another site's anchor: 'other'", b["state"] == "other" and "0x1234" in b["msg"])
code, why = post("/setup/start", {"port": other})
check("without move -> 409", code == 409 and "another site" in why)
check("with move -> 204", post("/setup/start", {"port": other, "move": True})[0] == 204)
b = wait(other, ("done", "failed"), 30)
info = sp.query_port(other, "nrf")
check("anchor moved here, keeps ID 5", b["state"] == "done" and info["company"].lower() == "0xfffe"
      and info["id"] == "5")

check("moved anchor: its ESP32 took the company", b.get("esp", {}).get("state") == "ok"
      and b["esp"]["company"].lower() == "0xfffe" and any("ESP32 has company 0xFFFE" in x for x in b["steps"]))

# --- an Argon: its ESP32 through the nRF (SN ESP?, SN_T_PROV)
ar = board("anchor", "ar", fake_id=6, fake_board="particle_argon", fake_uid="9191919191919191",
           fake_esp_mesh=2, fake_esp_adopt_ms=1500)
plugged_ports[ar] = "ar"
b = wait(ar, ("ready",))
check("new Argon: the card shows its ESP32 isn't set up", b.get("esp", {}).get("state") == "ok"
      and not b["esp"]["prov"] and "isn't set up" in b["esp"]["text"])
check("start -> 204", post("/setup/start", {"port": ar})[0] == 204)
b = wait(ar, ("done", "failed"), 30)
check(f"Argon set up, ESP32 on the mesh ({b['steps'][-1]})", b["state"] == "done"
      and b["esp"]["state"] == "ok" and b["esp"]["mesh"] == 2 and "layer 2" in b["steps"][-1]
      and b["steps"][-1].startswith("Checked:"))
dev, _ = sp.open_any(ar, "nrf")
check("SN ESP ERASE reaches the ESP32", dev.command("SN ESP ERASE", 3).startswith("SN-OK"))
check("right after: the ESP32 has nothing", dev.query_esp(3)[1]["prov"] == "0")
time.sleep(1.7)
check("then takes the company back from its nRF", dev.query_esp(3)[1]["prov"] == "1")
check("SN ESP with a bad command: refused", dev.command("SN ESP BOOT", 3).startswith("SN-ERR"))
dev.close()

old_esp = board("anchor", "oe", fake_id=7, fake_board="particle_argon", fake_uid="a1a1a1a1a1a1a1a1",
                fake_esp="old")
plugged_ports[old_esp] = "oe"
b = wait(old_esp, ("ready",), 20)
check("old ESP32 firmware: the card says so", b.get("esp", {}).get("state") == "old_esp")
check("start -> 204", post("/setup/start", {"port": old_esp})[0] == 204)
b = wait(old_esp, ("done", "failed"), 40)
check("old ESP32: the nRF is still set up, with a note", b["state"] == "done"
      and b["steps"][-1].startswith("Note:") and "before SN ESP" in b["steps"][-1])

on = board("anchor", "on", fake_id=8, fake_uid="b1b1b1b1b1b1b1b1", fake_esp="nrfold")
plugged_ports[on] = "on"
b = wait(on, ("ready",), 20)
check("nRF without SN ESP: said so", b.get("esp", {}).get("state") == "old_nrf")
dev, _ = sp.open_any(on, "nrf")
check("esp_status on a wearable: none", sp.esp_status(w91, 3)[0] == "none")
dev.close()

# --- old firmware: no reply
old = silent()
plugged_ports[old] = "old"
b = wait(old, ("no_reply",), 20)
check("silent board: needs new firmware", b["state"] == "no_reply")
check("retry -> 204", post("/setup/retry", {"port": old})[0] == 204)

# --- a reply split across two USB reads (Pi 5, 2026-12-02) is read whole
m, sl = os.openpty()
tty.setraw(sl)
dev = sp.Device(os.ttyname(sl))
line = (b"SN-PROV v=2 kind=nrf role=wearable company=0xfffe id=91 key=0 prov=0 fw=2.0.0 "
        b"board=safenet_wearable uid=22645b0c88839bc1\r\n")


def halves():
    time.sleep(0.3)
    os.write(m, line[:60])
    time.sleep(0.3)
    os.write(m, line[60:])


threading.Thread(target=halves, daemon=True).start()
got = dev.wait_for([sp.PROV_RE], 3.0)
dev.close()
check("split reply read to its end", got and sp.parse_kv(got).get("uid") == "22645b0c88839bc1"
      and sp.parse_kv(got).get("board") == "safenet_wearable")

# --- a reply with bytes dropped in the middle is asked for again
check("damaged reply rejected", not sp.prov_ok(sp.parse_kv(
    "SN-PROV v=2 kind=nrf role=wear=2.0.0 board=safenet_wearable uid=22645b0c88839bc1")))
check("whole reply accepted", sp.prov_ok(sp.parse_kv(line.decode())))
check("ESP32 reply (no id/key) accepted", sp.prov_ok(sp.parse_kv(
    "SN-PROV v=2 kind=esp32 role=root company=0x1234 id=0 key=0 prov=1 fw=2.0.0 board=esp32 uid=b03fd3519ce0")))

# --- IDs already on the mesh (boards from before provisioning) aren't handed out again
st.taken = state.ids_in_use
for line in ("SN t=1.0 HELLO mac=7c:87:ce:4c:8f:d8 a=1 layer=2 rssi=-50 q=0 up=1 uok=1 ubad=0",
             "SN t=1.0 HELLO mac=7c:87:ce:4c:9a:d4 a=3 layer=2 rssi=-50 q=0 up=1 uok=1 ubad=0",
             "SN t=1.0 HELLO mac=7c:87:ce:4c:97:99 a=255 layer=2 rssi=-50 q=0 up=1 uok=1 ubad=0"):
    state.feed(line)
check("ids_in_use: heard anchors, not 255", {1, 3} <= state.ids_in_use("anchor")
      and 255 not in state.ids_in_use("anchor"))
fa = board("anchor", "fa", fake_id=1, fake_board="particle_argon", fake_uid="7171717171717171")
plugged_ports[fa] = "fa"
b = wait(fa, ("ready",))
free = min(i for i in range(1, 64) if i not in state.ids_in_use("anchor") | {5})
check(f"factory anchor built as 1, 1 on the mesh: offered {free}", b["new_id"] == free and free != 1)
check("start -> 204", post("/setup/start", {"port": fa})[0] == 204)
b = wait(fa, ("done", "failed"), 30)
check("factory anchor set up with the free ID", b["state"] == "done"
      and sp.query_port(fa, "nrf")["id"] == str(free))
pa = board("anchor", "pa", fake_uid="8181818181818181")
dev, _ = sp.open_any(pa, "nrf")
dev.command("SN SET company=0xFFFE id=3")
dev.close()
time.sleep(0.5)
plugged_ports[pa] = "pa"
b = wait(pa, ("ready",))
check("anchor already given 3 here (it is the 3 heard): keeps 3", b["new_id"] == 3)
st.taken = lambda role: 1 / 0
del plugged_ports[pa]
st.scan()
plugged_ports[pa] = "pa"
check("a failing taken() doesn't stop setup", wait(pa, ("ready",))["state"] == "ready")

# --- input checks
check("unknown setup path -> 404", post("/setup/nope", {})[0] == 404)
check("start without a port -> 400", post("/setup/start", {})[0] == 400)
check("unknown port -> 409", post("/setup/start", {"port": "/dev/nope"})[0] == 409)
state.set_wearer(91, "Grandma")
check("set_wearer saves the name", json.loads((T / "names.json").read_text())["wearables"] == {"91": "Grandma"})

# --- the user picks the number (2026-12-09)
st.taken = state.ids_in_use
wc = board("wearable", "wc", fake_board="safenet_wearable", fake_uid="c1c1c1c1c1c1c1c1")
plugged_ports[wc] = "wc"
b = wait(wc, ("ready",))
check("wearable ID out of range -> 409", post("/setup/start", {"port": wc, "id": 5})[0] == 409)
check("chosen free ID 97 -> 204", post("/setup/start", {"port": wc, "id": 97})[0] == 204)
b = wait(wc, ("done", "failed"), 30)
check(f"set up as the chosen 97 ({b['state']}: {b['msg']})", b["state"] == "done" and b["new_id"] == 97
      and sp.query_port(wc, "nrf")["id"] == "97")
wd = board("wearable", "wd", fake_board="safenet_wearable", fake_uid="d1d1d1d1d1d1d1d1")
plugged_ports[wd] = "wd"
b = wait(wd, ("ready",))
k91 = json.loads(keys_path.read_text())["91"]
check("the card lists the numbers it can't have", 91 in b.get("taken", []) and 97 in b["taken"])
code, why = post("/setup/start", {"port": wd, "id": 91})
check("ID held by another registered board -> 409, refused", code == 409 and "already another wearable" in why)
code, why = post("/setup/start", {"port": wd, "id": 91, "force": True})
check("force doesn't override it any more", code == 409)
check("nothing started", wait(wd, ("ready",), 1)["state"] == "ready")
reg = sp.Registry.load(reg_path)
holders = [x["uid"] for x in reg.devices if x["kind"] == "nrf" and x["role"] == "wearable" and x["id"] == 91]
check("91 still held by its board, same key", holders != ["d1d1d1d1d1d1d1d1"] and len(holders) == 1
      and json.loads(keys_path.read_text())["91"] == k91)
code, why = post("/setup/start", {"port": wd, "id": 98, "name": "  grandma "})
check("a wearer name another wearable has -> 409", code == 409 and "Grandma" in why and "91" in why)
check("still nothing started", wait(wd, ("ready",), 1)["state"] == "ready")
state.wearables["120"] = {"moves": 0}  # heard, never set up here
we = board("wearable", "we", fake_board="safenet_wearable", fake_uid="e1e1e1e1e1e1e1e1")
plugged_ports[we] = "we"
b = wait(we, ("ready",))
check("a heard number is listed as taken", 120 in b.get("taken", []))
code, why = post("/setup/start", {"port": we, "id": 120})
check("ID heard recently -> 409, refused", code == 409 and "already using number 120" in why)
check("wd set up as a free 99 instead -> 204", post("/setup/start", {"port": wd, "id": 99})[0] == 204)
check("wd is 99", wait(wd, ("done", "failed"), 30)["state"] == "done")

# --- factory reset from the page
check("reset -> 204", post("/setup/reset", {"port": wc})[0] == 204)
b = wait(wc, ("ready", "failed"), 30)
info = sp.query_port(wc, "nrf")
check(f"reset: back to factory, ready again ({b['state']}: {b['msg']})", b["state"] == "ready"
      and info["prov"] == "0" and not b.get("resetting"))
check("reset: the hub forgot it", not any(x["uid"] == "c1c1c1c1c1c1c1c1" for x in sp.Registry.load(reg_path).devices))
check("reset of an unknown port -> 409", post("/setup/reset", {"port": "/dev/nope"})[0] == 409)
check("reset of a silent board -> 409", post("/setup/reset", {"port": old})[0] == 409)

# --- rename the hub
check("rename -> 204", post("/setup/site", {"name": "Maple House", "rename": True})[0] == 204)
check("renamed, same company", snap()["site"]["name"] == "Maple House" and snap()["site"]["company"] == "0xFFFE")

# --- the relay app's wearer list
tok = "t" * 24
(T / "tok").write_text(tok)
d.PHONE_TOKEN_PATH = str(T / "tok")
state.registry_path = str(reg_path)
j = json.loads(urllib.request.urlopen(f"{base}/phone/{tok}/wearers", timeout=5).read())
ids = [x["id"] for x in j["wearers"]]
check("wearers: company, site", j["company"] == "FFFE" and j["site"] == "Maple House")
check("wearers: registered, named and heard, in order (97 was reset)", ids == sorted(ids) and {64, 91, 120} <= set(ids) and 97 not in ids
      and {"id": 91, "name": "Grandma"} in j["wearers"])
try:
    urllib.request.urlopen(f"{base}/phone/{'x' * 24}/wearers", timeout=5)
    check("wearers: wrong token -> 404", False)
except urllib.error.HTTPError as e:
    check("wearers: wrong token -> 404", e.code == 404)

# --- the hub forgets a wearable: factory reset, new number, Remove (2026-12-09)
import sn_contacts, sn_schedule  # noqa: E402
state.contacts, state.schedule = str(T / "contacts.json"), str(T / "sched.json")
sn_contacts.set_pin("1234", state.contacts)


def forgot(role, old, new):
    if role == "wearable":
        state.forget_wearable(old, f"set up again as {new}" if new else "factory reset", move_to=new)


st.on_forget = forgot
sn_contacts.set_wearable(99, ["+17345550101"], "if_empty", state.contacts)
sn_schedule.set_wearable(99, [{"at": "08:00", "id": 1}], state.schedule)
state.wearables["99"] = {"moves": 0}
state.set_wearer(99, "Bea")
check("reset of wearable 99 (wd) -> 204", post("/setup/reset", {"port": wd})[0] == 204)
b = wait(wd, ("ready", "failed"), 30)
check(f"reset: says the hub forgot 99 ({b['steps'][-1]})", "forgot wearable 99" in b["steps"][-1])
check("reset: name, numbers, reminders, key and live entry gone",
      "99" not in state.names["wearables"] and "99" not in sn_contacts.load(state.contacts)["wearables"]
      and "99" not in sn_schedule.load(state.schedule) and "99" not in json.loads(keys_path.read_text())
      and "99" not in state.wearables)
j = json.loads(urllib.request.urlopen(f"{base}/phone/{tok}/wearers", timeout=5).read())
check("reset: the phone's list drops 99", 99 not in [x["id"] for x in j["wearers"]])
check("reset: /state lists 99 as removed", "99" in json.loads(urllib.request.urlopen(base + "/state").read())["removed"])

check("wd set up as 100 -> 204", post("/setup/start", {"port": wd, "id": 100})[0] == 204)
check("wd is 100", wait(wd, ("done", "failed"), 30)["state"] == "done")
state.set_wearer(100, "Ann")
sn_contacts.set_wearable(100, ["+17345550111"], "also", state.contacts)
dev, _ = sp.open_any(wd, "nrf")
dev.command("SN ERASE")  # erased somewhere else (a laptop), plugged in again
dev.close()
time.sleep(0.5)
os.utime(wd)
b = wait(wd, ("ready",))
check("erased elsewhere: offered its old 100", b["new_id"] == 100)
check("set up as 101 instead -> 204", post("/setup/start", {"port": wd, "id": 101})[0] == 204)
b = wait(wd, ("done", "failed"), 30)
c = sn_contacts.load(state.contacts)["wearables"]
check("new number: name and numbers moved 100 -> 101", b["state"] == "done"
      and state.names["wearables"].get("101") == "Ann" and "100" not in state.names["wearables"]
      and c.get("101", {}).get("site_list") == "also" and "100" not in c)
check("new number: 100's key gone, 101 has one", "100" not in json.loads(keys_path.read_text())
      and len(json.loads(keys_path.read_text()).get("101", "")) == 32)

# --- a bench build keeps its built-in company and number after SN ERASE, so the
# hub hears it as that number until it is set up (wearable 94, 2026-12-10)
we = board("wearable", "we", fake_board="safenet_wearable", fake_uid="e1e1e1e1e1e1e1e1",
           fake_company="0xfffe", fake_id=110)
plugged_ports[we] = we
state.feed("SN t=30.0 SIGHT w=110 a=3 avg=-50 max=-48 n=2 seq=1 worn=0 batt=99 vbat=4200 chg=charging")
with state.lock:
    state.remember_seen(time.time())
check("bench board beaconing 110 is listed", "110" in state.wearables and "110" in state.names["seen"])
b = wait(we, ("ready",))
check("set up as 111 -> 204", post("/setup/start", {"port": we, "id": 111})[0] == 204)
check("we is 111", wait(we, ("done", "failed"), 30)["state"] == "done")
check("its old beacon number 110 is forgotten", "110" not in state.wearables
      and "110" not in state.names["seen"])
reg = sp.Registry.load(reg_path)
held = next(x["id"] for x in reg.devices if x["kind"] == "nrf" and x["role"] == "wearable"
            and x["uid"] != "e1e1e1e1e1e1e1e1")
wf = board("wearable", "wf", fake_board="safenet_wearable", fake_uid="f1f1f1f1f1f1f1f1",
           fake_company="0xfffe", fake_id=held)
plugged_ports[wf] = wf
state.feed(f"SN t=31.0 SIGHT w={held} a=3 avg=-50 max=-48 n=2 seq=1 worn=0 batt=99 vbat=4200 chg=charging")
wait(wf, ("ready",))
check("set up as 112 -> 204", post("/setup/start", {"port": wf, "id": 112})[0] == 204)
check("wf is 112", wait(wf, ("done", "failed"), 30)["state"] == "done")
check(f"a number another board holds ({held}) is not forgotten", str(held) in state.wearables)

code, why = post("/wearer/remove", {"id": 101, "pin": "0000"})
check("remove with a wrong PIN -> 403", code == 403)
state.alerts.append({"n": 99, "w": "101", "seq": 1, "kind": "FALL", "acked": None, "anchor": None,
                     "sources": ["phone"], "wall": time.time()})
check("remove with an open alert -> 409", post("/wearer/remove", {"id": 101, "pin": "1234"})[0] == 409)
state.alerts[-1]["acked"] = time.time()
check("remove -> 204", post("/wearer/remove", {"id": 101, "pin": "1234"})[0] == 204)
reg = sp.Registry.load(reg_path)
check("removed: gone from names, numbers, registry and keys", "101" not in state.names["wearables"]
      and "101" not in sn_contacts.load(state.contacts)["wearables"]
      and not any(x["id"] == 101 and x["role"] == "wearable" for x in reg.devices)
      and "101" not in json.loads(keys_path.read_text()))
check("removed: past alert kept", any(x["n"] == 99 for x in state.alerts))

check("hub name can be cleared", post("/setup/site", {"name": "", "rename": True})[0] == 204
      and snap()["site"]["name"] == "")
check("creating a site still needs a name", post("/setup/site", {"name": ""})[0] == 400)

for p in procs:
    p.kill()
srv.shutdown()
print("all passed" if ok else "FAILED")
sys.exit(0 if ok else 1)
