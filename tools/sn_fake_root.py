#!/usr/bin/env python3
"""Fake root ESP console, for testing safenet_dash.py without the mesh.

Opens a pseudo-terminal and prints root-style lines into it: a HELLO from
Anchor 1 every 3 s, and on demand a fall or SOS (ALERT, then ALERTAT half a
second later, as the real root does), and toggles the wearable's touch sensor
(worn=1/0 on its SIGHT). Point the dashboard at the path it prints.

Standard library only. Usage (two terminals):
    python3 tools/sn_fake_root.py
    python3 tools/safenet_dash.py -p /dev/pts/N --http 8081 [--no-alerts]
then type f (fall), s (SOS), w (take off / put on) or q (quit) + Enter in the first one.
"""

import os
import pty
import threading
import time

MAC = "00:70:07:ad:7a:20"  # Anchor 1 in safenet_dash.KNOWN


def main():
    master, slave = pty.openpty()
    print(f"fake root on {os.ttyname(slave)}")
    print("f = fall, s = SOS, w = take off / put on, q = quit (then Enter)")
    t0 = time.monotonic()
    lock = threading.Lock()
    worn = {"v": 1}

    def send(line):
        with lock:
            os.write(master, f"SN t={time.monotonic() - t0:.1f} {line}\r\n".encode())

    def hello():
        send(f"LOC FOUND w=64 a=1 from=0 rssi=-60 mac={MAC}")
        while True:
            # Like the root's 10 s WHERE: the card appears on it even when the
            # dashboard opened the port after LOC FOUND (it flushes on open).
            send("WHERE w=64 a=1 rssi=-60 age=0 seen=1:-60")
            up = int(time.monotonic() - t0)
            send(f"HELLO mac={MAC} a=1 layer=2 rssi=-55 q=0 up={up} uok={up} ubad=0")
            send(f"SIGHT w=64 a=1 avg=-60 max=-55 n=5 seq=0 worn={worn['v']}")
            time.sleep(3)

    threading.Thread(target=hello, daemon=True).start()
    seq = int(time.time()) % 10000  # new (w, seq) every run: the dashboard de-duplicates on it
    while True:
        cmd = input().strip().lower()
        if cmd == "q":
            break
        if cmd == "w":
            worn["v"] ^= 1
            print("worn" if worn["v"] else "not worn (SIGHT every 3 s)")
        if cmd in ("f", "s"):
            seq += 1
            kind = "FALL" if cmd == "f" else "SOS"
            send(f"ALERT w=64 seq={seq} kind={kind} a=1 rssi=-60")
            time.sleep(0.5)
            send(f"ALERTAT w=64 seq={seq} a=1 rssi=-60 mac={MAC}")
            print(f"sent {kind} seq={seq}")


if __name__ == "__main__":
    main()
