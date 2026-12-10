#!/usr/bin/env python3
"""Stand-in for the Raspberry Pi end of a SafeNet voice call, on a PC.

Talks to the root ESP32's UART1 (GPIO25 TX / GPIO26 RX, 921600 baud, sn_link
framing) through a USB-serial adapter. When the root reports a call LIVE, it
plays the wearable's audio on this PC's speaker and sends this PC's mic back.

  wearable mic -> LC3 -> AES-CCM -> CIS -> anchor -> mesh -> root -> UART -> here
  here: decrypt -> LC3 decode (concealing lost frames) -> pacat (speaker)
  parec (mic) -> LC3 encode -> encrypt -> UART -> root -> mesh -> anchor -> wearable

Needs: Python 3, the `cryptography` package, PipeWire/PulseAudio's parec and
pacat, and liblc3 built as a shared library (--lc3), for example:
  gcc -O2 -fPIC -shared -I$LC3/include $LC3/src/*.c -lm -o liblc3.so
where LC3 is ncs/v3.4.1/modules/lib/liblc3.

Voice keys: each wearable the totem provisioned has its own key, which
tools/provision/safenet_provision.py stores in --keys (default
~/.safenet/voice_keys.json, {"<wearable id>": "<32 hex digits>"}). That file is
re-read at every new call. A wearable not in it uses --key, the development
placeholder (CONFIG_CIS_DEV_KEY): such calls are not private. No echo cancellation: use headphones or keep the PC's
speaker away from the wearable's mic.

  python3 tools/sn_pc_call.py --port /dev/ttyUSB2 --lc3 /path/to/liblc3.so

--sip (the Raspberry Pi): a phone takes the call instead of this PC's speaker
and mic. When the root reports a call LIVE, Twilio calls the wearer's family
(tools/sn_contacts.py; the site-wide TWILIO_TO as their setting says) in turn
(REST API: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM,
TWILIO_TO, as tools/sn_alert.py), says the alert, then dials --sip-uri: the
Pi's baresip, registered with Twilio, which answers at once. Audio between this
script and baresip goes through the ALSA loopback card (snd-aloop) at 8 kHz:

  wearable -> here -> hw:Loopback,0,0 -> (hw:Loopback,1,0) baresip -> phone
  phone -> baresip -> hw:Loopback,0,1 -> (hw:Loopback,1,1) here -> wearable

The phone hanging up ends the wearable's call (VOICE_CLOSE); the root ending
the call hangs up the phone. No answer, busy or failed: the next number, for
--rounds rounds. Without the TWILIO_* settings it only logs who it would call.

The callee first hears "This is SafeNet. <name> may have fallen near <room>."
(or "<name> pressed their help button."), then "Connecting you now so you can
talk to them." The room comes from --names: "anchor_rooms" {"<anchor id>":
"kitchen"}, the anchor carrying the call; without one the sentence ends after
"fallen". When the root reports NO_VOICE (no link good enough for voice at the
end of the grace), nobody is dialled: the state file says "no_voice" and
tools/sn_alert.py places its announcement calls instead.

  python3 tools/sn_pc_call.py --port /dev/ttyUSB0 --lc3 liblc3/liblc3.so \\
      --sip --sip-uri sip:totem-001@safenet-umich.sip.twilio.com
"""

import argparse
import base64
import ctypes
import json
import math
import os
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

import sn_contacts

from cryptography.hazmat.primitives.ciphers.aead import AESCCM

PROTO_VER = 1
ID_ROOT = 0
T_VOICE_DATA, T_VOICE_CLOSE, T_VOICE_UP, T_CALL_EVENT = 9, 10, 12, 13
R_ROOT_CLOSED = 1                    # enum sn_voice_reason
PH_NAMES = {1: "GRACE", 2: "LIVE", 3: "REPAIRING", 4: "ENDED", 5: "CANCELLED", 6: "NO_CALL",
            7: "NO_VOICE"}                # enum sn_call_phase
PH_LIVE, PH_CANCELLED, PH_NO_VOICE = 2, 5, 7
HDR = struct.Struct("<BBBBHB")       # ver src dest type seq len
VDATA = struct.Struct("<BBBH")       # stream_id n_frames frame_len first_frame
EVENT = struct.Struct("<BBBBBB")     # stream wearable anchor kind phase reason
CLOSE = struct.Struct("<BB")         # stream_id reason (sn_voice_close_t)

FRAME_US, RATE, PCM_N = 10000, 16000, 160
LC3_BYTES, FRAME_BYTES = 40, 50      # LC3 + session 4, counter 2, tag 4
ROLE_CENTRAL, ROLE_PERIPHERAL = 0x01, 0x02
DEV_KEY = "000102030405060708090a0b0c0d0e0f"
DOWN_BATCH = 2
KIND_NAMES = {1: "FALL", 2: "SOS"}   # enum sn_event_kind
TWILIO_FINAL = {"completed", "busy", "no-answer", "failed", "canceled"}


# ---- sn_link framing (sn_link.h) -------------------------------------------

def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def cobs_encode(data):
    out, code_i, code = bytearray([0]), 0, 1
    for b in data:
        if b == 0:
            out[code_i] = code
            code_i, code = len(out), 1
            out.append(0)
        else:
            out.append(b)
            code += 1
            if code == 0xFF:
                out[code_i] = code
                code_i, code = len(out), 1
                out.append(0)
    out[code_i] = code
    return bytes(out)


def cobs_decode(data):
    out, i = bytearray(), 0
    while i < len(data):
        code = data[i]
        i += 1
        if code == 0 or i + code - 1 > len(data):
            return None
        out += data[i:i + code - 1]
        i += code - 1
        if code != 0xFF and i < len(data):
            out.append(0)
    return bytes(out)


def pack(body):
    return cobs_encode(body + struct.pack("<H", crc16(body))) + b"\x00"


def unpack(frame):
    raw = cobs_decode(frame)
    if raw is None or len(raw) < 3:
        return None
    body, crc = raw[:-2], struct.unpack("<H", raw[-2:])[0]
    return body if crc16(body) == crc else None


# ---- LC3 through ctypes (PLC needs a NULL frame, which lc3.py can't pass) ---

class Lc3:
    def __init__(self, path):
        lib = ctypes.CDLL(path)
        lib.lc3_encoder_size.restype = ctypes.c_uint
        lib.lc3_decoder_size.restype = ctypes.c_uint
        lib.lc3_setup_encoder.restype = ctypes.c_void_p
        lib.lc3_setup_decoder.restype = ctypes.c_void_p
        lib.lc3_setup_encoder.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.lc3_setup_decoder.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.lc3_encode.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_void_p]
        lib.lc3_decode.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_void_p, ctypes.c_int]
        self.lib = lib
        self._emem = ctypes.create_string_buffer(lib.lc3_encoder_size(FRAME_US, RATE))
        self._dmem = ctypes.create_string_buffer(lib.lc3_decoder_size(FRAME_US, RATE))
        self.enc = lib.lc3_setup_encoder(FRAME_US, RATE, 0, self._emem)
        self.dec = lib.lc3_setup_decoder(FRAME_US, RATE, 0, self._dmem)

    def encode(self, pcm_bytes):
        out = ctypes.create_string_buffer(LC3_BYTES)
        self.lib.lc3_encode(self.enc, 0, pcm_bytes, 1, LC3_BYTES, out)
        return out.raw

    def decode(self, frame):
        """frame=None conceals a lost frame."""
        pcm = ctypes.create_string_buffer(PCM_N * 2)
        self.lib.lc3_decode(self.dec, frame, LC3_BYTES, 0, pcm, 1)
        return pcm.raw


# ---- AES-128-CCM, as voice_crypto.c ----------------------------------------

class Crypto:
    def __init__(self, key_hex):
        self.aes = AESCCM(bytes.fromhex(key_hex), tag_length=4)
        self.new_session()
        self.rx_session, self.rx_counter = None, -1

    def new_session(self):
        while True:
            self.tx_session = struct.unpack("<I", os.urandom(4))[0]
            if self.tx_session:  # session 0 marks a probe frame
                break
        self.tx_counter = 0

    @staticmethod
    def nonce(role, header):
        return bytes([role]) + header + bytes(6)

    def seal(self, lc3):
        if self.tx_counter > 0xFFFF:
            self.new_session()
        header = struct.pack("<IH", self.tx_session, self.tx_counter)
        self.tx_counter += 1
        return header + self.aes.encrypt(self.nonce(ROLE_CENTRAL, header), lc3, header)

    def open(self, frame):
        header = frame[:6]
        session, counter = struct.unpack("<IH", header)
        if session == 0:
            return None  # probe
        if session == self.rx_session and counter <= self.rx_counter:
            return None  # replayed or repeated
        try:
            lc3 = self.aes.decrypt(self.nonce(ROLE_PERIPHERAL, header), frame[6:], header)
        except Exception:
            return None
        self.rx_session, self.rx_counter = session, counter
        return lc3


# ---- Serial ------------------------------------------------------------------

# ---- 16 kHz <-> 8 kHz for the phone leg (--sip) -----------------------------

def _halfband(taps=31):
    """Low-pass at 4 kHz for 16 kHz audio: windowed sinc, Hamming."""
    m = (taps - 1) / 2
    h = []
    for k in range(taps):
        t = k - m
        sinc = 0.5 if t == 0 else math.sin(math.pi * 0.5 * t) / (math.pi * t)
        h.append(sinc * (0.54 - 0.46 * math.cos(2 * math.pi * k / (taps - 1))))
    g = sum(h)
    return [c / g for c in h]


class Resample2:
    """Halves (down) or doubles (up) the rate through the same low-pass, keeping
    state across calls so 10 ms blocks join without clicks."""

    def __init__(self, up):
        self.h, self.up = _halfband(), up
        self.hist = [0.0] * (len(self.h) - 1)

    def __call__(self, x):
        if self.up:
            x = [v for s in x for v in (2.0 * s, 0.0)]
        buf, h, n = self.hist + list(x), self.h, len(self.h)
        y = [sum(h[k] * buf[i + n - 1 - k] for k in range(n)) for i in range(len(x))]
        self.hist = buf[len(buf) - (n - 1):]
        if not self.up:
            y = y[::2]
        return [max(-32768, min(32767, int(round(v)))) for v in y]


# ---- Twilio (--sip): REST over urllib, as tools/sn_alert.py ------------------

class Twilio:
    def __init__(self, sip_uri, voice, env=os.environ):
        self.sid = env.get("TWILIO_ACCOUNT_SID", "").strip()
        self.token = env.get("TWILIO_AUTH_TOKEN", "").strip()
        self.from_ = env.get("TWILIO_FROM", "").strip()
        self.to = [n.strip() for n in env.get("TWILIO_TO", "").split(",") if n.strip()]
        self.sip_uri, self.voice = sip_uri, voice
        self.api = env.get("SN_TWILIO_API", "https://api.twilio.com").rstrip("/")  # tests only

    @property
    def ok(self):
        """Twilio can place calls. Who is called depends on the wearer (sn_contacts)."""
        return bool(self.sid and self.token and self.from_)

    def _req(self, path, form=None):
        url = f"{self.api}/2010-04-01/Accounts/{self.sid}/{path}"
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(url, data=data)
        auth = base64.b64encode(f"{self.sid}:{self.token}".encode()).decode()
        req.add_header("Authorization", "Basic " + auth)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Twilio HTTP {e.code}: {e.read()[:200]!r}") from None

    def call(self, to, text):
        say = f'<Say voice="{escape(self.voice)}">{escape(text)}</Say>'
        twiml = (f'<Response>{say}<Dial timeout="20"><Sip>{escape(self.sip_uri)}</Sip></Dial>'
                 f'<Say voice="{escape(self.voice)}">The SafeNet call has ended.</Say></Response>')
        return self._req("Calls.json", {"To": to, "From": self.from_, "Twiml": twiml})["sid"]

    def status(self, sid):
        return self._req(f"Calls/{sid}.json")["status"]

    def hang_up(self, sid):
        self._req(f"Calls/{sid}.json", {"Status": "completed"})


class Baresip:
    """baresip's ctrl_tcp port (deploy/baresip/config), JSON in netstrings.

    If Twilio's BYE never reaches baresip, baresip keeps the call up and holds the
    loopback card. The next call then answers on line 2 with no audio: the phone
    hears ringing and is hung up (2026-12-10). So the bridge clears baresip's calls
    before it dials and after the phone hangs up."""

    def __init__(self, addr):
        host, _, port = addr.rpartition(":")
        self.addr = (host or "127.0.0.1", int(port))

    def _cmd(self, command):
        body = json.dumps({"command": command, "token": command}).encode()
        with socket.create_connection(self.addr, timeout=2) as s:
            s.sendall(b"%d:%s," % (len(body), body))
            buf, end = b"", time.monotonic() + 2
            while time.monotonic() < end:
                while True:   # whole netstrings in buf; events come in among them
                    head, colon, rest = buf.partition(b":")
                    if not colon or not head.isdigit() or len(rest) < int(head) + 1:
                        break
                    n = int(head)
                    msg, buf = json.loads(rest[:n]), rest[n + 1:]
                    if msg.get("response"):
                        return msg.get("data", "")
                d = s.recv(4096)
                if not d:
                    break
                buf += d
        raise RuntimeError(f"baresip: no answer to {command}")

    def calls(self):
        data = self._cmd("listcalls")
        i = data.find("Active calls (")
        return int(data[i + 14:data.index(")", i)]) if i >= 0 else 0

    def hang_up_all(self, why):
        """Hang up every call baresip holds (1.1.0's hangup takes one at a time)."""
        try:
            for _ in range(4):
                n = self.calls()
                if not n:
                    return
                print(f"phone: baresip still holds {n} call(s) {why}: hanging up", flush=True)
                self._cmd("hangup")
                time.sleep(0.3)
            print("phone: baresip won't hang up: restart safenet-sip", flush=True)
        except (OSError, ValueError, RuntimeError) as e:
            print(f"phone: can't reach baresip's ctrl port: {e}", flush=True)


def mask(number):
    return number[:-4].rstrip("0123456789") + "***" + number[-4:] if len(number) > 4 else "***"


def open_serial(path, baud):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    attrs = termios.tcgetattr(fd)
    attrs[0] = attrs[1] = attrs[3] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[4] = attrs[5] = getattr(termios, "B%d" % baud)
    attrs[6][termios.VMIN], attrs[6][termios.VTIME] = 1, 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


class Call:
    def __init__(self, args):
        self.port = args.port
        self.fd = open_serial(args.port, args.baud)
        self.lc3 = Lc3(args.lc3)
        self.default_key, self.keys_path = args.key, args.keys
        self.key_wearable = None
        self.crypto = Crypto(args.key)
        self.stream_id, self.wearable_id = None, None
        self.live = False
        self.end_phase = None
        self.hangup_after = args.hangup_after
        self.live_since = None   # monotonic time the current call first went LIVE
        self.hung_up = False
        self.lock = threading.Lock()
        self.seq = 0
        self.next_up = None
        self.stats = dict(up=0, bad=0, plc=0, down=0)
        self.health = dict(n=0, sum=0, sq=0, pinned=0)
        lat = str(args.latency_ms)
        self.sip = args.sip
        self.tone, self.level, self.mic_gain = args.tone, args.level, args.mic_gain
        if self.sip:
            # 8 kHz to and from baresip through the loopback card.
            alsa = ["-q", "-t", "raw", "-f", "S16_LE", "-r", "8000", "-c", "1",
                    f"--buffer-time={args.latency_ms * 1000}"]
            self.speaker = subprocess.Popen(["aplay", "-D", args.loop_out, *alsa],
                                            stdin=subprocess.PIPE)
            self.mic = None if args.tone else subprocess.Popen(
                ["arecord", "-D", args.loop_in, *alsa], stdout=subprocess.PIPE)
            self.down8, self.up16 = Resample2(up=False), Resample2(up=True)
            self.twilio = Twilio(args.sip_uri, args.voice)
            self.baresip = Baresip(args.sip_ctrl)
            self.rounds = args.rounds
            self.dialing = None   # stream id the phone thread is working on
            self.state_file = args.state_file
            self.numbers_file = args.numbers_file
            self.contacts = os.path.expanduser(args.contacts)
            self.names_file = args.names
            print("phone: " + (f"Twilio calls each wearer's family (site list "
                               f"{', '.join(mask(n) for n in self.twilio.to) or 'none'}), "
                               f"then {args.sip_uri}" if self.twilio.ok
                               else "TWILIO_* not set: dry run, nobody is called"), flush=True)
        else:
            self.speaker = subprocess.Popen(
                ["pacat", "--playback", "--raw", "--format=s16le", "--rate=16000", "--channels=1",
                 "--latency-msec=" + lat], stdin=subprocess.PIPE)
            self.mic = None if args.tone else subprocess.Popen(
                ["parec", "--raw", "--format=s16le", "--rate=16000", "--channels=1",
                 "--latency-msec=" + lat], stdout=subprocess.PIPE)

    def out(self, pcm):
        """16 kHz wearable audio to the speaker (or the phone leg at 8 kHz)."""
        if self.sip:
            pcm = struct.pack("<80h", *self.down8(struct.unpack("<160h", pcm)))
        self.speaker.stdin.write(pcm)

    def send(self, typ, dest, payload):
        body = HDR.pack(PROTO_VER, ID_ROOT, dest, typ, self.seq & 0xFFFF, len(payload)) + payload
        self.seq += 1
        os.write(self.fd, pack(body))

    def on_body(self, body):
        if len(body) < HDR.size:
            return
        ver, src, dest, typ, seq, ln = HDR.unpack_from(body)
        payload = body[HDR.size:]
        if ver != PROTO_VER or ln != len(payload):
            return
        if typ == T_CALL_EVENT and ln == EVENT.size:
            stream, wearable, anchor, kind, phase, reason = EVENT.unpack(payload)
            print(f"call {PH_NAMES.get(phase, phase)}: stream {stream}, wearable {wearable}, "
                  f"anchor {anchor}", flush=True)
            dial = False
            with self.lock:
                if phase == PH_LIVE:
                    if stream != self.stream_id or self.live_since is None:
                        # A new call. LIVE again after REPAIRING keeps its start time.
                        self.live_since, self.hung_up = time.monotonic(), False
                    if stream != self.stream_id:
                        self.use_key(wearable)
                    self.stream_id, self.wearable_id, self.live = stream, wearable, True
                    self.next_up = None
                    if self.sip and self.dialing != stream:
                        self.dialing, dial = stream, True
                elif phase in (4, 5, 6, PH_NO_VOICE):
                    self.live = False
                    self.live_since = None
                    self.end_phase = phase  # 5 = CANCELLED (green)
            if phase == PH_NO_VOICE and self.sip:
                # The alert stands but no voice line opens: don't dial, let the
                # alerter's announcement calls say so.
                print(f"phone: no voice line to wearable {wearable}: not dialling", flush=True)
                self.voice_state(wearable, stream, "no_voice")
            if dial:
                threading.Thread(target=self.phone, args=(stream, wearable, kind, anchor),
                                 daemon=True).start()
        elif typ == T_VOICE_UP and ln >= VDATA.size:
            stream, n, flen, first = VDATA.unpack_from(payload)
            if flen != FRAME_BYTES or len(payload) != VDATA.size + n * flen:
                return
            with self.lock:
                if self.stream_id is None:  # root started before us: join in
                    self.use_key(dest)
                    self.stream_id, self.wearable_id, self.live = stream, dest, True
            for i in range(n):
                self.play(first + i, payload[VDATA.size + i * flen:VDATA.size + (i + 1) * flen])

    def use_key(self, wearable):
        """Voice key for this wearable: its provisioned one, else --key. Called
        with the lock held, at the start of each call."""
        key, where = self.default_key, "--key (development placeholder)"
        try:
            with open(os.path.expanduser(self.keys_path)) as f:
                k = json.load(f).get(str(wearable))
            if k:
                key, where = k, "provisioned"
        except (OSError, ValueError):
            pass
        try:
            self.crypto = Crypto(key)
        except ValueError:
            print(f"bad voice key for wearable {wearable} in {self.keys_path}; using --key",
                  flush=True)
            self.crypto = Crypto(self.default_key)
            where = "--key"
        self.key_wearable = wearable
        print(f"voice key for wearable {wearable}: {where}", flush=True)

    def play(self, num, frame):
        if self.next_up is not None:
            gap = (num - self.next_up) & 0xFFFF
            if gap >= 0x8000:
                return  # late
            for _ in range(min(gap, 5)):  # conceal up to 50 ms of losses
                self.out(self.lc3.decode(None))
                self.stats["plc"] += 1
        self.next_up = (num + 1) & 0xFFFF
        lc3 = self.crypto.open(frame)
        if lc3 is None:
            self.stats["bad"] += 1
        else:
            self.stats["up"] += 1
        pcm = self.lc3.decode(lc3)
        self.audio_health(pcm)
        self.out(pcm)
        self.speaker.stdin.flush()

    def audio_health(self, pcm):
        """Wearable audio level, DC offset and full-scale samples, for the 5 s line."""
        x = struct.unpack("<160h", pcm)
        h = self.health
        h["n"] += len(x)
        h["sum"] += sum(x)
        h["sq"] += sum(v * v for v in x)
        h["pinned"] += sum(1 for v in x if v >= 32000 or v <= -32000)

    def rx_loop(self):
        buf = bytearray()
        while True:
            chunk = os.read(self.fd, 4096)
            if not chunk:
                # An unplugged tty reads empty forever: exit so systemd restarts us.
                if os.fstat(self.fd).st_nlink == 0 or not os.path.exists(self.port):
                    print(f"root link {self.port} gone: exiting", flush=True)
                    os._exit(1)
                time.sleep(0.02)
                continue
            buf += chunk
            while True:
                end = buf.find(b"\x00")
                if end < 0:
                    break
                frame, buf = bytes(buf[:end]), buf[end + 1:]
                body = unpack(frame) if frame else None
                if body:
                    self.on_body(body)

    def tone_frames(self):
        """A 440 Hz tone at --level dBFS, 1 s on and 1 s off, paced by the clock."""
        n, t0, k = 0, time.monotonic(), 0
        amp = 32767 * 10 ** (self.level / 20)
        while True:
            on = (k // 100) % 2 == 0
            yield struct.pack("<160h", *[
                int(amp * math.sin(2 * math.pi * 440 * (n + i) / RATE)) if on else 0
                for i in range(PCM_N)])
            n += PCM_N
            k += 1
            time.sleep(max(0.0, t0 + k * FRAME_US / 1e6 - time.monotonic()))

    def mic_frames(self):
        gain = 10 ** (self.mic_gain / 20)
        n_in = PCM_N // 2 if self.sip else PCM_N  # the phone leg is 8 kHz
        while True:
            pcm = self.mic.stdout.read(n_in * 2)
            if len(pcm) < n_in * 2:
                return
            if self.sip:
                pcm = struct.pack("<160h", *self.up16(struct.unpack(f"<{n_in}h", pcm)))
            if gain != 1:
                pcm = struct.pack("<160h", *[max(-32768, min(32767, int(x * gain)))
                                             for x in struct.unpack("<160h", pcm)])
            yield pcm

    def mic_loop(self):
        """The mic (or the tone) arrives at its own real-time rate: that paces the downlink."""
        batch, first = [], 0
        for pcm in (self.tone_frames() if self.tone else self.mic_frames()):
            with self.lock:
                live, stream, wearable = self.live, self.stream_id, self.wearable_id
            if not live:
                batch = []
                continue
            batch.append(self.crypto.seal(self.lc3.encode(pcm)))
            if len(batch) == DOWN_BATCH:
                payload = VDATA.pack(stream, len(batch), FRAME_BYTES, first & 0xFFFF) + b"".join(batch)
                self.send(T_VOICE_DATA, wearable, payload)
                self.stats["down"] += len(batch)
                first += len(batch)
                batch = []

    def run(self):
        threading.Thread(target=self.rx_loop, daemon=True).start()
        threading.Thread(target=self.mic_loop, daemon=True).start()
        print("waiting for a call (press red on the wearable)...", flush=True)
        tick = 0
        while True:
            time.sleep(1)
            tick += 1
            self.maybe_hang_up()
            if tick % 5:
                continue
            s = self.stats
            if self.live:
                h, self.health = self.health, dict(n=0, sum=0, sq=0, pinned=0)
                mic = ""
                if h["n"]:
                    rms = math.sqrt(h["sq"] / h["n"])
                    mic = (f"; mic mean {h['sum'] / h['n']:+.0f}, rms "
                           f"{20 * math.log10(max(rms, 1) / 32768):.0f} dBFS, "
                           f"pinned {100 * h['pinned'] / h['n']:.1f}%")
                print(f"live: from wearable {s['up']} frames ({s['bad']} undecryptable, "
                      f"{s['plc']} concealed), to wearable {s['down']}{mic}", flush=True)


    def site_numbers(self):
        """TWILIO_TO, or the part of it --numbers-file picks: one number (or its
        last digits) per line, in calling order. Read at every call, so it can be
        changed without a restart. Missing, empty or matching nothing: all."""
        try:
            with open(self.numbers_file) as f:
                want = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError:
            want = []
        picked = [n for w in want for n in self.twilio.to if n.endswith(w)]
        if want and picked:
            print(f"phone: {self.numbers_file}: site list {', '.join(mask(n) for n in picked)}",
                  flush=True)
            return picked
        return self.twilio.to

    def numbers(self, wearable):
        """This wearer's family, then the site list as their setting says
        (sn_contacts.py, ~/.safenet/contacts.json, read at every call)."""
        site = self.site_numbers()
        try:
            picked = sn_contacts.numbers_for(wearable, site, self.contacts)
        except Exception as e:  # a broken contacts file must not stop the call
            print(f"phone: can't read {self.contacts} ({e}): site list instead", flush=True)
            return site
        print(f"phone: wearable {wearable} calls {', '.join(mask(n) for n in picked) or 'nobody'}",
              flush=True)
        return picked

    def wearer(self, wearable):
        """'Grandma' from the dashboard's names file, or 'Wearable 91'."""
        try:
            with open(self.names_file) as f:
                name = (json.load(f).get("wearables") or {}).get(str(wearable), "")
        except (OSError, ValueError):
            name = ""
        return str(name).strip()[:40] or f"Wearable {wearable}"

    def room(self, anchor):
        """The room of the anchor carrying the call, from --names "anchor_rooms"
        ({"2": "kitchen"}), or "" if unknown."""
        try:
            with open(self.names_file) as f:
                room = (json.load(f).get("anchor_rooms") or {}).get(str(anchor), "")
        except (OSError, ValueError, AttributeError):
            room = ""
        return str(room).strip()[:40]

    def call_text(self, wearable, kind, anchor):
        """What the callee hears before the wearer is put through."""
        name = self.wearer(wearable)
        if kind == 2:  # SOS
            what = f"{name} pressed their help button."
        else:
            room = self.room(anchor) if anchor else ""
            what = f"{name} may have fallen near {room}." if room else f"{name} may have fallen."
        return f"This is SafeNet. {what} Connecting you now so you can talk to them."

    def voice_state(self, wearable, stream, state):
        """--sip: tell tools/sn_alert.py (SN_VOICE_WAIT_S) how the phone leg went, so
        a fall gets one call: this one, or its announcement calls if this failed."""
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"wearable": str(wearable), "stream": stream, "state": state,
                           "t": time.time()}, f)
            os.replace(tmp, self.state_file)
        except OSError as e:
            print(f"phone: can't write {self.state_file}: {e}", flush=True)

    def phone(self, stream, wearable, kind, anchor=0):
        """--sip: ring each number until one answers; that call carries the audio
        until either side ends it."""
        if not self.twilio.ok:
            return self._phone(stream, wearable, kind, anchor)
        self.baresip.hang_up_all("from an earlier call")
        try:
            return self._phone(stream, wearable, kind, anchor)
        finally:
            self.baresip.hang_up_all("after the phone call")

    def _phone(self, stream, wearable, kind, anchor):
        text = self.call_text(wearable, kind, anchor)
        tw = self.twilio
        numbers = self.numbers(wearable)

        def ours():
            with self.lock:
                return self.live and self.stream_id == stream

        if tw.ok:
            self.voice_state(wearable, stream, "calling")

        def gone():
            """The wearable's call ended before anyone answered."""
            self.voice_state(wearable, stream,
                             "cancelled" if self.end_phase == PH_CANCELLED else "failed")

        if not numbers:
            print(f"phone: nobody to call for wearable {wearable}: add their family's numbers "
                  f"on the dashboard", flush=True)
            self.voice_state(wearable, stream, "failed")  # the alerter logs it too
            return
        for rnd in range(1, max(self.rounds, 1) + 1):
            for to in numbers:
                if not ours():
                    gone()
                    return
                if not tw.ok:
                    print(f"phone: dry run, would call {mask(to)}: {text}", flush=True)
                    self.voice_state(wearable, stream, "failed")
                    return
                try:
                    sid = tw.call(to, text)
                except Exception as e:
                    print(f"phone: call to {mask(to)} failed: {e}", flush=True)
                    continue
                print(f"phone: calling {mask(to)} (round {rnd})", flush=True)
                status, answered = "queued", False
                while status not in TWILIO_FINAL:
                    time.sleep(2)
                    if not ours():
                        print(f"phone: wearable call over, hanging up {mask(to)}", flush=True)
                        try:
                            tw.hang_up(sid)
                        except Exception as e:
                            print(f"phone: hang-up failed: {e}", flush=True)
                        if not answered:
                            gone()
                        return
                    try:
                        st = tw.status(sid)
                    except Exception as e:
                        print(f"phone: status unavailable: {e}", flush=True)
                        continue
                    if st != status:
                        print(f"phone: {mask(to)} {st}", flush=True)
                    if st == "in-progress" and not answered:
                        self.voice_state(wearable, stream, "answered")
                    status, answered = st, answered or st == "in-progress"
                if answered or status == "completed":
                    print(f"phone: {mask(to)} hung up: ending the wearable's call", flush=True)
                    self.send(T_VOICE_CLOSE, wearable, CLOSE.pack(stream, R_ROOT_CLOSED))
                    return
        print(f"phone: nobody answered after {self.rounds} round(s)", flush=True)
        self.voice_state(wearable, stream, "failed")

    def maybe_hang_up(self):
        """--hangup-after: end the call from this side, as the Pi would, with VOICE_CLOSE."""
        with self.lock:
            if (self.hangup_after is None or self.live_since is None or self.hung_up
                    or time.monotonic() - self.live_since < self.hangup_after):
                return
            self.hung_up, stream, wearable = True, self.stream_id, self.wearable_id
        print(f"hanging up stream {stream} after {self.hangup_after:g} s", flush=True)
        self.send(T_VOICE_CLOSE, wearable, CLOSE.pack(stream, R_ROOT_CLOSED))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", default="/dev/ttyUSB2", help="USB-serial adapter on the root's UART1")
    ap.add_argument("--baud", type=int, default=921600, help="must match CONFIG_SN_PI_UART_BAUD")
    ap.add_argument("--lc3", required=True, help="path to liblc3.so")
    ap.add_argument("--key", default=DEV_KEY,
                    help="AES-128 voice key, 32 hex digits, for wearables not in --keys")
    ap.add_argument("--keys", default="~/.safenet/voice_keys.json",
                    help="per-wearable voice keys written by the totem's provisioning tool")
    ap.add_argument("--tone", action="store_true",
                    help="send a 440 Hz tone (1 s on, 1 s off) instead of the mic")
    ap.add_argument("--mic-gain", type=float, default=0, help="PC mic gain, dB")
    ap.add_argument("--level", type=float, default=-24, help="tone level, dBFS")
    ap.add_argument("--latency-ms", type=int, default=40, help="pacat/parec buffer")
    ap.add_argument("--hangup-after", type=float, metavar="S",
                    help="end each call S seconds after it first goes LIVE")
    ap.add_argument("--sip", action="store_true",
                    help="phone leg: Twilio calls TWILIO_TO and bridges to baresip (see above)")
    ap.add_argument("--sip-uri", default="sip:totem-001@safenet-umich.sip.twilio.com",
                    help="baresip's registered address, which Twilio dials after the alert")
    ap.add_argument("--sip-ctrl", default="127.0.0.1:4444",
                    help="baresip's ctrl_tcp_listen, to clear calls whose BYE was lost")
    ap.add_argument("--loop-out", default="hw:Loopback,0,0", help="--sip: wearable audio to baresip")
    ap.add_argument("--loop-in", default="hw:Loopback,1,1", help="--sip: phone audio from baresip")
    ap.add_argument("--rounds", type=int, default=3, help="--sip: times through TWILIO_TO")
    ap.add_argument("--numbers-file", default="voice_numbers.txt",
                    help="--sip: which TWILIO_TO numbers to ring, in order (see numbers())")
    ap.add_argument("--contacts", default=sn_contacts.DEFAULT_PATH,
                    help="--sip: each wearer's family numbers (tools/sn_contacts.py)")
    ap.add_argument("--names", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "..", "safenet_names.json"),
                    help="--sip: wearer names, as the dashboard keeps them, and "
                         "\"anchor_rooms\" {anchor id: room} for the call's opening line")
    ap.add_argument("--state-file", default="logs/voice_state.json",
                    help="--sip: phone-leg state for tools/sn_alert.py (SN_VOICE_WAIT_S)")
    ap.add_argument("--voice", default=os.environ.get("SN_CALL_VOICE", "alice"),
                    help="Twilio <Say> voice")
    args = ap.parse_args()
    try:
        Call(args).run()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
