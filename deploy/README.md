# SafeNet on the Raspberry Pi 5: setup and test

The Pi is the home base. The root ESP plugs into it over USB, and
`tools/safenet_dash.py` runs as a service that:

- serves the dashboard (`http://<pi-ip>:8080/`) to any phone or laptop on the same network;
- on every new fall or SOS, sends an ntfy push and phones the Twilio numbers,
  again every 2 min, until someone presses **Acknowledge** on the dashboard;
- pushes a warning if the root goes silent (then falls can't be reported).

Everything is Python standard library: no `pip install`, no virtual environment.

| File | What it is |
|---|---|
| `tools/safenet_dash.py` | Dashboard: reads the root's console, serves the page, starts alerts |
| `tools/sn_alert.py` | Push + Twilio calls; `--test` sends a test alert |
| `tools/sn_fake_root.py` | Fake root console, to test without the mesh |
| `deploy/safenet-dash.service` | systemd service (starts at boot, restarts on a crash) |
| `deploy/safenet.env.example` | Settings template: serial port, Twilio, ntfy |
| `/etc/safenet/safenet.env` | Your real settings on the Pi. Never commit it. |
| `safenet_names.json` | Room and wearable names, made by the dashboard. Not committed. |

This replaces the old `fall_listener.py`, `call_me.py` and `notify.py`, which
read `FALL_DETECTED` from a wearable plugged straight into the Pi.

---

## Part 1: Set up the Pi (once)

### 1.1 Connect to the Pi

Laptop and Pi on the same network (e.g. the phone hotspot).

```powershell
ssh venkiyer@raspberrypi.local
```

If the name doesn't resolve (common on a hotspot), find the IP. In PowerShell:

```powershell
ipconfig                         # Wi-Fi IPv4, e.g. 172.20.10.2
3..14 | ForEach-Object { ping -n 1 -w 300 "172.20.10.$_" | Out-Null }
arp -a -N 172.20.10.2            # the address that isn't .1 (phone) or .15 is the Pi
ssh venkiyer@172.20.10.5
```

On an iPhone hotspot, turn on **Maximize Compatibility** so the Pi can join.

### 1.2 Get the repo onto the Pi

Either clone it on the Pi:

```bash
git clone --recurse-submodules git@github.com:SafeNet473/safenet-rpi.git ~/safenet
```

or copy just these files from the laptop (PowerShell, in the repo folder):

```powershell
scp -r tools deploy venkiyer@172.20.10.5:~/safenet/
```

`scp` runs on the **laptop**, not in the ssh session. Check on the Pi:
`ls ~/safenet/tools ~/safenet/deploy`.

### 1.3 Serial port access

```bash
sudo usermod -aG dialout $USER
exit                              # log out and ssh back in for it to apply
```

### 1.4 Find the root ESP's port

Plug the root ESP into the Pi (a data cable, not charge-only):

```bash
ls /dev/serial/by-id/
```

Note the one long name, e.g. `usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0`.
Nothing there: try another cable, and look at `dmesg | tail -20` right after plugging in.

### 1.5 Settings

```bash
sudo mkdir -p /etc/safenet
sudo cp ~/safenet/deploy/safenet.env.example /etc/safenet/safenet.env
sudo chmod 600 /etc/safenet/safenet.env
sudo nano /etc/safenet/safenet.env      # Ctrl-O Enter saves, Ctrl-X exits
```

Fill in:

| Setting | Value |
|---|---|
| `SN_PORT` | `/dev/serial/by-id/<the name from 1.4>` |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | console.twilio.com, main page |
| `TWILIO_FROM` | your Twilio number, `+1` and 10 digits |
| `TWILIO_TO` | the site's number(s), comma-separated: called for a wearer with no family numbers of their own (or always, per wearer). Each wearer's family numbers are set on the dashboard with the setup PIN (`python3 tools/sn_contacts.py pin`), kept in `~/.safenet/contacts.json`. Trial account: verify every number first (Phone Numbers → Verified Caller IDs) |
| `NTFY_TOPIC` | the ntfy topic subscribed to in the ntfy app |
| `SN_DASH_URL` | `http://<pi-ip>:8080/`, opened when the push is tapped |
| `SN_PUBLIC_URL` | the tunnel's `https://safenet.<domain>` (Part 4): the webhook base in the dashboard's Phone app QR code (Setup tab). Empty = `http://<pi-ip>:8080`, same Wi-Fi only |

Type the token straight into this file. Don't paste it into chats or commits;
if it ever leaks, rotate it in the Twilio console (Account → API keys & tokens).

### 1.6 Install the service

```bash
cd ~/safenet
for u in safenet-mux safenet-dash; do
  sed "s/USER/$USER/g" deploy/$u.service | sudo tee /etc/systemd/system/$u.service
done
sudo systemctl daemon-reload
sudo systemctl enable --now safenet-mux safenet-dash
```

`safenet-mux` owns the root's USB (`SN_PORT`, 921600) and splits it into
`/run/safenet/root-text` (the dashboard) and `/run/safenet/root-voice` (voice
calls, VOICE.md). The root firmware must be built with
`CONFIG_SN_PI_LINK_CONSOLE=y` (the default). `journalctl -u safenet-mux` prints
frame and drop counts every 30 s.

Do Test 1 first if you don't want a half-configured service making calls.

### 1.7 Retire the old scripts

Once Test 4 has worked, move the old alert scripts aside (nothing starts them
at boot, so there is nothing to disable):

```bash
mkdir ~/old_alerts
mv ~/call_me.py ~/fall_listener.py ~/notify.py ~/__pycache__ ~/env ~/pi-alerts ~/old_alerts/
```

---

## Part 2: Test (in this order)

Each test says what you should see. Stop at the first one that fails;
"If it fails" lists the usual causes.

### Test 1: Push and call, no hardware

```bash
cd ~/safenet
sudo bash -c 'set -a; . /etc/safenet/safenet.env; exec python3 tools/sn_alert.py --test'
```

**Expect:** first line `calls 1 number (…6444) · push to ntfy/<topic>`, an ntfy push,
then a call saying "This is a test alert", and `call to …6444 completed` once
you pick up.

**If it fails:**
- `calls OFF (dry run)`: a `TWILIO_` line is empty or still the placeholder.
- `Twilio HTTP 401`: SID or token typo, or a space at the end of the line.
- `is unverified`: trial account, verify the number in the Twilio console.
- `push failed`: no internet on the Pi (`ping -c1 ntfy.sh`).

### Test 2: Dashboard and alerts with a fake root

Stop the service if it's running, so it doesn't own port 8080:
`sudo systemctl stop safenet-dash`.

Terminal A (ssh):

```bash
cd ~/safenet && python3 tools/sn_fake_root.py
```

It prints `fake root on /dev/pts/N`. Terminal B (a second ssh session):

```bash
cd ~/safenet
set -a; . <(sudo cat /etc/safenet/safenet.env); set +a   # settings into this shell
python3 tools/safenet_dash.py -p /dev/pts/N
```

Open `http://<pi-ip>:8080/` on your phone.

| Step | Expect |
|---|---|
| Wait 5 s | Banner green "Mesh healthy · 1 anchor reporting", Anchor 1 card |
| Type `kitchen` under Anchor 1, tap elsewhere | Name stays after a page reload, and on a second phone |
| Type `f` + Enter in terminal A | Red "FALL DETECTED" screen on the page; within ~5 s a push, then a call: "…near Anchor 1 (kitchen)…" |
| Don't acknowledge | Another call 2 min later starting "Reminder, nobody has acknowledged yet" |
| Press **Acknowledge** | Red screen closes; log says "calls stopped"; no more calls |
| Type `s` + Enter | Same, as "SOS BUTTON PRESSED" |
| Type `w` + Enter, wait 30 s | "Not worn · 30 s" flag under Wearable 64 (no push, no call); log line "not worn for 30 s" |
| Type `w` + Enter again | Flag gone within ~3 s; log line "worn again" |

Without calls (bench work): add `--no-alerts` to the dashboard command.
Ctrl-C both terminals when done, then `sudo systemctl start safenet-dash`.

### Test 3: Root ESP into the service

```bash
sudo systemctl restart safenet-dash
journalctl -u safenet-dash -f            # Ctrl-C to stop watching
```

**Expect:** `Root console: /dev/serial/by-id/…`, `Alerts: calls 1 number …`,
and the page's top line says `connected` with "last line" a few seconds ago.
With anchors powered: one card per anchor, green.

**If it fails:**
- Banner "Root silent": wrong `SN_PORT`, or the root isn't flashed as ROOT.
- `Permission denied` on the port: step 1.3 (log out and back in), and the
  service file has `SupplementaryGroups=dialout`.
- Page not reachable from the phone: same network? `curl localhost:8080` on the Pi works?

### Test 4: The real chain (wearable → anchor → root → Pi → phone)

Power a wearable near an anchor. **Expect:** its card shows "Anchor N", "Heard by" lists the anchors.

- **SOS:** nRF5340 DK wearable: press Button 1. **Expect:** red screen, push, call naming the anchor.
- **Fall:** drop onto a mattress, then lie still for 2 s (stillness check). **Expect:** the same, as FALL.
  A fall rejected by the wearable's checks (moving afterwards, arm hanging, no
  height drop) never reaches the Pi: the wearable's console says why
  (`fall check: … -> rejected`).
- Press **Acknowledge** each time, or the calls continue.

### Test 5: Failure handling

| Do | Expect |
|---|---|
| Unplug the root ESP for 2+ min | Banner "Root silent", then a push "SafeNet: root silent". Plug back in: "root back" push, data resumes |
| `sudo reboot` the Pi | After ~1 min the dashboard is back without logging in (`systemctl status safenet-dash` says `active (running)`) |
| Turn an anchor off | Its card turns yellow ("late") then red ("LOST") within 10 s |

---

## Part 3: Day to day

| Task | Command |
|---|---|
| Watch the live log | `journalctl -u safenet-dash -f` |
| Restart after changing settings | `sudo systemctl restart safenet-dash` |
| Update the code | `cd ~/safenet && git pull && sudo systemctl restart safenet-dash` |
| Stop alerts for bench work | `sudo systemctl stop safenet-dash` (start again after) |
| Raw logs for the write-up | `~/safenet/logs/raw/walk_<date>.log` |
| Name a wearable | add `"wearables": {"64": "Grandma"}` to `~/safenet/safenet_names.json`, restart |

Settings you may want to change in `/etc/safenet/safenet.env`:
`SN_CALL_REPEAT_S` (default 120 s between call rounds), `SN_CALL_MAX` (3 rounds),
`SN_SILENT_PUSH_S` (120 s before the root-silent push, 0 = off),
`SN_NOT_WORN_S` (30 s off the skin before the "Not worn" flag).

## Part 4: Relay phone over the internet

The Android relay app (SafeNet473/android-app) hears the wearable when the
wearer is away from the anchors, and POSTs its alerts to the dashboard from
anywhere (mobile data too) through a Cloudflare tunnel:

    phone --https--> Cloudflare --tunnel--> cloudflared on the Pi --http--> 127.0.0.1:8080/phone/<token>

The Pi only dials out, so the campus network and its changing IP don't matter.

1. **Tunnel** (Cloudflare dashboard, Zero Trust → Networks → Tunnels): one
   cloudflared tunnel, installed on the Pi with `sudo cloudflared service install <token>`.
   Its single public route is the hostname (e.g. `safenet.<domain>`) with
   **path `^/phone/`** and **service `http://127.0.0.1:8080`**.
   - `http`, not `https`: the dashboard speaks plain HTTP. Cloudflare does the HTTPS.
   - `127.0.0.1`, not `localhost`: `localhost` resolves to `::1`, and the dashboard
     listens on IPv4 only. Either mistake gives a 502.
   - The path rule keeps the rest of the page (`/`, `/state`, `/ack`, `/call`)
     off the internet: it has no login.
2. **Token** (on the Pi, in your own terminal):
   `mkdir -p ~/.config/safenet && (umask 077; openssl rand -hex 24 > ~/.config/safenet/phone-token)`.
   The dashboard reads it on every request; no file = the path is off.
   The dashboard's Phone app QR code (Setup tab, setup PIN) creates this file the
   same way if it is missing.
3. **App:** webhook `https://safenet.<domain>/phone/<token>`, company ID `FFFE` for
   bench builds. Or scan the QR code on the dashboard's Setup tab
   (Phone app card): it fills in the webhook, company, site and wearers. **Test alert** should log "Phone test received from the relay app (Wearable N)" in the dashboard's System tab.
4. **Check:** `curl -X POST https://safenet.<domain>/phone/wrong` gets the
   dashboard's 404 page, and `https://safenet.<domain>/state` gets Cloudflare's 404.

What the dashboard does with phone reports: see "Relay phone" and "Cancel" at
the top of `tools/safenet_dash.py`. Tests: `python3 tools/test_dash_phone.py`.

### TODO (found in the walk test, 2026-12-01)

- [ ] **The phone sends no location.** No report carried lat/lon.
  `AlertSender.lastLocation()` uses `getLastKnownLocation`, which returns nothing
  to a background app unless location is set to "Allow all the time" (Android 12+).
  Fix in the app: ask for background location, or get a fresh position when
  sending (`getCurrentLocation`, ~10 s timeout) and POST it as a follow-up.
- [ ] **Acknowledge doesn't stop the root's voice call.** Acknowledging during the
  root's 13 s cancel window still lets the call go live (alert #3: acknowledged
  13:19:42, live 13:19:49). Decide whether it should; if so, the dashboard
  sends `end <id>` on acknowledge, as it now does for late anchor reports.
- [ ] **Firmware: the root can't tell a late event from a new one.** When an
  anchor first hears a wearable's new event_seq long after it happened (the
  wearer walked back into range), the root starts a call. The dashboard now ends
  it if the alert was already handled, but the root/anchor could carry the
  event's age (or the anchor's last-heard gap) instead.
- [x] ~~A green press appeared as a second "FALL DETECTED" alert~~ (fixed in 6a0488e).
- [x] ~~A late anchor report of a handled alert started a voice call~~ (fixed in a4c1f3f).

## Limits

- Open alerts are kept in memory: a restart in the middle of the call rounds
  stops them (the alert is still in `logs/raw/`).
- A call can't be acknowledged with a key press (Twilio would need to reach the
  Pi from the internet); the dashboard button is the acknowledgement.
- The page has no login: anyone who can open it can acknowledge. Keep it on
  the local network; don't port-forward it. Only `/phone/<token>` goes public
  (Part 4).
- Twilio trial accounts only call verified numbers and play a trial notice first.
