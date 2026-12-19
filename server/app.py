#!/usr/bin/env python3
"""Snoepautomaat web interface.

Bridges a browser UI to the Arduino AP 110 keypad emulator over USB serial.

  kiosk screen  --port 8080-->  this server  --serial 115200-->  Arduino
  admin portal  --port 80---->  (login)

One process serves both ports because only one program can hold the serial
port open.

  Kiosk (8080): slot grid. Customers can only select a slot that has a product.
  Admin (80):   product management (name, price, picture per slot), raw keypad
                and serial log. Protected with a username and password.

The Arduino prints "Send keys:" whenever it is waiting for input. We send one
line at a time and treat the next "Send keys:" as "finished", so commands are
never interleaved.

Settings (command line flag or environment variable):
  --host        SNOEP_HOST        kiosk bind address, default 127.0.0.1
  --port        SNOEP_PORT        kiosk port, default 8080
  --admin-host  SNOEP_ADMIN_HOST  admin bind address, default 0.0.0.0
  --admin-port  SNOEP_ADMIN_PORT  admin port, default 80 (0 = off)
  --serial      SNOEP_SERIAL      default "auto" (first /dev/serial/by-id/*, ttyACM*, ttyUSB*)
  --baud        SNOEP_BAUD        default 115200
  --data        SNOEP_DATA        products, pictures and login, default ./data
  --mqtt        SNOEP_MQTT        MQTT broker for the space state, default mqtt.bitlair.nl ("" = off)
  --revbank     SNOEP_REVBANK     RevBank over ssh for prices and payment, e.g. bank@bank.bitlair.nl ("" = off)
  --revbank-port SNOEP_REVBANK_PORT  ssh port, default 22
  --revbank-key SNOEP_REVBANK_KEY   ssh private key, default: the service user's ~/.ssh keys

Theme: blue DJO theme while the DJO space state is open, orange Bitlair theme
otherwise. Can be forced in the admin portal (Scherm), where the kiosk's left
padding is also set.

Set the admin login with:  app.py set-password
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import glob
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections import deque
from pathlib import Path

import serial
from aiohttp import WSMsgType, web

import barcodes
import ibutton_ldap
from ibutton_ldap import IButtonDirectory, LdapError, Pairings, SHARED_ACCOUNTS
from revbank import RevBank, RevBankError, SAFE_WORD

try:
    from PIL import Image, ImageOps
except ImportError:  # pictures are then stored as uploaded
    Image = None

try:
    import paho.mqtt.client as mqtt
except ImportError:  # no space state; theme stays as set in the admin portal
    mqtt = None

log = logging.getLogger("snoep")

STATIC_DIR = Path(__file__).resolve().parent / "static"

# ---- protocol, mirrors the Arduino sketch -----------------------------------
LETTERS = "ABCDEFGHJK"  # no I
ALIASES = {
    "UP": "A", "DOWN": "B", "INSERT": "C", "DELETE": "D", "DOW": "F",
    "STEP1": "G", "STEP2": "H", "CLEAR": "J", "SERVICE": "K", "2ND": "10",
}
MAX_KEYS = 32
# Old sketch: "Send keys:"   iButton sketch: "Send keys (or touch an iButton):"
PROMPT_PREFIX = "Send keys"
# Power relay on D13: "power: on", "power: off", "power: on, off in 95 s"
POWER_RE = re.compile(r"^power:\s*(on|off)\b", re.IGNORECASE)
# The Arduino switches the machine on for a command and waits for it to start up.
# That wait is set in the admin portal and sent to the Arduino ("POWER BOOT <ms>").
POWER_BOOT_RE = re.compile(r"^power boot:\s*(\d+)\s*ms", re.IGNORECASE)
POWER_BOOT_DEFAULT_MS = 5000
POWER_BOOT_MAX_MS = 60000
IBUTTON_RE = re.compile(r"^iButton:\s*((?:[0-9A-Fa-f]{2}\s*){8})$")
SECONDS_PER_KEY = 0.2 + 0.3 + 0.04  # PRESS_MS + GAP_MS + 2 * SETTLE_MS
RESET_GRACE_S = 4.0  # Arduino resets when the port opens; wait this long at most for the prompt
MAX_QUEUE = 5

# ---- machine layout -----------------------------------------------------------
ROWS = [
    ("A", (1, 3, 5, 7)),
    ("B", (1, 3, 5, 7)),
    ("C", (1, 3, 5, 7)),
    ("D", tuple(range(1, 9))),
    ("E", tuple(range(1, 9))),
    ("F", (1, 3, 5, 7)),
]
SLOT_CODES = [f"{r}{n}" for r, nums in ROWS for n in nums]

IMAGE_MAX_PX = 800
UPLOAD_MAX_BYTES = 15 * 1024 * 1024
SESSION_S = 12 * 3600
COOKIE = "snoep_session"

# Space state from Bitlair's MQTT broker -> kiosk theme.
MQTT_TOPICS = {"bitlair/state": "bitlair", "bitlair/state/djo": "djo"}
THEMES = ("djo", "bitlair")
THEME_SETTINGS = ("auto",) + THEMES
MAX_PADDING = 2000
SLOT_MIN_RANGE = (40, 800)


def parse_keys(token: str) -> list[str]:
    keys, i = [], 0
    while i < len(token):
        c = token[i]
        if c in LETTERS:
            keys.append(c)
        elif c == "1" and token[i + 1:i + 2] == "0":
            keys.append("10")
            i += 1
        elif "1" <= c <= "9":
            keys.append(c)
        else:
            raise ValueError(f"Unknown key '{c}'")
        i += 1
    return keys


def parse_line(line: str) -> tuple[str, list[str]]:
    """Validate a command. Returns (normalised line, list of key presses)."""
    tokens = line.upper().replace(",", " ").split()
    keys: list[str] = []
    for tok in tokens:
        keys += parse_keys(ALIASES.get(tok, tok))
    if not keys:
        raise ValueError("No keys given")
    if len(keys) > MAX_KEYS:
        raise ValueError(f"Too many keys ({len(keys)}, max {MAX_KEYS})")
    return " ".join(tokens), keys


class CommandError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---- serial side --------------------------------------------------------------
class Machine:
    def __init__(self, port_setting: str, baud: int):
        self.port_setting = port_setting
        self.baud = baud
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ser: serial.Serial | None = None
        self.port: str | None = None
        self.connected = False
        self.ready = False
        self.busy = False
        self.queued = 0
        self.current: str | None = None
        self.power: bool | None = None  # machine power relay (automatic); None = unknown / old firmware
        self.power_boot_ms: int | None = None      # start-up wait the Arduino reports
        self.power_boot_wanted: int | None = None  # start-up wait set in the admin portal
        self._waking = False
        self.lock = asyncio.Lock()
        self.waiter: tuple[asyncio.Future, list[str]] | None = None
        self.history: deque[dict] = deque(maxlen=400)
        self.sockets: dict[web.WebSocketResponse, bool] = {}  # ws -> is admin
        self.ibuttons: IButtons | None = None  # numbers per iButton, set in serve()
        self.on_ibutton_scan = None              # Shop: pay with an iButton
        self._stop = threading.Event()

    # -- lifecycle --
    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        threading.Thread(target=self._run, name="serial", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def state(self) -> dict:
        return {
            "type": "state", "connected": self.connected, "ready": self.ready,
            "busy": self.busy, "queued": self.queued, "current": self.current,
            "port": self.port, "power": self.power, "power_boot_ms": self.power_boot_ms,
        }

    # -- reader thread --
    def _find_port(self) -> str | None:
        if self.port_setting != "auto":
            return self.port_setting if os.path.exists(self.port_setting) else None
        candidates = (sorted(glob.glob("/dev/serial/by-id/*"))
                      or sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*")))
        return candidates[0] if candidates else None

    def _call(self, fn, *args) -> None:
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(fn, *args)

    def _run(self) -> None:
        last_error = None
        while not self._stop.is_set():
            port = self._find_port()
            if not port:
                if last_error != "noport":
                    log.warning("No serial port found (%s), waiting...", self.port_setting)
                    self._call(self._event, "sys", "No Arduino found, waiting for USB device...")
                    last_error = "noport"
                time.sleep(2)
                continue
            try:
                # write_timeout: a hung device must never block the server
                ser = serial.Serial(port, self.baud, timeout=0.3, write_timeout=2)
            except (serial.SerialException, OSError) as e:
                if last_error != str(e):
                    log.warning("Cannot open %s: %s", port, e)
                    self._call(self._event, "sys", f"Cannot open {port}: {e}")
                    last_error = str(e)
                time.sleep(2)
                continue

            last_error = None
            log.info("Opened %s", port)
            self.ser = ser
            self._call(self._set_state, dict(connected=True, ready=False, port=port))
            self._call(self._event, "sys", f"Connected to {port}")
            opened = time.monotonic()
            buf = b""
            try:
                while not self._stop.is_set():
                    buf += ser.readline()
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        self._call(self._on_line, raw.decode("utf-8", "replace").rstrip("\r"))
                    if not self.ready and time.monotonic() - opened > RESET_GRACE_S:
                        # Boards that do not reset on open already printed their prompt.
                        self._call(self._set_state, dict(ready=True))
            except (serial.SerialException, OSError) as e:
                log.warning("Serial error on %s: %s", port, e)
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
                self.ser = None
                self._call(self._on_disconnect, port)

    # -- event loop side --
    def _set_state(self, changes: dict) -> None:
        was_ready = self.ready
        for k, v in changes.items():
            setattr(self, k, v)
        self.broadcast(self.state())
        if self.ready and not was_ready:
            if self.power is None or self.power_boot_ms is None:
                # Boards that reset print "power: ..." at boot; ask the others.
                asyncio.ensure_future(self._query_power())  # also syncs the start-up wait
            else:
                asyncio.ensure_future(self.sync_power_boot())

    def _event(self, kind: str, text: str) -> None:
        ev = {"type": "line", "kind": kind, "text": text, "t": time.time()}
        self.history.append(ev)
        self.broadcast(ev, admin_only=True)

    def _on_line(self, text: str) -> None:
        stripped = text.strip()
        if stripped.startswith(PROMPT_PREFIX) and stripped.endswith(":"):
            if not self.ready:
                self._set_state(dict(ready=True))
            if self.waiter and not self.waiter[0].done():
                self.waiter[0].set_result(None)
            return  # the prompt is noise in the log
        if stripped.startswith("iButton:"):
            # Can arrive at any time, also between sending a command and its answer,
            # so it never counts as command output.
            self._event("rx", text)
            self._on_ibutton(stripped)
            return
        m = POWER_BOOT_RE.match(stripped)
        if m and int(m.group(1)) != self.power_boot_ms:
            self._set_state(dict(power_boot_ms=int(m.group(1))))
        m = POWER_RE.match(stripped)
        if m:
            on = m.group(1).lower() == "on"
            if on != self.power:
                log.info("Machine power %s", "on" if on else "off")
                self._set_state(dict(power=on))
        if self.waiter:
            self.waiter[1].append(text)
        self._event("rx", text)

    def _on_ibutton(self, line: str) -> None:
        m = IBUTTON_RE.match(line)
        if m:
            ib_id = " ".join(re.findall(r"[0-9A-Fa-f]{2}", m.group(1))).upper()
            ev = {"type": "ibutton", "ok": True, "id": ib_id, "t": time.time()}
            if self.ibuttons:
                ev.update(self.ibuttons.identify(ib_id))
            log.info("iButton scanned: #%s %s%s", ev.get("number", "?"), ib_id,
                     " (new)" if ev.get("new") else "")
        else:  # "iButton: CRC error (try again)" or anything unexpected
            log.info("iButton read error: %s", line)
            ev = {"type": "ibutton", "ok": False, "error": line.split(":", 1)[1].strip(), "t": time.time()}
        # Kiosk only gets the number, not the raw id: that is a personal key.
        self.broadcast(ev, admin_only=True)
        self.broadcast({k: v for k, v in ev.items() if k != "id"}, kiosk_only=True)
        if ev["ok"] and self.on_ibutton_scan:
            self.on_ibutton_scan(ev["id"])

    def _on_disconnect(self, port: str) -> None:
        self._set_state(dict(connected=False, ready=False, power=None, power_boot_ms=None))
        self._event("sys", f"Disconnected from {port}")
        if self.waiter and not self.waiter[0].done():
            self.waiter[0].set_exception(CommandError("Arduino disconnected", 503))

    def broadcast(self, msg: dict, admin_only: bool = False, kiosk_only: bool = False) -> None:
        for ws, is_admin in list(self.sockets.items()):
            if (is_admin and not kiosk_only) or (not is_admin and not admin_only):
                asyncio.ensure_future(self._safe_send(ws, msg))

    async def _safe_send(self, ws: web.WebSocketResponse, msg: dict) -> None:
        try:
            await ws.send_json(msg)
        except Exception:
            self.sockets.pop(ws, None)

    # -- commands --
    async def _exchange(self, line: str, n_keys: int = 0) -> list[str]:
        """Send one line, wait for the next prompt, return what the Arduino printed."""
        if self.queued >= MAX_QUEUE:
            raise CommandError("Too many commands queued, wait a moment", 429)
        self._set_state(dict(queued=self.queued + 1))
        waiting = True
        try:
            async with self.lock:
                waiting = False
                self.queued -= 1
                if not (self.connected and self.ready and self.ser):
                    self.broadcast(self.state())
                    raise CommandError("Arduino not connected", 503)
                fut = self.loop.create_future()
                lines: list[str] = []
                self.waiter = (fut, lines)
                self._set_state(dict(busy=True, current=line))
                self._event("tx", line)
                try:
                    # In a thread: a write must never block the event loop. No flush():
                    # tcdrain() waits forever when the device stops reading.
                    await self.loop.run_in_executor(None, self.ser.write, (line + "\n").encode())
                    await asyncio.wait_for(fut, 8 + self._boot_wait_s() + n_keys * SECONDS_PER_KEY * 1.5)
                except asyncio.TimeoutError:
                    self._event("sys", "Timeout waiting for the Arduino")
                    raise CommandError("Timeout waiting for the Arduino", 504) from None
                except (serial.SerialException, OSError) as e:
                    raise CommandError(f"Serial write failed: {e}", 503) from None
                finally:
                    self.waiter = None
                    self._set_state(dict(busy=False, current=None))
                return lines
        finally:
            if waiting:  # cancelled (client went away) before reaching the Arduino
                self._set_state(dict(queued=self.queued - 1))

    async def send(self, raw: str) -> dict:
        """Press keys."""
        try:
            line, keys = parse_line(raw)
        except ValueError as e:
            raise CommandError(str(e)) from None
        lines = await self._exchange(line, len(keys))
        if not any(l.startswith("done") for l in lines):
            msg = next((l for l in lines if l.strip()), "Arduino rejected the command")
            raise CommandError(msg.strip(), 422)
        return {"ok": True, "line": line, "keys": keys, "output": lines}

    async def set_power(self, on: bool) -> dict:
        """Force the machine on (for the usual 2-minute cooldown) or off now."""
        lines = await self._exchange("POWER ON" if on else "POWER OFF")
        if self.power is not on:
            if any(l.startswith("Unknown key") for l in lines):
                raise CommandError("The Arduino firmware has no power relay support (update the sketch)", 501)
            raise CommandError(next((l.strip() for l in lines if l.strip()), "No answer from the Arduino"), 422)
        return {"ok": True, "power": on}

    def abort_pending(self) -> None:
        """Cancel a command the Arduino may still carry out (after a timeout): close
        the port. The reader thread reopens it, and boards with auto-reset (Uno,
        Nano/FTDI) restart on open, which drops anything still in their input."""
        ser = self.ser
        if ser is not None:
            log.warning("Resetting the Arduino connection to cancel a pending command")
            self._event("sys", "Verbinding met de Arduino opnieuw opgezet om de opdracht te annuleren")
            try:
                ser.close()
            except Exception:
                pass

    def wake(self) -> str:
        """Switch the machine on early (kiosk: a product was tapped), so it has started up
        by the time the customer confirms. Also restarts the 2-minute cooldown.
        Returns at once; the start-up runs in the background."""
        if not (self.connected and self.ready) or self.power is None:
            return "not available"      # not connected, or firmware without power relay
        if self.busy or self.queued:
            return "busy"               # a command is already on its way (and powers it on)
        if self._waking:
            return "already waking"

        async def run() -> None:
            self._waking = True
            try:
                await self.set_power(True)
            except CommandError as e:
                log.info("Wake failed: %s", e)
            finally:
                self._waking = False

        asyncio.ensure_future(run())
        return "waking"

    def _boot_wait_s(self) -> float:
        # A command may first wait for the machine to start up.
        known = [v for v in (self.power_boot_ms, self.power_boot_wanted) if v is not None]
        return (max(known) if known else POWER_BOOT_MAX_MS) / 1000

    async def _query_power(self) -> None:
        try:
            lines = await self._exchange("POWER")
            if self.power is None and any(l.startswith("Unknown key") for l in lines):
                log.info("Firmware without power relay support")
                return
            if self.power_boot_ms is None:  # printed at boot, but we may have missed it
                await self._exchange("POWER BOOT")
        except CommandError as e:
            log.info("Could not ask the power state: %s", e)
            return
        await self.sync_power_boot()

    async def sync_power_boot(self) -> None:
        """Send the start-up wait from the admin portal to the Arduino if it differs."""
        want = self.power_boot_wanted
        if want is None or self.power_boot_ms is None or want == self.power_boot_ms:
            return  # nothing set, firmware without the setting, or already right
        if not (self.connected and self.ready):
            return  # done again when it connects
        try:
            await self._exchange(f"POWER BOOT {want}")
        except CommandError as e:
            log.warning("Could not set the start-up wait on the Arduino: %s", e)
            return
        if self.power_boot_ms == want:
            log.info("Start-up wait set to %d ms", want)
        else:
            log.warning("Arduino did not accept start-up wait %d ms", want)


# ---- iButtons -------------------------------------------------------------------
class IButtons:
    """Gives every iButton a fixed number (#1, #2, ...) in order of first scan.

    Stored in <data>/ibuttons.json so the numbers survive restarts. For testing
    identities; nothing is linked to them yet.
    """

    def __init__(self, data_dir: Path):
        self.path = data_dir / "ibuttons.json"
        self.data = {"next": 1, "keys": {}}
        try:
            self.data.update(json.loads(self.path.read_text()))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.error("Cannot read %s: %s (starting a new list)", self.path, e)

    def identify(self, ib_id: str) -> dict:
        now = time.time()
        key = self.data["keys"].get(ib_id)
        new = key is None
        if new:
            key = {"number": self.data["next"], "first_seen": now, "scans": 0}
            self.data["keys"][ib_id] = key
            self.data["next"] += 1
        key["scans"] += 1
        key["last_seen"] = now
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)
        return {"number": key["number"], "new": new, "scans": key["scans"]}


# ---- products -------------------------------------------------------------------
def process_image(data: bytes) -> tuple[bytes, str]:
    """Shrink a picture for the kiosk. Returns (bytes, extension)."""
    if Image is None:
        for magic, ext in ((b"\xff\xd8", "jpg"), (b"\x89PNG", "png"), (b"GIF8", "gif")):
            if data.startswith(magic):
                return data, ext
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return data, "webp"
        raise ValueError("Not a JPEG, PNG, GIF or WebP picture")
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)  # phone photos
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            # Cut-out pictures: drop the empty transparent border so the product fills its slot.
            img = img.convert("RGBA")
            box = img.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox()
            if box:
                pad = round(max(box[2] - box[0], box[3] - box[1]) * 0.04)
                img = img.crop((max(box[0] - pad, 0), max(box[1] - pad, 0),
                                min(box[2] + pad, img.width), min(box[3] + pad, img.height)))
        img.thumbnail((IMAGE_MAX_PX, IMAGE_MAX_PX))
    except Exception:
        raise ValueError("Could not read this picture") from None
    out = io.BytesIO()
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        img.convert("RGBA").save(out, "PNG", optimize=True)  # keep cut-out backgrounds
        return out.getvalue(), "png"
    img.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue(), "jpg"


class Store:
    """Products per slot, kept in <data>/products.json, pictures in <data>/images/."""

    def __init__(self, data_dir: Path):
        self.revbank = False   # prices from RevBank (set in serve())
        self.ibutton_pay = False  # pay with an iButton (RevBank + LDAP, set in serve())
        self.images = data_dir / "images"
        self.images.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "products.json"
        self.slots: dict[str, dict] = {}
        try:
            self.slots = json.loads(self.path.read_text()).get("slots", {})
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            broken = self.path.with_suffix(f".broken-{int(time.time())}")
            log.error("Cannot read %s (%s), moved it to %s", self.path, e, broken)
            self.path.rename(broken)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"slots": self.slots}, indent=2, ensure_ascii=False))
        tmp.replace(self.path)

    def slot(self, code: str) -> dict:
        p = self.slots.get(code, {})
        name = p.get("name", "")
        soldout = bool(p.get("soldout"))
        barcode = p.get("barcode", "")
        rb = p.get("revbank") or {}
        unavailable = None
        if self.revbank:
            # With RevBank the price always comes from RevBank. Products without a
            # barcode (or one RevBank doesn't know) can't be sold for now.
            price = rb.get("price")
            if name and not soldout:
                if not barcode:
                    unavailable = "Geen barcode"
                elif rb.get("error"):
                    unavailable = rb["error"]
                elif price is None:
                    unavailable = "Prijs wordt opgehaald"
        else:
            price = p.get("price")
        return {
            "code": code, "name": name, "price": price,
            "image": f"/images/{p['image']}" if p.get("image") else None,
            "soldout": soldout, "keys": p.get("keys") or code,
            "custom_keys": bool(p.get("keys")),
            "barcode": barcode, "revbank_name": rb.get("name"), "revbank_checked": rb.get("checked"),
            "unavailable": unavailable,
            "empty": not name or soldout or bool(unavailable),
        }

    def barcodes(self) -> dict[str, str]:
        return {c: p["barcode"] for c, p in self.slots.items() if p.get("barcode")}

    def set_revbank(self, code: str, info: dict) -> None:
        p = self.slots.get(code)
        if p is not None and p.get("barcode"):
            p["revbank"] = info
            self._save()

    def public(self) -> dict:
        return {
            "type": "products", "revbank": self.revbank, "ibutton_pay": self.ibutton_pay,
            "rows": [{"row": r, "slots": [f"{r}{n}" for n in nums]} for r, nums in ROWS],
            "slots": {c: self.slot(c) for c in SLOT_CODES},
        }

    def update(self, code: str, data: dict) -> dict:
        p = dict(self.slots.get(code, {}))
        if "name" in data:
            name = str(data["name"] or "").strip()
            if len(name) > 60:
                raise ValueError("Name is too long (max 60 characters)")
            p["name"] = name
        if "price" in data:
            price = data["price"]
            if price in (None, ""):
                p.pop("price", None)
            else:
                if not isinstance(price, int) or isinstance(price, bool) or not 0 <= price <= 100_000:
                    raise ValueError("Price must be a whole number of cents between 0 and 100000")
                p["price"] = price
        if "soldout" in data:
            p["soldout"] = bool(data["soldout"])
        if "barcode" in data:
            barcode = str(data["barcode"] or "").strip()
            if barcode and not SAFE_WORD.match(barcode):
                raise ValueError("Barcode may not contain spaces, ';' or quotes")
            if barcode != p.get("barcode", ""):
                p.pop("revbank", None)          # price is looked up again
            if barcode:
                p["barcode"] = barcode
            else:
                p.pop("barcode", None)
        if "keys" in data:
            keys = str(data["keys"] or "").strip().upper()
            if keys and keys != code:
                parse_line(keys)  # raises ValueError if invalid
                p["keys"] = keys
            else:
                p.pop("keys", None)
        self.slots[code] = p
        self._save()
        return self.slot(code)

    def _drop_image(self, p: dict) -> None:
        if p.get("image"):
            (self.images / p.pop("image")).unlink(missing_ok=True)

    def set_image(self, code: str, data: bytes) -> dict:
        blob, ext = process_image(data)
        name = f"{code}-{secrets.token_hex(4)}.{ext}"  # new name = no stale browser cache
        (self.images / name).write_bytes(blob)
        p = self.slots.setdefault(code, {})
        self._drop_image(p)
        p["image"] = name
        self._save()
        return self.slot(code)

    def remove_image(self, code: str) -> dict:
        self._drop_image(self.slots.setdefault(code, {}))
        self._save()
        return self.slot(code)

    def clear(self, code: str) -> dict:
        self._drop_image(self.slots.get(code, {}))
        self.slots.pop(code, None)
        self._save()
        return self.slot(code)


# ---- RevBank: prices and paying -----------------------------------------------------
PRICE_REFRESH_S = 15 * 60
IBUTTON_TOKEN_S = 120   # a scan can be used to pay for this long


class Shop:
    """Sells through RevBank: prices come from RevBank, a sale is paid in RevBank
    before the machine presses the keys, and undone when pressing fails."""

    def __init__(self, rb: RevBank | None, store: Store, machine: Machine, data_dir: Path,
                 directory: IButtonDirectory | None = None):
        self.rb = rb
        self.store = store
        self.machine = machine
        self.sales_log = data_dir / "sales.jsonl"
        self.lock = asyncio.Lock()          # one sale at a time
        self.refreshed: float | None = None
        # iButton payments: LDAP gives the RevBank account; shared (DJO) iButtons are
        # paired with a person's own account on their first purchase.
        self.directory = directory
        self.pairings = Pairings(data_dir)
        self.scans: dict[str, dict] = {}    # one-time token -> {"id", "t"}, from a physical scan

    @property
    def ibutton_pay(self) -> bool:
        return bool(self.rb and self.directory and self.directory.configured)

    # -- iButtons --
    def on_ibutton(self, ib_id: str) -> None:
        if self.ibutton_pay:
            asyncio.ensure_future(self._announce_scan(ib_id))

    async def _announce_scan(self, ib_id: str) -> None:
        """Look the iButton up and tell the kiosk who it is, with a one-time token
        it can pay with. The kiosk never gets the iButton id itself."""
        now = time.time()
        self.scans = {t: v for t, v in self.scans.items() if now - v["t"] < IBUTTON_TOKEN_S}
        token = secrets.token_urlsafe(16)
        self.scans[token] = {"id": ib_id, "t": now}
        ev = {"type": "ibutton_auth", "token": token}
        try:
            ev.update(await self.resolve_ibutton(ib_id))
        except (LdapError, RevBankError) as e:
            ev["error"] = str(e)
        if ev.get("error"):
            log.info("iButton %s: %s", ib_id, ev["error"])
        self.machine.broadcast(ev, kiosk_only=True)

    async def resolve_ibutton(self, ib_id: str) -> dict:
        """{"user": RevBank name} | {"pair": True, "shared": "djo"} | {"error": ...}"""
        entry = await self.directory.alookup(ib_id)
        if entry is None:
            return {"error": "Deze iButton is onbekend bij Bitlair"}
        account = (entry.get("revbank") or "").strip()
        if not account:
            return {"error": "Aan deze iButton hangt geen RevBank-account"}
        if account.lower() in SHARED_ACCOUNTS:
            paired = self.pairings.get(ib_id)
            if not paired:
                return {"pair": True, "shared": account}
            account = paired
        names = {n.lower(): n for n in await self.rb.users()}
        if account.lower() not in names:
            return {"error": f"RevBank-account {account} van deze iButton bestaat niet"}
        return {"user": names[account.lower()]}

    async def buy_with_ibutton(self, code: str, token: str, pair_user: str = "") -> dict:
        scan = self.scans.get(token)
        if not scan or time.time() - scan["t"] > IBUTTON_TOKEN_S:
            raise CommandError("Houd je iButton opnieuw tegen de lezer", 410)
        try:
            who = await self.resolve_ibutton(scan["id"])
        except LdapError as e:
            raise CommandError(str(e), 503) from None
        if who.get("error"):
            raise CommandError(who["error"], 404)
        if who.get("pair"):
            names = {n.lower(): n for n in await self.rb.users()}
            account = names.get(pair_user.strip().lower())
            if not account:
                raise CommandError("Kies je eigen naam in RevBank om deze iButton te koppelen", 409)
            entry = await self.directory.alookup(scan["id"])
            self.pairings.pair(scan["id"], account, (entry or {}).get("uid"))
            self._record("paired", f"{who['shared'].upper()}-iButton {scan['id']} gekoppeld aan {account}",
                         ibutton=scan["id"], user=account)
            who = {"user": account}
        self.scans.pop(token, None)          # one purchase per scan
        return await self.buy(code, who["user"], via="ibutton", ibutton=scan["id"])

    def pairing_list(self) -> list[dict]:
        out = []
        for ib_id, p in self.pairings.items.items():
            number = (self.machine.ibuttons.data["keys"].get(" ".join(re.findall("..", ib_id)).upper(), {})
                      .get("number") if self.machine.ibuttons else None)
            out.append({"id": ib_id, "number": number, **p})
        return sorted(out, key=lambda p: p["paired"], reverse=True)

    @property
    def enabled(self) -> bool:
        return self.rb is not None

    def _changed(self) -> None:
        self.machine.broadcast(self.store.public())

    def _record(self, status: str, text: str, level: str = "sale", **fields) -> None:
        entry = {"t": time.time(), "status": status, **fields}
        with self.sales_log.open("a") as f:
            f.write(json.dumps(entry) + "\n")
        (log.error if level == "err" else log.info)("Sale: %s", text)
        self.machine._event(level, text)
        self.machine.broadcast({"type": "sales"}, admin_only=True)
        if level == "err":
            self.machine.broadcast({"type": "notice", "level": "error", "text": text}, admin_only=True)

    async def check_price(self, code: str, broadcast: bool = True) -> dict:
        barcode = self.store.barcodes().get(code)
        if not (self.rb and barcode):
            return self.store.slot(code)
        info = {"checked": time.time()}
        try:
            info.update(await self.rb.lookup(barcode))
        except RevBankError as e:
            if e.kind == "unreachable":   # keep the last known price
                old = (self.store.slots.get(code) or {}).get("revbank") or {}
                info.update({k: old[k] for k in ("price", "name") if k in old})
                if "price" not in info:
                    info["error"] = "RevBank niet bereikbaar"
            else:
                info["error"] = "Barcode onbekend in RevBank" if e.kind == "unknown_product" else str(e)
        self.store.set_revbank(code, info)
        if broadcast:
            self._changed()
        return self.store.slot(code)

    async def refresh_prices(self) -> None:
        for code in list(self.store.barcodes()):
            await self.check_price(code, broadcast=False)
        self.refreshed = time.time()
        self._changed()

    async def run(self) -> None:
        """Background: prices every 15 minutes, user names ready for the kiosk."""
        await asyncio.sleep(3)
        while True:
            try:
                await self.refresh_prices()
                await self.rb.users()
            except Exception as e:   # never let the loop die
                log.warning("RevBank refresh failed: %s", e)
            await asyncio.sleep(PRICE_REFRESH_S)

    async def buy(self, code: str, user: str, via: str = "name", ibutton: str | None = None) -> dict:
        slot = self.store.slot(code)
        if not slot["name"] or slot["soldout"]:
            raise CommandError(f"Vak {code} is leeg", 409)
        if slot["unavailable"]:
            raise CommandError("Dit product is tijdelijk niet beschikbaar", 409)
        names = {n.lower(): n for n in await self.rb.users()}
        account = names.get(user.strip().lower())
        if not account:
            raise CommandError(f"Gebruiker {user} bestaat niet in RevBank", 404)
        async with self.lock:
            m = self.machine
            if not (m.connected and m.ready):
                raise CommandError("De automaat is niet verbonden. Er is niets afgeschreven.", 503)
            base = dict(slot=code, name=slot["name"], barcode=slot["barcode"], user=account, price=slot["price"], via=via)
            if ibutton:
                base["ibutton"] = ibutton
            try:
                paid = await self.rb.pay(slot["barcode"], account)
            except RevBankError as e:
                self._record("not_paid", f"{code} niet betaald door {account}: {e}", **base, reason=str(e))
                raise CommandError(str(e), 503 if e.kind == "unreachable" else 402) from None
            tid = paid["transaction_id"]
            self._record("paid", f"{code} betaald door {account} (transactie {tid})", **base, transaction_id=tid)
            try:
                await m.send(slot["keys"])
            except CommandError as e:
                if e.status == 504:
                    # Timed out: the Arduino may still press the keys later. Reset it
                    # first, so a refunded sale can't be dispensed after all.
                    m.abort_pending()
                try:
                    undo_tid = await self.rb.undo(tid)
                except RevBankError as e2:
                    self._record("refund_failed",
                                 f"{code}: automaat reageerde niet ({e}) en terugboeken van transactie {tid} "
                                 f"voor {account} lukte niet ({e2}). Draai dit handmatig terug in RevBank.",
                                 "err", **base, transaction_id=tid)
                    raise CommandError(f"De automaat reageerde niet en terugboeken lukte niet. Meld transactie "
                                       f"{tid} bij een beheerder.", 502) from None
                self._record("refunded", f"{code}: automaat reageerde niet ({e}), transactie {tid} "
                             f"teruggeboekt voor {account} (undo {undo_tid})", **base,
                             transaction_id=tid, undo_transaction_id=undo_tid)
                raise CommandError("De automaat reageerde niet. Je betaling is teruggeboekt.", 502) from None
            self._record("done", f"{code} uitgegeven aan {account}", **base, transaction_id=tid)
            return {"ok": True, "slot": code, "account": account, "transaction_id": tid, "price": slot["price"]}

    # -- admin: recent sales, undo (for development and mistakes) --
    def _read_log(self) -> list[dict]:
        try:
            lines = self.sales_log.read_text().splitlines()
        except FileNotFoundError:
            return []
        out = []
        for line in lines[-2000:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def recent_sales(self, limit: int = 25) -> list[dict]:
        """Kiosk transactions, newest first, with their latest status."""
        sales: dict[str, dict] = {}
        for e in self._read_log():
            tid = e.get("transaction_id")
            if not tid:
                continue
            sale = sales.setdefault(tid, {"transaction_id": tid, "t": e["t"]})
            sale.update({k: e[k] for k in ("slot", "name", "user", "price") if k in e})
            sale["status"] = e["status"]
            if e.get("undo_transaction_id"):
                sale["undo_transaction_id"] = e["undo_transaction_id"]
        newest = sorted(sales.values(), key=lambda s: s["t"], reverse=True)[:limit]
        for sale in newest:
            sale["undoable"] = sale["status"] in ("paid", "done", "refund_failed")
        return newest

    async def undo_sale(self, tid: str) -> dict:
        """Undo a kiosk transaction in RevBank. Only ids from our own sales log."""
        sale = next((s for s in self.recent_sales(limit=10_000) if s["transaction_id"] == tid), None)
        if sale is None:
            raise CommandError(f"Transactie {tid} is geen verkoop van de automaat", 404)
        if not sale["undoable"]:
            raise CommandError(f"Transactie {tid} is al teruggedraaid", 409)
        async with self.lock:
            try:
                undo_tid = await self.rb.undo(tid)
            except RevBankError as e:
                raise CommandError(str(e), 503 if e.kind == "unreachable" else 409) from None
        self._record("undone", f"Transactie {tid} ({sale.get('slot')}, {sale.get('user')}) teruggedraaid "
                     f"in de beheerpagina (undo {undo_tid})", transaction_id=tid, undo_transaction_id=undo_tid,
                     **{k: sale[k] for k in ("slot", "name", "user", "price") if k in sale})
        self.machine.broadcast({"type": "sales"}, admin_only=True)
        return {"ok": True, "transaction_id": tid, "undo_transaction_id": undo_tid}


# ---- display settings + space state -----------------------------------------------
def is_open(state: str | None) -> bool:
    return (state or "").strip().lower() in ("open", "true", "1", "on")


class Display:
    """Kiosk screen settings (<data>/settings.json) and the space state from MQTT.

    Theme "auto": DJO (blue) while bitlair/state/djo is open, else Bitlair (orange).
    """

    def __init__(self, data_dir: Path, machine: Machine):
        self.path = data_dir / "settings.json"
        self.machine = machine
        self.settings = {"padding_left": 0, "slot_min_width": 140, "theme": "auto",
                         "power_boot_ms": POWER_BOOT_DEFAULT_MS}
        try:
            self.settings.update(json.loads(self.path.read_text()))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.error("Cannot read %s: %s (using defaults)", self.path, e)
        machine.power_boot_wanted = self.settings["power_boot_ms"]
        self.space: dict[str, str | None] = {name: None for name in MQTT_TOPICS.values()}
        self.mqtt_connected = False
        self.loop: asyncio.AbstractEventLoop | None = None

    def theme(self) -> str:
        if self.settings["theme"] in THEMES:
            return self.settings["theme"]
        return "djo" if is_open(self.space.get("djo")) else "bitlair"

    def message(self) -> dict:
        return {
            "type": "display", "theme": self.theme(), "theme_setting": self.settings["theme"],
            "padding_left": self.settings["padding_left"],
            "slot_min_width": self.settings["slot_min_width"],
            "power_boot_ms": self.settings["power_boot_ms"], "space": self.space,
            "mqtt": self.mqtt_connected if mqtt else None,
        }

    def _changed(self) -> None:
        self.machine.broadcast(self.message())

    def update(self, data: dict) -> dict:
        new = dict(self.settings)
        if "padding_left" in data:
            v = data["padding_left"]
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= MAX_PADDING:
                raise ValueError(f"padding_left must be a whole number of pixels, 0 to {MAX_PADDING}")
            new["padding_left"] = v
        if "slot_min_width" in data:
            v = data["slot_min_width"]
            lo, hi = SLOT_MIN_RANGE
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                raise ValueError(f"slot_min_width must be a whole number of pixels, {lo} to {hi}")
            new["slot_min_width"] = v
        if "power_boot_ms" in data:
            v = data["power_boot_ms"]
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= POWER_BOOT_MAX_MS:
                raise ValueError(f"power_boot_ms must be a whole number of milliseconds, 0 to {POWER_BOOT_MAX_MS}")
            new["power_boot_ms"] = v
        if "theme" in data:
            if data["theme"] not in THEME_SETTINGS:
                raise ValueError(f"theme must be one of: {', '.join(THEME_SETTINGS)}")
            new["theme"] = data["theme"]
        self.settings = new
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new, indent=2))
        tmp.replace(self.path)
        if self.machine.power_boot_wanted != new["power_boot_ms"]:
            self.machine.power_boot_wanted = new["power_boot_ms"]
            asyncio.ensure_future(self.machine.sync_power_boot())
        self._changed()
        return self.message()

    # -- MQTT (runs in paho's own thread, hands results to the event loop) --
    def start_mqtt(self, host: str, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        if not host:
            log.info("MQTT disabled")
            return
        if mqtt is None:
            log.warning("paho-mqtt not installed: no space state (apt install python3-paho-mqtt)")
            return
        try:  # paho-mqtt 2.x
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        except AttributeError:  # paho-mqtt 1.x
            client = mqtt.Client()
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        client.connect_async(host)  # keeps retrying, also when the network is not up yet
        client.loop_start()
        self.client = client
        log.info("MQTT: connecting to %s", host)

    def _on_connect(self, client, userdata, flags, rc, *args) -> None:
        if getattr(rc, "is_failure", rc != 0):
            log.warning("MQTT connect failed: %s", rc)
            return
        for topic in MQTT_TOPICS:
            client.subscribe(topic)  # also after a reconnect
        self.loop.call_soon_threadsafe(self._set_connected, True)

    def _on_disconnect(self, client, userdata, *args) -> None:
        self.loop.call_soon_threadsafe(self._set_connected, False)

    def _on_message(self, client, userdata, message) -> None:
        name = MQTT_TOPICS.get(message.topic)
        if name:
            value = message.payload.decode("utf-8", "replace")
            self.loop.call_soon_threadsafe(self._set_space, name, value)

    def _set_connected(self, connected: bool) -> None:
        if connected != self.mqtt_connected:
            log.info("MQTT %s", "connected" if connected else "disconnected")
            self.mqtt_connected = connected
            self._changed()

    def _set_space(self, name: str, value: str) -> None:
        if self.space.get(name) != value:
            old_theme = self.theme()
            self.space[name] = value
            if self.theme() != old_theme:
                log.info("Space state %s=%s -> theme %s", name, value, self.theme())
            self._changed()


# ---- admin login ----------------------------------------------------------------
class Auth:
    """One admin account, PBKDF2 hash in <data>/admin.json. Sessions live in memory."""

    ITERATIONS = 200_000

    def __init__(self, path: Path):
        self.path = path
        self.sessions: dict[str, tuple[float, str]] = {}  # token -> (expires, password hash)

    def _load(self) -> dict | None:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None

    def configured(self) -> bool:
        return self._load() is not None

    def set(self, user: str, password: str) -> None:
        salt = secrets.token_bytes(16)
        h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, self.ITERATIONS)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"user": user, "salt": salt.hex(), "iterations": self.ITERATIONS,
                       "hash": h.hex()}, f)
        tmp.replace(self.path)

    def check(self, user: str, password: str) -> bool:
        cfg = self._load()
        if not cfg:
            return False
        h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(cfg["salt"]),
                                cfg["iterations"]).hex()
        user_ok = hmac.compare_digest(user.encode(), cfg["user"].encode())
        return hmac.compare_digest(h, cfg["hash"]) and user_ok

    def new_session(self) -> str:
        now = time.time()
        self.sessions = {t: s for t, s in self.sessions.items() if s[0] > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (now + SESSION_S, (self._load() or {}).get("hash", ""))
        return token

    def valid(self, token: str | None) -> bool:
        s = self.sessions.get(token or "")
        cfg = self._load()
        # A password change logs everybody out.
        return bool(s and cfg and s[0] > time.time() and s[1] == cfg["hash"])

    def end(self, token: str | None) -> None:
        self.sessions.pop(token or "", None)


# ---- HTTP handlers --------------------------------------------------------------
def page(name: str):
    async def handler(request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / name, headers={"Cache-Control": "no-cache"})
    return handler


def json_error(message: str, status: int) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def slot_code(request: web.Request) -> str:
    code = request.match_info["code"].upper()
    if code not in SLOT_CODES:
        raise web.HTTPNotFound(text=json.dumps({"ok": False, "error": f"No slot {code}"}),
                               content_type="application/json")
    return code


async def read_json(request: web.Request) -> dict:
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
        return body
    except Exception:
        raise web.HTTPBadRequest(text='{"ok": false, "error": "Expected a JSON object"}',
                                 content_type="application/json") from None


async def status(request: web.Request) -> web.Response:
    return web.json_response(request.app["machine"].state())


async def products(request: web.Request) -> web.Response:
    return web.json_response(request.app["store"].public())


async def revbank_status(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    return web.json_response({"ok": True, "enabled": shop.enabled, "refreshed": shop.refreshed,
                              "target": shop.rb.target if shop.rb else None})


async def select(request: web.Request) -> web.Response:
    """Press the keys for a slot. The only thing the kiosk can do."""
    body = await read_json(request)
    code = str(body.get("slot", "")).upper()
    if code not in SLOT_CODES:
        return json_error(f"No slot {code}", 404)
    slot = request.app["store"].slot(code)
    if not request.app["admin"]:
        if request.app["shop"].enabled:   # the kiosk sells through RevBank only
            return json_error("Betaal via RevBank", 403)
        if slot["empty"]:
            return json_error(f"Slot {code} is empty", 409)
    try:
        return web.json_response(await request.app["machine"].send(slot["keys"]))
    except CommandError as e:
        return json_error(str(e), e.status)


async def users(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    if not shop.enabled:
        return json_error("RevBank is not configured", 404)
    try:
        return web.json_response({"ok": True, "users": await shop.rb.users()})
    except RevBankError as e:
        return json_error(str(e), 503)


async def buy(request: web.Request) -> web.Response:
    """Kiosk: pay in RevBank, then press the keys (undone when that fails)."""
    shop: Shop = request.app["shop"]
    if not shop.enabled:
        return json_error("RevBank is not configured", 404)
    body = await read_json(request)
    code = str(body.get("slot", "")).upper()
    user = str(body.get("user", ""))
    token = str(body.get("ibutton", ""))
    if code not in SLOT_CODES:
        return json_error(f"No slot {code}", 404)
    try:
        if token:   # paid with a scanned iButton (user = name for a first DJO pairing)
            if not shop.ibutton_pay:
                return json_error("iButton payments are not configured", 404)
            return web.json_response(await shop.buy_with_ibutton(code, token, user))
        return web.json_response(await shop.buy(code, user))
    except CommandError as e:
        return json_error(str(e), e.status)
    except RevBankError as e:
        return json_error(str(e), 503)


async def decode_barcode(request: web.Request) -> web.Response:
    """Admin: read barcodes / QR codes from a phone photo."""
    post = await request.post()
    f = post.get("image")
    if not isinstance(f, web.FileField):
        return json_error('Expected a file field named "image"', 400)
    data = f.file.read()
    try:
        codes = await asyncio.get_running_loop().run_in_executor(None, barcodes.decode, data)
    except ValueError:
        return json_error("Deze foto kon niet gelezen worden", 400)
    except RuntimeError as e:
        return json_error(str(e), 501)
    return web.json_response({"ok": True, "codes": codes})


async def lookup_barcode(request: web.Request) -> web.Response:
    """Admin: price and name RevBank has for a barcode (before saving)."""
    shop: Shop = request.app["shop"]
    if not shop.enabled:
        return json_error("RevBank is not configured", 404)
    try:
        return web.json_response({"ok": True, **await shop.rb.lookup(request.query.get("barcode", ""))})
    except RevBankError as e:
        return json_error(str(e), 503 if e.kind == "unreachable" else 404 if e.kind == "unknown_product" else 400)


async def refresh_revbank(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    if not shop.enabled:
        return json_error("RevBank is not configured", 404)
    await shop.refresh_prices()
    try:
        n = len(await shop.rb.users(refresh=True))
    except RevBankError as e:
        return json_error(str(e), 503)
    return web.json_response({"ok": True, "users": n, "refreshed": shop.refreshed})


async def ibuttons(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    d = shop.directory
    return web.json_response({
        "ok": True, "enabled": shop.ibutton_pay,
        "ldap": {"configured": bool(d and d.configured), "missing": d.missing() if d else [],
                 "url": d.url if d else "", "config": d.config_path if d else ""},
        "revbank": shop.enabled, "pairings": shop.pairing_list()})


async def unpair_ibutton(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    ib_id = request.match_info["id"]
    if not shop.pairings.unpair(ib_id):
        return json_error("Deze iButton is niet gekoppeld", 404)
    log.info("iButton %s unpaired in the admin portal", ib_id)
    return web.json_response({"ok": True})


async def sales(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    return web.json_response({"ok": True, "enabled": shop.enabled, "sales": shop.recent_sales()})


async def undo_sale(request: web.Request) -> web.Response:
    shop: Shop = request.app["shop"]
    if not shop.enabled:
        return json_error("RevBank is not configured", 404)
    body = await read_json(request)
    try:
        return web.json_response(await shop.undo_sale(str(body.get("transaction_id", ""))))
    except CommandError as e:
        return json_error(str(e), e.status)


async def wake(request: web.Request) -> web.Response:
    """Kiosk: a product was tapped; switch the machine on so the order is faster."""
    return web.json_response({"ok": True, "result": request.app["machine"].wake()})


async def set_power(request: web.Request) -> web.Response:
    """Admin power button: on = POWER ON (starts the cooldown timer), off = POWER OFF now."""
    body = await read_json(request)
    if not isinstance(body.get("on"), bool):
        return json_error('Expected {"on": true} or {"on": false}', 400)
    try:
        return web.json_response(await request.app["machine"].set_power(body["on"]))
    except CommandError as e:
        return json_error(str(e), e.status)


async def send_raw(request: web.Request) -> web.Response:
    body = await read_json(request)
    text = " ".join(str(body.get("keys", "")).upper().split())
    machine: Machine = request.app["machine"]
    try:
        if text in ("POWER ON", "POWER OFF"):
            return web.json_response(await machine.set_power(text == "POWER ON"))
        if text in ("POWER", "POWER BOOT"):
            lines = await machine._exchange(text)
            return web.json_response({"ok": True, "power": machine.power, "output": lines})
        if text.startswith("POWER BOOT "):
            return json_error("Set the start-up wait under Instellingen, so it is kept", 400)
        return web.json_response(await machine.send(text))
    except CommandError as e:
        return json_error(str(e), e.status)


async def display(request: web.Request) -> web.Response:
    return web.json_response(request.app["display"].message())


async def update_settings(request: web.Request) -> web.Response:
    body = await read_json(request)
    try:
        return web.json_response(request.app["display"].update(body))
    except ValueError as e:
        return json_error(str(e), 400)


def changed(request: web.Request, slot: dict) -> web.Response:
    request.app["machine"].broadcast(request.app["store"].public())
    return web.json_response({"ok": True, "slot": slot})


async def update_slot(request: web.Request) -> web.Response:
    code = slot_code(request)
    body = await read_json(request)
    store: Store = request.app["store"]
    before = store.slot(code)["barcode"]
    try:
        slot = store.update(code, body)
    except ValueError as e:
        return json_error(str(e), 400)
    shop: Shop = request.app["shop"]
    if shop.enabled and slot["barcode"] and slot["barcode"] != before:
        slot = await shop.check_price(code, broadcast=False)   # price straight away
    return changed(request, slot)


async def clear_slot(request: web.Request) -> web.Response:
    return changed(request, request.app["store"].clear(slot_code(request)))


async def upload_image(request: web.Request) -> web.Response:
    code = slot_code(request)
    post = await request.post()
    f = post.get("image")
    if not isinstance(f, web.FileField):
        return json_error('Expected a file field named "image"', 400)
    data = f.file.read()
    store: Store = request.app["store"]
    try:
        slot = await asyncio.get_running_loop().run_in_executor(None, store.set_image, code, data)
    except ValueError as e:
        return json_error(str(e), 400)
    return changed(request, slot)


async def delete_image(request: web.Request) -> web.Response:
    return changed(request, request.app["store"].remove_image(slot_code(request)))


def websocket(admin: bool):
    async def handler(request: web.Request) -> web.WebSocketResponse:
        machine: Machine = request.app["machine"]
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        await ws.send_json(machine.state())
        await ws.send_json(request.app["store"].public())
        await ws.send_json(request.app["display"].message())
        if admin:
            await ws.send_json({"type": "history", "lines": list(machine.history)})
        machine.sockets[ws] = admin
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            machine.sockets.pop(ws, None)
        return ws
    return handler


# -- admin login --
def redirect(location: str) -> web.Response:
    return web.Response(status=302, headers={"Location": location})


async def login_page(request: web.Request) -> web.StreamResponse:
    if request.app["auth"].valid(request.cookies.get(COOKIE)):
        raise web.HTTPFound("/")
    return await page("login.html")(request)


async def login(request: web.Request) -> web.Response:
    auth: Auth = request.app["auth"]
    form = await request.post()
    user, password = str(form.get("username", "")), str(form.get("password", ""))
    if not auth.configured():
        raise web.HTTPFound("/login?error=nouser")
    ok = await asyncio.get_running_loop().run_in_executor(None, auth.check, user, password)
    if not ok:
        log.warning("Failed admin login for %r from %s", user, request.remote)
        await asyncio.sleep(1.5)  # slow down guessing
        raise web.HTTPFound("/login?error=1")
    log.info("Admin login from %s", request.remote)
    resp = redirect("/")
    resp.set_cookie(COOKIE, auth.new_session(), max_age=SESSION_S, httponly=True,
                    samesite="Strict", path="/")
    return resp


async def logout(request: web.Request) -> web.Response:
    request.app["auth"].end(request.cookies.get(COOKIE))
    resp = redirect("/login")
    resp.del_cookie(COOKIE, path="/")
    return resp


@web.middleware
async def require_login(request: web.Request, handler):
    if request.path in ("/login", "/api/display") or request.path.startswith("/static/"):
        return await handler(request)
    if request.app["auth"].valid(request.cookies.get(COOKIE)):
        return await handler(request)
    if request.path.startswith("/api/") or request.path == "/ws":
        return json_error("Not logged in", 401)
    raise web.HTTPFound("/login")


# ---- apps -----------------------------------------------------------------------
async def revalidate_static(request: web.Request, response: web.StreamResponse) -> None:
    # Browsers (also the kiosk) must check for a newer CSS/JS after an update.
    # Unchanged files still come back as a cheap 304 Not Modified.
    if request.path.startswith("/static/") and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-cache"


def make_kiosk_app(machine: Machine, store: Store, disp: Display, shop: Shop) -> web.Application:
    app = web.Application()
    app.update(machine=machine, store=store, display=disp, shop=shop, admin=False)
    app.on_response_prepare.append(revalidate_static)
    app.router.add_get("/", page("kiosk.html"))
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/products", products)
    app.router.add_get("/api/display", display)
    app.router.add_post("/api/select", select)
    app.router.add_post("/api/wake", wake)
    app.router.add_get("/api/users", users)
    app.router.add_post("/api/buy", buy)
    app.router.add_get("/ws", websocket(admin=False))
    app.router.add_static("/static", STATIC_DIR)
    app.router.add_static("/images", store.images)
    return app


def make_admin_app(machine: Machine, store: Store, disp: Display, auth: Auth, shop: Shop) -> web.Application:
    app = web.Application(middlewares=[require_login], client_max_size=UPLOAD_MAX_BYTES)
    app.update(machine=machine, store=store, display=disp, auth=auth, shop=shop, admin=True)
    app.on_response_prepare.append(revalidate_static)
    app.router.add_get("/login", login_page)
    app.router.add_post("/login", login)
    app.router.add_get("/logout", logout)
    app.router.add_get("/", page("admin.html"))
    app.router.add_get("/keypad", page("keypad.html"))
    app.router.add_get("/screen", page("screen.html"))
    app.router.add_get("/sales", page("sales.html"))
    app.router.add_get("/api/sales", sales)
    app.router.add_post("/api/sales/undo", undo_sale)
    app.router.add_get("/api/ibuttons", ibuttons)
    app.router.add_delete("/api/ibuttons/pairings/{id}", unpair_ibutton)
    app.router.add_get("/api/display", display)
    app.router.add_put("/api/settings", update_settings)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/products", products)
    app.router.add_put("/api/slots/{code}", update_slot)
    app.router.add_delete("/api/slots/{code}", clear_slot)
    app.router.add_post("/api/slots/{code}/image", upload_image)
    app.router.add_delete("/api/slots/{code}/image", delete_image)
    app.router.add_post("/api/select", select)
    app.router.add_post("/api/send", send_raw)
    app.router.add_post("/api/power", set_power)
    app.router.add_post("/api/barcode/decode", decode_barcode)
    app.router.add_get("/api/revbank", revbank_status)
    app.router.add_get("/api/revbank/lookup", lookup_barcode)
    app.router.add_post("/api/revbank/refresh", refresh_revbank)
    app.router.add_get("/ws", websocket(admin=True))
    app.router.add_static("/static", STATIC_DIR)
    app.router.add_static("/images", store.images)
    return app


async def serve(args: argparse.Namespace) -> None:
    loop = asyncio.get_running_loop()
    data = Path(args.data)
    machine = Machine(args.serial, args.baud)
    machine.ibuttons = IButtons(data)
    store = Store(data)
    disp = Display(data, machine)
    auth = Auth(data / "admin.json")
    if not auth.configured():
        log.warning("No admin password set yet; run: %s set-password", sys.argv[0])
    machine.start(loop)
    disp.start_mqtt(args.mqtt, loop)
    rb = None
    if args.revbank:
        rb = RevBank(args.revbank, args.revbank_port, args.revbank_key, data / "revbank_known_hosts")
        store.revbank = True
        log.info("RevBank: %s (port %d)", args.revbank, args.revbank_port)
    directory = IButtonDirectory(ibutton_ldap.load_config())
    shop = Shop(rb, store, machine, data, directory)
    machine.on_ibutton_scan = shop.on_ibutton
    store.ibutton_pay = shop.ibutton_pay
    if shop.ibutton_pay:
        log.info("iButton payments: LDAP %s", directory.url)
    elif rb:
        log.info("iButton payments off: missing %s in %s", ", ".join(directory.missing()), directory.config_path)
    if rb:
        refresher = asyncio.create_task(shop.run())

    sites = [(make_kiosk_app(machine, store, disp, shop), args.host, args.port, "Kiosk")]
    if args.admin_port:
        sites.append((make_admin_app(machine, store, disp, auth, shop), args.admin_host, args.admin_port, "Admin"))
    runners = []
    for app, host, port, label in sites:
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        runners.append(runner)
        log.info("%s on http://%s:%d", label, host, port)

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    machine.stop()
    for ws in list(machine.sockets):
        await ws.close()
    for runner in runners:
        await runner.cleanup()


def set_password(args: argparse.Namespace) -> None:
    auth = Auth(Path(args.data) / "admin.json")
    if sys.stdin.isatty():
        user = input(f"Username [{args.user}]: ").strip() or args.user
        pw = getpass.getpass("New password: ")
        if getpass.getpass("Repeat password: ") != pw:
            sys.exit("Passwords do not match.")
    else:  # scripted: password on stdin
        user, pw = args.user, sys.stdin.readline().rstrip("\n")
    if len(pw) < 6:
        sys.exit("Password must be at least 6 characters.")
    auth.set(user, pw)
    print(f"Admin login set for '{user}' ({auth.path}). Existing sessions are logged out.")


def revbank_users(args: argparse.Namespace) -> None:
    """Diagnostics: fetch the RevBank user names the way the service does."""
    if not args.revbank:
        sys.exit("SNOEP_REVBANK is not set (see /etc/default/snoep)")
    rb = RevBank(args.revbank, args.revbank_port, args.revbank_key, Path(args.data) / "revbank_known_hosts")
    t = time.time()
    try:
        names = rb._fetch_users(debug=args.debug)
    except Exception as e:
        sys.exit(f"Reading user names failed: {e}")
    shown = ", ".join(names[:20]) + (" …" if len(names) > 20 else "")
    print(f"{len(names)} user names in {time.time() - t:.1f}s: {shown}")


def ldap_lookup(args: argparse.Namespace) -> None:
    """Diagnostics: look up an iButton in LDAP the way the service does."""
    d = IButtonDirectory(ibutton_ldap.load_config())
    if not d.configured:
        sys.exit(f"LDAP not configured: missing {', '.join(d.missing())} (config: {d.config_path})")
    if not args.ibutton:
        sys.exit("Usage: app.py ldap-lookup 33801c2a050000ba")
    try:
        entry = d.lookup(args.ibutton)
    except LdapError as e:
        sys.exit(f"LDAP: {e}")
    if entry is None:
        sys.exit(f"iButton {ibutton_ldap.ibutton_id(args.ibutton)} is not in LDAP")
    shared = (entry.get("revbank") or "").lower() in SHARED_ACCOUNTS
    pairing = Pairings(Path(args.data)).get(args.ibutton) if shared else None
    print(f"{entry['dn']}\n  name: {entry['name']}\n  revbank: {entry['revbank']}"
          + (f" (shared; paired with {pairing})" if pairing else " (shared; not paired yet)" if shared else ""))


def main() -> None:
    env = os.environ.get
    default_data = env("SNOEP_DATA", str(Path(__file__).resolve().parent / "data"))
    p = argparse.ArgumentParser(description="Snoepautomaat web interface")
    p.add_argument("command", nargs="?", default="serve", choices=["serve", "set-password", "revbank-users", "ldap-lookup"])
    p.add_argument("--host", default=env("SNOEP_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env("SNOEP_PORT", "8080")))
    p.add_argument("--admin-host", default=env("SNOEP_ADMIN_HOST", "0.0.0.0"))
    p.add_argument("--admin-port", type=int, default=int(env("SNOEP_ADMIN_PORT", "80")))
    p.add_argument("--serial", default=env("SNOEP_SERIAL", "auto"), help='serial device, or "auto"')
    p.add_argument("--baud", type=int, default=int(env("SNOEP_BAUD", "115200")))
    p.add_argument("--mqtt", default=env("SNOEP_MQTT", "mqtt.bitlair.nl"),
                   help='MQTT broker for the space state ("" = off)')
    p.add_argument("--data", default=default_data, help="folder for products, pictures and login")
    p.add_argument("--revbank", default=env("SNOEP_REVBANK", ""),
                   help='RevBank ssh target for prices and payment, e.g. bank@bank.bitlair.nl ("" = off)')
    p.add_argument("--revbank-port", type=int, default=int(env("SNOEP_REVBANK_PORT", "22")))
    p.add_argument("--revbank-key", default=env("SNOEP_REVBANK_KEY", ""),
                   help="ssh private key for RevBank (default: ~/.ssh keys of the service user)")
    p.add_argument("--user", default="admin", help="username for set-password")
    p.add_argument("--debug", action="store_true", help="revbank-users: print the whole RevBank session")
    p.add_argument("ibutton", nargs="?", default="", help="ldap-lookup: iButton id, e.g. 33801c2a050000ba")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if args.command == "set-password":
        set_password(args)
    elif args.command == "revbank-users":
        revbank_users(args)
    elif args.command == "ldap-lookup":
        ldap_lookup(args)
    else:
        asyncio.run(serve(args))


if __name__ == "__main__":
    main()
