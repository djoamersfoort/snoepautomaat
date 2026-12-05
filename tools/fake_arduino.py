#!/usr/bin/env python3
"""Pretend to be the keypad Arduino on a pseudo-terminal, for testing without hardware.

    python3 tools/fake_arduino.py
    # prints e.g. "Fake Arduino on /dev/ttys012"
    SNOEP_SERIAL=/dev/ttys012 python3 server/app.py

Prints the same text with the same timing as the real sketch (iButton version).
Simulate the iButton reader with signals:
    kill -USR1 <pid>    # an iButton is touched (3 fake keys, in turn)
    kill -USR2 <pid>    # a bad read ("iButton: CRC error (try again)")
"""
import os
import pty
import signal
import sys
import time
import tty

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))
from app import ALIASES, LETTERS  # noqa: E402

KOHM = {c: (i + 1) * 3 for i, c in enumerate(LETTERS)}
KOHM.update({str(d): 30 + 3 * d for d in range(1, 10)})
KOHM["10"] = 60


def out(fd, text=""):
    os.write(fd, (text + "\r\n").encode())


def help_text(fd):
    out(fd, "Keys: A B C D E F G H J K, 1-9, 10")
    out(fd, "Words: UP DOWN INSERT DELETE DOW STEP1 STEP2 CLEAR SERVICE 2ND")
    out(fd, "Examples:  A  |  10 125  |  2ND 11C")


def parse(fd, line):
    keys = []
    for tok in line.replace(",", " ").split():
        s = ALIASES.get(tok, tok)
        i = 0
        while i < len(s):
            c = s[i]
            if c in LETTERS:
                keys.append(c)
            elif c == "1" and s[i + 1:i + 2] == "0":
                keys.append("10"); i += 1
            elif "1" <= c <= "9":
                keys.append(c)
            else:
                out(fd, f"Unknown key '{c}' - nothing sent.")
                return None
            if len(keys) > 32:
                out(fd, "Too many keys in one line.")
                return None
            i += 1
    return keys


PROMPT = "Send keys (or touch an iButton):"


# Three fake keys: family 01 (DS1990A), 6 serial bytes, CRC byte (not a real CRC here).
FAKE_KEYS = ["01 A3 5F 10 00 00 00 7C", "01 22 9B 4E 01 00 00 D1", "01 F0 0D CA 02 00 00 3E"]
_scans = 0


def ibutton_id():
    global _scans
    key = FAKE_KEYS[_scans % len(FAKE_KEYS)]
    _scans += 1
    return key


def main():
    master, slave = pty.openpty()
    tty.setraw(slave)
    print(f"Fake Arduino on {os.ttyname(slave)} (pid {os.getpid()})", flush=True)
    signal.signal(signal.SIGUSR1, lambda *_: out(master, f"iButton: {ibutton_id()}"))
    signal.signal(signal.SIGUSR2, lambda *_: out(master, "iButton: CRC error (try again)"))
    help_text(master)
    out(master, PROMPT)
    buf = b""
    while True:
        while b"\n" not in buf:
            buf += os.read(master, 1024)
        raw, buf = buf.split(b"\n", 1)
        line = raw.decode(errors="replace").upper().strip()
        if not line:
            continue  # like the sketch: no new prompt for an empty line
        if line in ("HELP", "?"):
            help_text(master)
        else:
            keys = parse(master, line)
            if keys is not None:
                out(master, f"> {line}")
                for k in keys:
                    out(master, f"  press {k}  ({KOHM[k]}k)")
                    time.sleep(0.54)
                out(master, "done, back to standby (63k)")
        out(master, PROMPT)


if __name__ == "__main__":
    main()
