# Setting up boards on the totem: one firmware, IDs set at setup

Every board of a type now runs the **same firmware**. Its identity is written into
its flash over USB by `safenet_provision.py` on the Raspberry Pi. It survives
reflashing (UF2 drag-and-drop, esptool, `JLinkExe loadfile`), so a board keeps its
ID through firmware updates.

| Board | What gets stored | How it gets there |
|---|---|---|
| Anchor nRF (Pro Micro, nice!nano, Argon) | company ID, anchor ID 1–63 | its USB console |
| Anchor ESP32 (Argon or DevKit) | company ID, role `anchor` | **from its own nRF**, automatically. No USB needed. |
| Wearable (PCB or Pro Micro) | company ID, wearable ID 64–254, voice key | its USB console |
| Root ESP32 (the DevKit on the Pi) | company ID, role `root` | its USB console |

**Company ID** (0x0001–0xFFFD, one per customer) is `SN_COMPANY_ID` at run time.
It's the manufacturer ID in the wearable's advert and the value anchors filter on,
exactly what `CONFIG_SN_COMPANY_ID=0xFFFE` does for the bench today. The ESP32s
also build their mesh ID from it. One customer's boards never hear or join another's,
and the advert stays 8 bytes.

**Voice key:** each wearable gets its own random AES-128 key in place of the
public `CONFIG_CIS_DEV_KEY`. The Pi keeps a copy in `~/.safenet/voice_keys.json`
(mode 600), and `tools/sn_pc_call.py` re-reads that file at every call.

**Boards never set up** behave exactly as before: `CONFIG_SN_COMPANY_ID`,
`CONFIG_SN_ANCHOR_ID` / `CONFIG_SN_WEARABLE_ID`, `CONFIG_CIS_DEV_KEY`,
`CONFIG_SN_ROOT_MAC`, `CONFIG_SN_MESH_ID_LAST`. Bench builds and the dashboard need
no changes.

## Using it

On the Pi (`pip install pyserial esptool`; `JLinkExe` only to reflash PCBs):

```
python3 tools/provision/safenet_provision.py init --name "Maple House"   # once per customer
sudo systemctl stop safenet-dash safenet-voice safenet-mux                # frees the root's port
python3 tools/provision/safenet_provision.py run                         # plug boards in one at a time
python3 tools/provision/safenet_provision.py list
sudo systemctl start safenet-mux safenet-voice safenet-dash
```

For each board you plug in, `run`:
1. **Asks the board what it is** (`SN?`). It tries 115200 baud, then 921600, because
   the root moves its console to the Pi-link speed after boot.
2. **Flashes it if needed.** If the board doesn't answer, it flashes the standard
   image from `firmware/` (built from this commit, see below). With `--update` it
   also reflashes boards whose firmware is older:
   - Pro Micro / Argon: it sends `SN BOOT` (no double-tap needed) and copies the `.uf2`.
   - DevKit ESP32: esptool.
   - Wearable PCB: `JLinkExe loadfile` at 100 kHz, following `.claude/skills/flash-wearable-pcb`.
     It never erases the chip.
3. **Chooses the ID.**
   - A board seen before keeps its ID.
   - A new board keeps the ID it was built with if that's free, so PCBs 91–94 and
     Argon anchor 3 keep their labels.
   - Otherwise it gets the lowest free ID.
   - The first ESP32 is offered as the root.
4. **Writes the IDs and checks them.** For wearables it also writes a fresh voice key.
   Then it waits for the reboot, reads everything back, records the board, and prints
   a label, e.g. `WEARABLE 91  company 0x3A7C`.

An **anchor** only needs its nRF plugged in. Within about 5 s its ESP32 gets the
company ID from the nRF's status frame, saves it and restarts once. That's the only
way to reach an Argon's ESP32, which has no USB.

The registry is `~/.safenet/provisioning.json`. Back it up together with
`voice_keys.json`: a wearable whose key the Pi has lost can still raise alerts, but
its calls can't be decrypted until it is set up again.

## Serial commands (to do it by hand)

Any terminal on the board's console (the Pi's root console runs at 921600). The
line must start with a capital `S`, so typing it never triggers the single-key test
commands (`s`, `f`, `x`...). Press Enter at the end.

```
SN?                                    -> SN-PROV v=2 kind=nrf role=wearable company=0xffff id=91 key=0 prov=0 fw=2.0.0 board=safenet_wearable uid=...
SN SET company=0x3A7C id=91 key=<32 hex>   (wearable; anchors: no key)
SN SET company=0x3A7C role=root            (ESP32)
SN ERASE                               back to the build defaults
SN BOOT                                Pro Micro / Argon: reboot into the UF2 drive
```

## What changed in the firmware

- **`sn_prov/`**: the line protocol (`sn_prov_proto.h`) and its parser, plain C,
  shared by Zephyr, ESP-IDF and the host test.
- **`nrf_common/sn_prov.c`**: storage under `snprov/` in Zephyr settings, the
  console line handler, and getters.
  - `anchor_nrf/` and `wearable_voice/` feed their console keys through
    `sn_prov_console_char()`.
  - The scan filter, the link's `src_id`, the beacon's company and wearable ID, and
    the voice key now come from the getters.
- **`safenet_proto.h`**: `sn_nrf_status_t` gains `uint16_t company` (10 bytes).
  - The ESP32 accepts both sizes.
  - Older ESP32s ignore the longer frame, as they already ignore its contents.
- **`safenet_esp/main/sn_prov_esp.c`**:
  - stores the role and company ID in NVS,
  - decides root or anchor at boot,
  - sets the mesh ID (`5a fe 51 7e` + company ID),
  - handles `SN ...` lines on the root through the existing console line callback,
  - adopts the nRF's company ID on anchors.
- **`tools/sn_pc_call.py`**: `--keys`, one key per wearable.

## Tests

- **`sn_prov/test_sn_prov_parse.c`**: 39 checks on the parser
  (`cc -std=c11 -Wall -Wextra -o t sn_prov/test_sn_prov_parse.c sn_prov/sn_prov_parse.c && ./t`).
- **`tools/provision/test/test_provision.py`**: 27 checks. It runs the whole totem
  flow against fake boards on pseudo-terminals, which answer through the same C
  parser. It covers:
  - one root per company,
  - IDs kept or reassigned,
  - a different key per wearable, with the key file private,
  - keys kept when a board is set up again.
- **Existing team test:** `tools/test_sn_calls.c` still passes.
- **Builds:** `anchor_nrf` (Pro Micro, Argon), `wearable_voice` (PCB, Pro Micro) and
  `safenet_esp` (DevKit, Argon) all build. ESP-IDF 5.4 was used here; the team
  normally uses 6.x.
- **Not yet run on real boards.**

## Firmware folder

`firmware/` (not in git) holds the standard images and `manifest.json`:
`anchor_promicro.uf2`, `anchor_argon.uf2`, `wearable_promicro.uf2`,
`wearable_pcb.hex`, `esp32/` (DevKit) and `esp32_argon/` (Argon, flashed through
the nRF with LE_Audio's `samples/argon_esp_bridge`). They are built from this
commit with no `-D` IDs, so every board starts out as "not provisioned".

## Not covered

- **The company ID is not a registered Bluetooth company ID.** It separates
  customers, but a shipped product should get a SIG-assigned ID and move the
  customer value into the advert.
- **The voice key is stored unencrypted in the nRF52840's flash**, which anyone
  with SWD access can read. Turn on APPROTECT for production boards.
- **Argon ESP32 firmware updates still go through `argon_esp_bridge` by hand.**
  Its company ID needs no USB, though.
