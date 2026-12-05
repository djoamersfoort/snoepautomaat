#!/usr/bin/env python3
"""Pretend to be the keypad Arduino on a pseudo-terminal, for testing without hardware.

    python3 tools/fake_arduino.py
    # prints e.g. "Fake Arduino on /dev/ttys012"
    SNOEP_SERIAL=/dev/ttys012 python3 server/app.py

Prints the same text with the same timing as the real sketch.
"""
import os
import pty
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


def main():
    master, slave = pty.openpty()
    tty.setraw(slave)
    print(f"Fake Arduino on {os.ttyname(slave)}", flush=True)
    help_text(master)
    buf = b""
    while True:
        out(master, "Send keys:")
        while b"\n" not in buf:
            buf += os.read(master, 1024)
        raw, buf = buf.split(b"\n", 1)
        line = raw.decode(errors="replace").upper().strip()
        if not line:
            continue
        if line in ("HELP", "?"):
            help_text(master)
            continue
        keys = parse(master, line)
        if keys is None:
            continue
        out(master, f"> {line}")
        for k in keys:
            out(master, f"  press {k}  ({KOHM[k]}k)")
            time.sleep(0.54)
        out(master, "done, back to standby (63k)")


if __name__ == "__main__":
    main()
