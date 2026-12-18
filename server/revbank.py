"""RevBank over ssh: price lookup, payment, undo and the list of user names.

The bank host's login shell is RevBank itself (bank.bitlair.nl, or the dev
container in dev/revbank), so

    ssh bank@host -- 'barcode'            -> shows the price, then aborts
    ssh bank@host -- 'barcode; username'  -> pays
    ssh bank@host -- 'undo 12'            -> refunds transaction 12

RevBank always exits 0, so results are read from its text output.

There is no plain list of users. RevBank's tab completion only lists names for
a non-empty prefix, and some prompts complete user names only: "log" asks for a
"Username" (core users plugin, always there), "give" for a "Beneficiary". So an
interactive session (ssh -tt) types one of those, then for each starting
character asks readline for the possible completions (Esc ?), and aborts at the
end. Nothing is booked.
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
# Characters tried after a prefix that has too many matches to be listed.
NARROW = string.ascii_lowercase + string.digits + "_-.@!+#~$%&*"
# bank.bitlair.nl doesn't list long completion lists, it says
# "(51 candidates; type more to narrow the list)".
CANDIDATES = re.compile(r"\((\d+) candidates; type more[^)]*\)")
MAX_QUERIES = 4000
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


# Commands whose prompt completes user names only: (command, prompt label).
NAME_PROMPTS = (("log", "Username"), ("give", "Beneficiary"))


def parse_completions(text: str, label: str = "Beneficiary") -> list[str]:
    """Words readline listed for one prefix (Esc ? output)."""
    t = clean(text)
    t = CANDIDATES.sub("", t)
    t = re.sub(r"Display all \d+ possibilities\? \(y or n\)\s*y?", "", t)
    t = t.replace("--More--", "")
    lines = t.split("\n")[1:]                  # first line echoes the prefix
    body = "\n".join(lines).rsplit(label, 1)[0]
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
        """The cached names. When they are old, the kiosk gets them straight away and a
        fresh list is fetched in the background (that can take a while)."""
        if self._users and not refresh:
            if time.time() - self._users_at > USERS_MAX_AGE_S and not self._users_lock.locked():
                asyncio.ensure_future(self.users(refresh=True))
            return self._users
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

    def _fetch_users(self, debug: bool = False) -> list[str]:
        master, slave = pty.openpty()
        # A tall window, so readline never pages the list with --More--.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 4000, 250, 0, 0))
        # A service has no TERM; without one the remote readline may not list completions.
        env = {**os.environ, "TERM": os.environ.get("TERM") or "xterm"}
        proc = subprocess.Popen(self._ssh(tty=True), stdin=slave, stdout=slave, stderr=slave,
                                start_new_session=True, close_fds=True, env=env)
        os.close(slave)
        transcript = bytearray()

        def read(until: bytes | None = None, timeout: float = 5, quiet: float | None = None) -> bytes:
            """New output until `until` matches it, or nothing new arrived for `quiet` s."""
            buf = b""
            end = last = time.time()
            end += timeout
            while time.time() < end:
                r, _, _ = select.select([master], [], [], 0.05)
                if r:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    transcript.extend(chunk)
                    last = time.time()
                    if b"--More--" in chunk:
                        os.write(master, b" ")
                if until is not None and re.search(until, buf):
                    break
                if quiet is not None and buf and time.time() - last > quiet:
                    break
            return buf

        def tail() -> str:
            return clean(transcript.decode("utf-8", "replace"))[-400:].strip()

        try:
            read(quiet=1.5, timeout=20)                       # welcome text and first prompt
            label = None
            for command, candidate in NAME_PROMPTS:
                os.write(master, command.encode() + b"\r")
                out = read(until=candidate.encode() + rb"[^\n]*: ?$", timeout=8)
                if re.search(candidate.encode() + rb"[^\n]*: ?$", out):
                    label = candidate
                    break
                os.write(master, b"\x15abort\r")               # not here: back to the main prompt
                read(quiet=0.7, timeout=4)
            if label is None:
                raise RuntimeError("no prompt that completes user names ('log', 'give'). RevBank said: " + tail())
            # A list or a count always ends with a new line and the prompt again.
            prompt = rb"\n[^\n]*" + label.encode() + rb"[^\n]*: \S*$"
            names: dict[str, str] = {}
            counts: dict[str, int] = {}       # prefix -> RevBank's count, when it wouldn't list
            queue = list(PREFIXES)
            queries = 0
            while queue:
                prefix = queue.pop(0)
                queries += 1
                if queries > MAX_QUERIES:
                    raise RuntimeError(f"gave up after {MAX_QUERIES} completion queries")
                os.write(master, prefix.encode() + b"\x1b?")     # readline: possible-completions
                out = read(until=prompt + rb"|\x07|y or n", timeout=4)
                if b"y or n" in out:
                    os.write(master, b"y")
                    out += read(until=prompt, timeout=10)
                text = out.decode("utf-8", "replace")
                m = CANDIDATES.search(clean(text))
                if m:
                    # Too many to list: try one character more (depth first).
                    counts[prefix] = int(m.group(1))
                    queue[0:0] = [prefix + c for c in NARROW]
                else:
                    for w in parse_completions(text, label):
                        names.setdefault(w.lower(), w)
                os.write(master, b"\x15")   # Ctrl-U: clear the line (its redraw lands on the next echo line)
            # Check against RevBank's own counts. A shortfall means names with
            # characters we don't try, or a name that is itself such a prefix.
            for prefix, n in counts.items():
                found = sum(1 for k in names if k.startswith(prefix))
                if found < n:
                    log.warning("RevBank users: %d of %d names starting with %r found", found, n, prefix)
            log.info("RevBank users: %d names, %d completion queries", len(names), queries)
            os.write(master, b"abort\r")
            read(quiet=0.5, timeout=3)
            if debug:
                print(clean(transcript.decode("utf-8", "replace")))
            if not names:
                raise RuntimeError(f"the '{label}' prompt listed no names. RevBank said: " + tail())
            return sorted(names.values(), key=str.lower)
        except OSError as e:   # the session ended (ssh failed, or RevBank closed it)
            raise RuntimeError(f"the ssh session ended ({e}). Output: " + (tail() or "none")) from None
        finally:
            try:
                os.close(master)
            except OSError:
                pass
            proc.kill()
            proc.wait(timeout=5)
