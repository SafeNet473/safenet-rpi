#!/usr/bin/env python3
"""Shares the root ESP32's one USB console between the dashboard and voice calls.

The root (CONFIG_SN_PI_LINK_CONSOLE) sends its text log and its sn_link voice
frames on the same CP2102 USB-serial, at 921600. Frames go as 0x00 <cobs> 0x00;
text never holds a 0x00. This daemon owns that port and offers two ptys:

  --text  (default /run/safenet/root-text):  whole text lines, both ways. The
          dashboard reads the log here and types "call <id>" / "end <id>".
  --voice (default /run/safenet/root-voice): frames only, as <cobs> 0x00, the
          format the FTDI on UART1 used to carry. sn_pc_call.py uses it unchanged.

Root -> Pi: a frame can land between two halves of a log line; the halves are
joined again before the line goes out. A 0x00 lost on the wire puts us out of
step for one frame at most: whatever between two 0x00s fails the CRC is taken as
text (dropped if it isn't printable) and the second 0x00 as the next opener.

Pi -> root: text lines and frames are written whole, never mixed, so the root's
own parser (sn_pi_link.c) sees them cleanly.

The ptys stay up when the root is unplugged; the port is reopened when it
comes back. Usage (the Pi service sets these from SN_PORT):
  python3 tools/sn_root_mux.py --port /dev/serial/by-id/usb-Silicon_Labs_CP2102_...
"""
import argparse
import errno
import fcntl
import os
import selectors
import signal
import struct
import subprocess
import sys
import termios
import time
import tty

PROTO_VER = 1
HDR = struct.Struct("<BBBBHB")  # ver src dest type seq len (sn_hdr_t)
FRAME_MAX = 7 + 255 + 2 + 2 + 2  # SN_LINK_FRAME_MAX(SN_LINK_MAX_BODY), delimiter excluded
FRAME_IDLE_S = 0.05              # silence that ends frame mode (root uses 20 ms)
TEXT_LINE_MAX = 4096
STTY_RAW = ["raw", "-echo", "-hupcl", "-crtscts", "clocal", "cread", "cs8", "-cstopb",
            "-parenb", "min", "1", "time", "0"]
PRINTABLE = set(range(0x20, 0x7F)) | {0x09, 0x0A, 0x0D, 0x1B}  # 0x1B: ESP_LOG colours


def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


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


def is_frame(seg):
    """True if seg (no delimiters) is a whole sn_link frame with a sane sn_hdr_t."""
    if not 3 <= len(seg) <= FRAME_MAX:
        return False
    raw = cobs_decode(seg)
    if raw is None or len(raw) < HDR.size + 2:
        return False
    body, crc = raw[:-2], struct.unpack("<H", raw[-2:])[0]
    if crc16(body) != crc:
        return False
    ver, _, _, _, _, n = HDR.unpack_from(body)
    return ver == PROTO_VER and HDR.size + n == len(body)


def open_root(path, baud):
    """Raw mode via stty while we hold the fd (Python termios left the CP2102 at
    the wrong speed on the Pi 5, see safenet_dash.py), DTR/RTS low so the board
    isn't held in reset or download mode."""
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        try:
            r = subprocess.run(["stty", "-F", path, str(baud)] + STTY_RAW,
                               capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired:
            # Seen 2026-11-12 right after a replug, while the CP2102 was still
            # starting up: retry like any other failed open.
            raise OSError(f"stty {path}: timed out") from None
        if r.returncode != 0:
            raise OSError(f"stty {path}: {r.stderr.strip()}")
        termios.tcflush(fd, termios.TCIOFLUSH)
        try:
            fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS))
        except OSError:
            pass  # a pty (tests) has no modem lines
    except BaseException:
        os.close(fd)
        raise
    return fd


class Pty:
    """A pty whose slave sits at a fixed symlink. We hold the slave open ourselves
    so the master never reads EIO while no client is attached; clients flush
    their input when they open, so nothing stale reaches them."""

    def __init__(self, link):
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        os.set_blocking(self.master, False)
        self.link = link
        os.makedirs(os.path.dirname(link) or ".", exist_ok=True)
        tmp = link + ".new"
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        os.symlink(os.ttyname(self.slave), tmp)
        os.replace(tmp, link)
        self.drops = 0

    def send(self, data):
        """Never blocks: with no reader the pty buffer fills, and then we drop."""
        try:
            n = os.write(self.master, data)
            if n != len(data):
                self.drops += 1
        except BlockingIOError:
            self.drops += 1

    def close(self):
        try:
            if os.readlink(self.link) == os.ttyname(self.slave):
                os.unlink(self.link)
        except OSError:
            pass


class RootRx:
    """Splits the root's byte stream into text lines and frames (see module doc)."""

    def __init__(self, on_line, on_frame):
        self.on_line, self.on_frame = on_line, on_frame
        self.text = bytearray()
        self.seg = bytearray()
        self.in_frame = False
        self.last = 0.0
        self.n_frames = self.n_bad = 0

    def _text(self, data):
        self.text += data
        *lines, rest = self.text.split(b"\n")
        for ln in lines:
            self.on_line(bytes(ln) + b"\n")
        self.text = bytearray(rest[-TEXT_LINE_MAX:])

    def _not_frame(self):
        if self.seg and all(b in PRINTABLE for b in self.seg):
            self._text(self.seg)
        self.seg = bytearray()

    def feed(self, data, now):
        if self.in_frame and now - self.last > FRAME_IDLE_S:
            self.idle()
        self.last = now
        for b in data:
            if not self.in_frame:
                if b == 0:
                    self.in_frame = True
                    self.seg = bytearray()
                else:
                    self.text.append(b)
                    if b == 0x0A:
                        self._text(b"")
                continue
            if b != 0:
                self.seg.append(b)
                if len(self.seg) > FRAME_MAX:  # far too long for a frame: text
                    self._not_frame()
                    self.in_frame = False
                continue
            if not self.seg:
                continue  # 0x00 0x00 between back-to-back frames
            if is_frame(self.seg):
                self.n_frames += 1
                self.on_frame(bytes(self.seg))
                self.seg = bytearray()
                self.in_frame = False
            else:
                self.n_bad += 1
                self._not_frame()  # and this 0x00 opens the next frame

    def idle(self):
        if self.in_frame:
            self._not_frame()
            self.in_frame = False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", default=os.environ.get("SN_ROOT_PORT") or os.environ.get("SN_PORT"),
                    help="root CP2102 (default: $SN_ROOT_PORT, else $SN_PORT)")
    ap.add_argument("--baud", type=int, default=921600, help="must match CONFIG_SN_PI_CONSOLE_BAUD")
    ap.add_argument("--text", default="/run/safenet/root-text", help="pty link for the dashboard")
    ap.add_argument("--voice", default="/run/safenet/root-voice", help="pty link for sn_pc_call.py")
    ap.add_argument("--stats-s", type=float, default=30, help="stats line period, 0 = off")
    args = ap.parse_args()
    if not args.port:
        ap.error("no --port and no $SN_PORT")

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # systemd stop: remove the links
    text, voice = Pty(args.text), Pty(args.voice)
    print(f"mux: {args.port} @ {args.baud} -> text {args.text}, voice {args.voice}", flush=True)

    root_fd = None
    rx = RootRx(text.send, lambda seg: voice.send(seg + b"\x00"))
    up_text = bytearray()   # dashboard -> root, until a newline
    up_voice = bytearray()  # sn_pc_call -> root, until a 0x00
    n_up_lines = n_up_frames = 0
    sel = selectors.DefaultSelector()
    sel.register(text.master, selectors.EVENT_READ, "text")
    sel.register(voice.master, selectors.EVENT_READ, "voice")
    next_open = next_stat = 0.0

    def to_root(data):
        """Whole lines and frames only. The CP2102 drains 92 kB/s, so a short
        blocking wait is fine; on error the port is dropped and reopened."""
        nonlocal root_fd
        if root_fd is None:
            return False
        try:
            os.set_blocking(root_fd, True)
            os.write(root_fd, data)
            os.set_blocking(root_fd, False)
            return True
        except OSError as e:
            drop_root(e)
            return False

    def drop_root(e):
        nonlocal root_fd
        print(f"mux: root port lost: {e}", flush=True)
        try:
            sel.unregister(root_fd)
        except (KeyError, ValueError):
            pass
        os.close(root_fd)
        root_fd = None
        rx.idle()

    try:
        while True:
            now = time.monotonic()
            if root_fd is None and now >= next_open:
                next_open = now + 1.0
                try:
                    root_fd = open_root(args.port, args.baud)
                    sel.register(root_fd, selectors.EVENT_READ, "root")
                    print(f"mux: root port open", flush=True)
                except OSError as e:
                    if e.errno not in (errno.ENOENT, None):
                        print(f"mux: can't open {args.port}: {e}", flush=True)
            if args.stats_s and now >= next_stat:
                if next_stat:
                    print(f"mux: down frames={rx.n_frames} bad={rx.n_bad} "
                          f"text_drop={text.drops} voice_drop={voice.drops} "
                          f"up lines={n_up_lines} frames={n_up_frames} "
                          f"root={'open' if root_fd is not None else 'closed'}", flush=True)
                next_stat = now + args.stats_s

            for key, _ in sel.select(timeout=FRAME_IDLE_S):
                fd, who = key.fd, key.data
                try:
                    data = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                except OSError as e:
                    if who == "root":
                        drop_root(e)
                    continue
                if who == "root":
                    if not data:  # unplugged tty reads empty
                        if not os.path.exists(args.port):
                            drop_root(OSError("device unplugged"))
                        continue
                    rx.feed(data, time.monotonic())
                elif who == "text":
                    up_text += data
                    *lines, rest = up_text.split(b"\n")
                    for ln in lines:
                        ln = ln.rstrip(b"\r")
                        if ln and to_root(ln + b"\n"):
                            n_up_lines += 1
                    up_text = bytearray(rest[-TEXT_LINE_MAX:])
                else:
                    up_voice += data
                    *segs, rest = up_voice.split(b"\x00")
                    for seg in segs:
                        if seg and to_root(b"\x00" + seg + b"\x00"):
                            n_up_frames += 1
                    up_voice = bytearray(rest[-FRAME_MAX:])
            if rx.in_frame and time.monotonic() - rx.last > FRAME_IDLE_S:
                rx.idle()
    except KeyboardInterrupt:
        pass
    finally:
        text.close()
        voice.close()


if __name__ == "__main__":
    sys.exit(main())
