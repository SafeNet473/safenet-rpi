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

The key is the development placeholder (CONFIG_CIS_DEV_KEY): calls are not
private. Testing only. No echo cancellation: use headphones or keep the PC's
speaker away from the wearable's mic.

  python3 tools/sn_pc_call.py --port /dev/ttyUSB2 --lc3 /path/to/liblc3.so
"""

import argparse
import ctypes
import math
import os
import struct
import subprocess
import sys
import termios
import threading
import time

from cryptography.hazmat.primitives.ciphers.aead import AESCCM

PROTO_VER = 1
ID_ROOT = 0
T_VOICE_DATA, T_VOICE_CLOSE, T_VOICE_UP, T_CALL_EVENT = 9, 10, 12, 13
R_ROOT_CLOSED = 1                    # enum sn_voice_reason
PH_NAMES = {1: "GRACE", 2: "LIVE", 3: "REPAIRING", 4: "ENDED", 5: "CANCELLED", 6: "NO_CALL"}
HDR = struct.Struct("<BBBBHB")       # ver src dest type seq len
VDATA = struct.Struct("<BBBH")       # stream_id n_frames frame_len first_frame
EVENT = struct.Struct("<BBBBBB")     # stream wearable anchor kind phase reason
CLOSE = struct.Struct("<BB")         # stream_id reason (sn_voice_close_t)

FRAME_US, RATE, PCM_N = 10000, 16000, 160
LC3_BYTES, FRAME_BYTES = 40, 50      # LC3 + session 4, counter 2, tag 4
ROLE_CENTRAL, ROLE_PERIPHERAL = 0x01, 0x02
DEV_KEY = "000102030405060708090a0b0c0d0e0f"
DOWN_BATCH = 2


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
        self.fd = open_serial(args.port, args.baud)
        self.lc3 = Lc3(args.lc3)
        self.crypto = Crypto(args.key)
        self.stream_id, self.wearable_id = None, None
        self.live = False
        self.hangup_after = args.hangup_after
        self.live_since = None   # monotonic time the current call first went LIVE
        self.hung_up = False
        self.lock = threading.Lock()
        self.seq = 0
        self.next_up = None
        self.stats = dict(up=0, bad=0, plc=0, down=0)
        self.health = dict(n=0, sum=0, sq=0, pinned=0)
        lat = str(args.latency_ms)
        self.speaker = subprocess.Popen(
            ["pacat", "--playback", "--raw", "--format=s16le", "--rate=16000", "--channels=1",
             "--latency-msec=" + lat], stdin=subprocess.PIPE)
        self.tone, self.level, self.mic_gain = args.tone, args.level, args.mic_gain
        self.mic = None if args.tone else subprocess.Popen(
            ["parec", "--raw", "--format=s16le", "--rate=16000", "--channels=1",
             "--latency-msec=" + lat], stdout=subprocess.PIPE)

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
            with self.lock:
                if phase == 2:
                    if stream != self.stream_id or self.live_since is None:
                        # A new call. LIVE again after REPAIRING keeps its start time.
                        self.live_since, self.hung_up = time.monotonic(), False
                    self.stream_id, self.wearable_id, self.live = stream, wearable, True
                    self.next_up = None
                elif phase in (4, 5, 6):
                    self.live = False
                    self.live_since = None
        elif typ == T_VOICE_UP and ln >= VDATA.size:
            stream, n, flen, first = VDATA.unpack_from(payload)
            if flen != FRAME_BYTES or len(payload) != VDATA.size + n * flen:
                return
            with self.lock:
                if self.stream_id is None:  # root started before us: join in
                    self.stream_id, self.wearable_id, self.live = stream, dest, True
            for i in range(n):
                self.play(first + i, payload[VDATA.size + i * flen:VDATA.size + (i + 1) * flen])

    def play(self, num, frame):
        if self.next_up is not None:
            gap = (num - self.next_up) & 0xFFFF
            if gap >= 0x8000:
                return  # late
            for _ in range(min(gap, 5)):  # conceal up to 50 ms of losses
                self.speaker.stdin.write(self.lc3.decode(None))
                self.stats["plc"] += 1
        self.next_up = (num + 1) & 0xFFFF
        lc3 = self.crypto.open(frame)
        if lc3 is None:
            self.stats["bad"] += 1
        else:
            self.stats["up"] += 1
        pcm = self.lc3.decode(lc3)
        self.audio_health(pcm)
        self.speaker.stdin.write(pcm)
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
            buf += os.read(self.fd, 4096)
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
        while True:
            pcm = self.mic.stdout.read(PCM_N * 2)
            if len(pcm) < PCM_N * 2:
                return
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
    ap.add_argument("--key", default=DEV_KEY, help="AES-128 voice key, 32 hex digits")
    ap.add_argument("--tone", action="store_true",
                    help="send a 440 Hz tone (1 s on, 1 s off) instead of the mic")
    ap.add_argument("--mic-gain", type=float, default=0, help="PC mic gain, dB")
    ap.add_argument("--level", type=float, default=-24, help="tone level, dBFS")
    ap.add_argument("--latency-ms", type=int, default=40, help="pacat/parec buffer")
    ap.add_argument("--hangup-after", type=float, metavar="S",
                    help="end each call S seconds after it first goes LIVE")
    args = ap.parse_args()
    try:
        Call(args).run()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
