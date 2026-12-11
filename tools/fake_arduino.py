#!/usr/bin/env python3
"""Pretend to be the keypad Arduino on a pseudo-terminal, for testing without hardware.

    python3 tools/fake_arduino.py
    # prints e.g. "Fake Arduino on /dev/ttys012"
    SNOEP_SERIAL=/dev/ttys012 python3 server/app.py

Prints the same text with the same timing as the real sketch (iButton + automatic
power relay version). --no-power behaves like older firmware without the power relay.
Power timing (seconds) can be shortened for testing:
    FAKE_BOOT_S=1 FAKE_COOLDOWN_S=10 python3 tools/fake_arduino.py
Simulate the iButton reader with signals:
    kill -USR1 <pid>    # an iButton is touched (3 fake keys, in turn)
    kill -USR2 <pid>    # a bad read ("iButton: CRC error (try again)")
"""
import os
import pty
import select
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
    if POWER_SUPPORT:
        out(fd, "Power: automatic. POWER (status) | POWER ON (on for 2 min) | POWER OFF")
        out(fd, "       POWER BOOT (start-up wait) | POWER BOOT <ms> (set, 0-60000)")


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
POWER_SUPPORT = "--no-power" not in sys.argv
boot_ms = int(float(os.environ.get("FAKE_BOOT_S", "5")) * 1000)  # start-up wait, set with POWER BOOT <ms>
COOLDOWN_S = float(os.environ.get("FAKE_COOLDOWN_S", "120"))  # POWER_COOLDOWN_MS
power_on = False  # off while idle, like the sketch
last_use = 0.0


def power_line():
    if not power_on:
        return "power: off"
    return f"power: on, off in {int(COOLDOWN_S - (time.monotonic() - last_use))} s"


def power_up(fd):
    global power_on, last_use
    last_use = time.monotonic()
    if power_on:
        return
    power_on = True
    out(fd, "power: on")
    time.sleep(boot_ms / 1000)
    last_use = time.monotonic()


def power_down(fd):
    global power_on
    power_on = False
    out(fd, "power: off")


# Three fake keys: family 01 (DS1990A), 6 serial bytes, CRC byte (not a real CRC here).
FAKE_KEYS = ["01 A3 5F 10 00 00 00 7C", "01 22 9B 4E 01 00 00 D1", "01 F0 0D CA 02 00 00 3E"]
_scans = 0


def ibutton_id():
    global _scans
    key = FAKE_KEYS[_scans % len(FAKE_KEYS)]
    _scans += 1
    return key


def main():
    global last_use, boot_ms
    master, slave = pty.openpty()
    tty.setraw(slave)
    print(f"Fake Arduino on {os.ttyname(slave)} (pid {os.getpid()})", flush=True)
    signal.signal(signal.SIGUSR1, lambda *_: out(master, f"iButton: {ibutton_id()}"))
    signal.signal(signal.SIGUSR2, lambda *_: out(master, "iButton: CRC error (try again)"))
    help_text(master)
    if POWER_SUPPORT:
        out(master, power_line())
        out(master, f"power boot: {boot_ms} ms")
    out(master, PROMPT)
    buf = b""
    while True:
        while b"\n" not in buf:
            if POWER_SUPPORT and power_on and time.monotonic() - last_use >= COOLDOWN_S:
                power_down(master)
            if select.select([master], [], [], 0.2)[0]:
                buf += os.read(master, 1024)
        raw, buf = buf.split(b"\n", 1)
        line = raw.decode(errors="replace").upper().strip()
        if not line:
            continue  # like the sketch: no new prompt for an empty line
        if line in ("HELP", "?"):
            help_text(master)
        elif POWER_SUPPORT and line == "POWER BOOT":
            out(master, f"power boot: {boot_ms} ms")
        elif POWER_SUPPORT and line.startswith("POWER BOOT "):
            arg = line[11:]
            if arg.isdigit() and len(arg) <= 5 and int(arg) <= 60000:
                boot_ms = int(arg)
                out(master, f"power boot: {boot_ms} ms")
            else:
                out(master, "POWER BOOT needs a number of milliseconds, 0 to 60000.")
        elif POWER_SUPPORT and line == "POWER":
            out(master, power_line())
        elif POWER_SUPPORT and line == "POWER ON":
            power_up(master)
            out(master, power_line())
        elif POWER_SUPPORT and line == "POWER OFF":
            power_down(master) if power_on else out(master, power_line())
        else:
            keys = parse(master, line)
            if keys is not None:
                if POWER_SUPPORT:
                    power_up(master)
                out(master, f"> {line}")
                for k in keys:
                    out(master, f"  press {k}  ({KOHM[k]}k)")
                    time.sleep(0.54)
                last_use = time.monotonic()
                out(master, "done, back to standby (63k)")
        out(master, PROMPT)


if __name__ == "__main__":
    main()
