"""RevBank over ssh: price lookup, payment, undo and the list of user names.

The bank host's login shell is RevBank itself (bank.bitlair.nl, or the dev
container in dev/revbank), so

    ssh bank@host -- 'barcode'            -> shows the price, then aborts
    ssh bank@host -- 'barcode; username'  -> pays
    ssh bank@host -- 'undo 12'            -> refunds transaction 12

RevBank always exits 0, so results are read from its text output.

There is no plain list of users. RevBank's tab completion only lists names for
a non-empty prefix, and the "give" command's "Beneficiary" prompt completes
user names only. So an interactive session (ssh -tt) types "give", then for
each starting character asks readline for the possible completions (Esc ?),
and aborts at the end. Nothing is booked.
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import pty
import re
import select
import string
import struct
import subprocess
import termios
import time
from pathlib import Path

log = logging.getLogger("snoep.revbank")

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x07|\r")
# What may go into a RevBank command line. No whitespace, ';' or quotes, so a
# value can never become a second command.
SAFE_WORD = re.compile(r"^[^\s;'\"\\]{1,200}$")
PREFIXES = string.ascii_lowercase + string.digits + "_-.@!"
USERS_MAX_AGE_S = 10 * 60


class RevBankError(Exception):
    """RevBank refused, or could not be reached. The message is for people."""

    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind   # error | unknown_product | unknown_user | no_money | unreachable


def clean(text: str) -> str:
    return ANSI.sub("", text)


def check_word(value: str, what: str) -> str:
    value = value.strip()
    if not SAFE_WORD.match(value):
        raise RevBankError(f"Ongeldige {what}", "error")
    return value


def parse_lookup(text: str) -> dict:
    """'Pending: / 1.65 Product / Enter username[/'cash'] to pay 1.65 ...'"""
    t = clean(text)
    if "No such product, user, or command" in t:
        raise RevBankError("Barcode onbekend in RevBank", "unknown_product")
    m = re.search(r"to pay ([0-9]+\.[0-9]{2})", t)
    if not m:
        raise RevBankError("Onverwacht antwoord van RevBank", "error")
    cents = round(float(m.group(1)) * 100)
    name = ""
    pending = t.split("Pending:", 1)[1] if "Pending:" in t else ""
    for line in pending.splitlines():
        m2 = re.match(r"^\s*(?:\d+x\s+)?[0-9]+\.[0-9]{2}\s+(.+?)\s*$", line)
        if m2:
            name = m2.group(1)
            break
    return {"price": cents, "name": name}


def parse_payment(text: str, barcode: str = "", user: str = "") -> dict:
    t = clean(text)
    m = re.search(r"Transaction ID: (\S+)", t)
    if m:
        bal = re.search(r"New balance for (\S+): .*= ([+-]?[0-9]+\.[0-9]{2})", t)
        return {"transaction_id": m.group(1),
                "account": bal.group(1) if bal else None,
                "balance": bal.group(2) if bal else None}
    if "Not possible" in t:
        raise RevBankError("Te weinig saldo voor deze aankoop", "no_money")
    m = re.search(r"^(\S+): No such product, user, or command", t, re.M)
    if m:
        word = m.group(1)
        if word.lower() == user.lower():
            raise RevBankError(f"Gebruiker {word} bestaat niet in RevBank", "unknown_user")
        if word == barcode:
            raise RevBankError("Dit product is onbekend in RevBank", "unknown_product")
        raise RevBankError(f"{word} is onbekend in RevBank", "error")
    raise RevBankError("RevBank heeft de betaling niet afgerond", "error")


def parse_completions(text: str) -> list[str]:
    """Words readline listed for one prefix (Esc ? output)."""
    t = clean(text)
    t = re.sub(r"Display all \d+ possibilities\? \(y or n\)\s*y?", "", t)
    t = t.replace("--More--", "")
    lines = t.split("\n")[1:]                  # first line echoes the prefix
    body = "\n".join(lines).rsplit("Beneficiary:", 1)[0]
    return [w for w in body.split() if w != "abort"]


class RevBank:
    def __init__(self, target: str, port: int, key: str, known_hosts: Path, timeout: float = 25):
        self.target = target
        self.port = port
        self.key = key
        self.known_hosts = known_hosts
        self.timeout = timeout
        self._users: list[str] = []
        self._users_at = 0.0
        self._users_lock = asyncio.Lock()

    def _ssh(self, tty: bool = False) -> list[str]:
        args = ["ssh", "-p", str(self.port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={self.known_hosts}",
                "-o", "LogLevel=ERROR", "-o", "ServerAliveInterval=5"]
        if self.key:
            args += ["-i", self.key, "-o", "IdentitiesOnly=yes"]
        if tty:
            args.append("-tt")
        return args + [self.target]

    async def run(self, command: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self._ssh(), "--", command,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise RevBankError("RevBank reageert niet", "unreachable") from None
        text = out.decode("utf-8", "replace")
        if proc.returncode == 255:   # ssh itself failed
            log.warning("ssh to %s failed: %s", self.target, clean(text).strip())
            raise RevBankError("RevBank is niet bereikbaar", "unreachable")
        return text

    # -- prices --
    async def lookup(self, barcode: str) -> dict:
        barcode = check_word(barcode, "barcode")
        return parse_lookup(await self.run(barcode))

    # -- paying --
    async def pay(self, barcode: str, user: str) -> dict:
        barcode = check_word(barcode, "barcode")
        user = check_word(user, "gebruikersnaam")
        text = await self.run(f"{barcode}; {user}")
        result = parse_payment(text, barcode, user)
        log.info("RevBank: %s paid %s, transaction %s", user, barcode, result["transaction_id"])
        return result

    async def undo(self, transaction_id: str) -> str:
        tid = check_word(transaction_id, "transactie")
        t = clean(await self.run(f"undo {tid}"))
        m = re.search(r"Transaction ID: (\S+)", t)
        if not m or f"Undo {tid}" not in t:
            raise RevBankError(f"Terugdraaien van transactie {tid} lukte niet", "error")
        log.info("RevBank: undid transaction %s (undo transaction %s)", tid, m.group(1))
        return m.group(1)

    # -- user names (tab completion) --
    async def users(self, refresh: bool = False) -> list[str]:
        async with self._users_lock:
            if refresh or not self._users or time.time() - self._users_at > USERS_MAX_AGE_S:
                loop = asyncio.get_running_loop()
                try:
                    names = await loop.run_in_executor(None, self._fetch_users)
                except Exception as e:
                    log.warning("Could not read RevBank users: %s", e)
                    if not self._users:
                        raise RevBankError("Gebruikers ophalen uit RevBank lukte niet", "unreachable") from None
                else:
                    self._users, self._users_at = names, time.time()
                    log.info("RevBank: %d user names", len(names))
            return self._users

    def _fetch_users(self) -> list[str]:
        master, slave = pty.openpty()
        # A tall window, so readline never pages the list with --More--.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 4000, 250, 0, 0))
        proc = subprocess.Popen(self._ssh(tty=True), stdin=slave, stdout=slave, stderr=slave,
                                start_new_session=True, close_fds=True)
        os.close(slave)
        buf = b""

        def read_until(pattern: bytes, timeout: float) -> bool:
            nonlocal buf
            end = time.time() + timeout
            while time.time() < end:
                r, _, _ = select.select([master], [], [], 0.05)
                if r:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        return False
                    if not chunk:
                        return False
                    buf += chunk
                    if b"--More--" in buf[-200:]:
                        os.write(master, b" ")
                if re.search(pattern, buf):
                    return True
            return False

        try:
            if not read_until(rb">(?:\x1b\[0m)? $", 15):
                raise RuntimeError("no RevBank prompt: " + clean(buf.decode("utf-8", "replace"))[-200:])
            buf = b""
            os.write(master, b"give\r")
            if not read_until(rb"Beneficiary: $", 10):
                raise RuntimeError("no Beneficiary prompt")
            names: dict[str, str] = {}
            for prefix in PREFIXES:
                buf = b""
                os.write(master, prefix.encode() + b"\x1b?")     # readline: possible-completions
                read_until(rb"Beneficiary: \S*$|\x07|y or n", 3)
                if b"y or n" in buf:
                    os.write(master, b"y")
                    read_until(rb"Beneficiary: \S*$", 10)
                for w in parse_completions(buf.decode("utf-8", "replace")):
                    names.setdefault(w.lower(), w)
                os.write(master, b"\x15")                        # Ctrl-U: clear the line
            os.write(master, b"abort\r")
            read_until(rb">(?:\x1b\[0m)? $", 5)
            return sorted(names.values(), key=str.lower)
        finally:
            try:
                os.close(master)
            except OSError:
                pass
            proc.kill()
            proc.wait(timeout=5)
