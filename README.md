# safenet-rpi

Everything that runs on the SafeNet **Raspberry Pi** (the "totem") next to the
root ESP32:

| Path | What |
|---|---|
| `tools/sn_root_mux.py` | Owns the root's USB serial port and splits it: text lines for the dashboard, framed voice for the call bridge |
| `tools/safenet_dash.py` | Live dashboard: where each wearable is, anchor health, alerts, Call/End, the relay phone's webhook |
| `tools/sn_alert.py` | Push and phone alerts for falls and SOS |
| `tools/sn_pc_call.py` | Voice bridge: LC3 + AES-CCM from the root ↔ SIP (baresip/Twilio), one key per wearable |
| `tools/provision/` | Setup tool: gives every board its company ID, ID and voice key over USB |
| `tools/sn_fake_root.py` | A fake root console, to work on the dashboard without the mesh |
| `deploy/` | systemd units, baresip config, setup guides (`deploy/README.md`, including the relay phone's Cloudflare tunnel; `deploy/VOICE.md`) |
| `common/` | safenet-common (submodule): the protocol the root speaks, and the provisioning parser the setup tool's test uses |

## Install on the Pi

```sh
git clone --recurse-submodules git@github.com:SafeNet473/safenet-rpi.git ~/safenet
```

Cloned at `~/safenet`, the systemd units in `deploy/` work unchanged
(`WorkingDirectory=/home/<user>/safenet`, `tools/...`). Full setup:
`deploy/README.md`, voice calls: `deploy/VOICE.md`.

## Tests (no hardware)

```sh
python3 tools/test_dash_phone.py                  # dashboard + relay phone webhook
python3 tools/provision/test/test_provision.py    # setup tool against fake boards (needs pyserial, a C compiler)
```

## Related repos

safenet-root (the ESP32 this talks to), safenet-anchor, safenet-wearable,
safenet-common (at `common/`).
