# Wearable voice calls to a phone (Pi)

A fall or SOS call from a wearable goes to a phone:

    wearable -> anchor -> mesh -> root USB (921600) -> safenet-mux -> tools/sn_pc_call.py --sip
      -> ALSA loopback (8 kHz) -> baresip (registered with Twilio) -> Twilio -> phone

When the root reports the call LIVE, the bridge asks Twilio (REST) to call the
wearer's family, in order (set on the dashboard; tools/sn_contacts.py), then
the site list as that wearer's setting says: TWILIO_TO, or the part of it
~/safenet/voice_numbers.txt picks by last digits. The greeting says the
wearer's name from the dashboard. The phone hears "This is SafeNet. <name> may
have fallen near <room>. Connecting you now so you can talk to them." (SOS:
"<name> pressed their help button."), then Twilio dials
sip:totem-001@safenet-umich.sip.twilio.com and baresip answers. Either side
hanging up ends both. The room is the call's anchor in safenet_names.json
"anchor_rooms" ({"2": "kitchen"}); without it the line just says "may have fallen".

The call goes LIVE when the cancel window ends: 20 s after a fall, 5 s after
red. If the root finds no link good enough for voice by then, it reports
NO_VOICE instead: the bridge dials nobody and writes "no_voice" to its state
file, and the alerter's announcement calls say "SafeNet could not open a voice
line to <name>. Please check on them in person."

One call per fall: with SN_VOICE_WAIT_S=40 in /etc/safenet/safenet.env, the
dashboard's alerter (tools/sn_alert.py) still pushes, then waits for the
bridge's logs/voice_state.json. Answered or cancelled: no announcement calls.
Failed, no voice line (NO_VOICE), or no voice call in time: the announcement
calls go out as before. SN_VOICE_WAIT_S must stay above the 20 s fall window.

Voice keys: a wearable set up by the totem (tools/provision) has its own key,
which the bridge reads from ~/.safenet/voice_keys.json at every call (--keys).
Wearables not set up use the public development key (--key).

## Setup

1. `sudo apt install baresip`, and the loopback card:
   `sudo modprobe snd-aloop; echo snd-aloop | sudo tee /etc/modules-load.d/snd-aloop.conf`
2. Twilio console, Voice -> SIP Domains: the domain with SIP Registration on and
   the credential list selected there.
3. `~/.baresip/config` from baresip/config, `~/.baresip/accounts` from
   baresip/accounts.example with the password (chmod 600).
4. liblc3 for the bridge: copy ncs/v3.4.1/modules/lib/liblc3/{include,src} to
   ~/safenet/liblc3 and `gcc -O2 -fPIC -shared -Iinclude src/*.c -lm -o liblc3.so`.
5. Nothing to wire: calls share the root's USB with the dashboard through
   safenet-mux (README 1.6). Old root firmware without CONFIG_SN_PI_LINK_CONSOLE
   needs an FTDI on its UART1 (GPIO25 TX, GPIO26 RX, GND) and
   `--port /dev/serial/by-id/usb-FTDI_...` in safenet-voice.service.
6. `sudo cp safenet-sip.service safenet-voice.service /etc/systemd/system/`,
   `sudo systemctl daemon-reload`, `sudo systemctl enable --now safenet-sip safenet-voice`,
   add `SN_VOICE_WAIT_S=40` to /etc/safenet/safenet.env, restart safenet-dash.

Checks: `journalctl -u safenet-sip` shows `200 OK (Twilio)`; `journalctl -u
safenet-voice` shows `phone: Twilio calls ...` and `waiting for a call`.
