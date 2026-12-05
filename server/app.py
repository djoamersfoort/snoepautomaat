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
  --host        SNOEP_HOST        kiosk bind address, default 0.0.0.0
  --port        SNOEP_PORT        kiosk port, default 8080
  --admin-host  SNOEP_ADMIN_HOST  admin bind address, default 0.0.0.0
  --admin-port  SNOEP_ADMIN_PORT  admin port, default 80 (0 = off)
  --serial      SNOEP_SERIAL      default "auto" (first /dev/serial/by-id/*, ttyACM*, ttyUSB*)
  --baud        SNOEP_BAUD        default 115200
  --data        SNOEP_DATA        products, pictures and login, default ./data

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
import secrets
import signal
import sys
import threading
import time
from collections import deque
from pathlib import Path

import serial
from aiohttp import WSMsgType, web

try:
    from PIL import Image, ImageOps
except ImportError:  # pictures are then stored as uploaded
    Image = None

log = logging.getLogger("snoep")

STATIC_DIR = Path(__file__).resolve().parent / "static"

# ---- protocol, mirrors the Arduino sketch -----------------------------------
LETTERS = "ABCDEFGHJK"  # no I
ALIASES = {
    "UP": "A", "DOWN": "B", "INSERT": "C", "DELETE": "D", "DOW": "F",
    "STEP1": "G", "STEP2": "H", "CLEAR": "J", "SERVICE": "K", "2ND": "10",
}
MAX_KEYS = 32
PROMPT = "Send keys:"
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
        self.lock = asyncio.Lock()
        self.waiter: tuple[asyncio.Future, list[str]] | None = None
        self.history: deque[dict] = deque(maxlen=400)
        self.sockets: dict[web.WebSocketResponse, bool] = {}  # ws -> is admin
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
            "port": self.port,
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
                ser = serial.Serial(port, self.baud, timeout=0.3)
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
        for k, v in changes.items():
            setattr(self, k, v)
        self.broadcast(self.state())

    def _event(self, kind: str, text: str) -> None:
        ev = {"type": "line", "kind": kind, "text": text, "t": time.time()}
        self.history.append(ev)
        self.broadcast(ev, admin_only=True)

    def _on_line(self, text: str) -> None:
        if text.strip() == PROMPT:
            if not self.ready:
                self._set_state(dict(ready=True))
            if self.waiter and not self.waiter[0].done():
                self.waiter[0].set_result(None)
            return  # the prompt is noise in the log
        if self.waiter:
            self.waiter[1].append(text)
        self._event("rx", text)

    def _on_disconnect(self, port: str) -> None:
        self._set_state(dict(connected=False, ready=False))
        self._event("sys", f"Disconnected from {port}")
        if self.waiter and not self.waiter[0].done():
            self.waiter[0].set_exception(CommandError("Arduino disconnected", 503))

    def broadcast(self, msg: dict, admin_only: bool = False) -> None:
        for ws, is_admin in list(self.sockets.items()):
            if is_admin or not admin_only:
                asyncio.ensure_future(self._safe_send(ws, msg))

    async def _safe_send(self, ws: web.WebSocketResponse, msg: dict) -> None:
        try:
            await ws.send_json(msg)
        except Exception:
            self.sockets.pop(ws, None)

    # -- commands --
    async def send(self, raw: str) -> dict:
        try:
            line, keys = parse_line(raw)
        except ValueError as e:
            raise CommandError(str(e)) from None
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
                    self.ser.write((line + "\n").encode())
                    self.ser.flush()
                    await asyncio.wait_for(fut, 3 + len(keys) * SECONDS_PER_KEY * 1.5)
                except asyncio.TimeoutError:
                    self._event("sys", "Timeout waiting for the Arduino")
                    raise CommandError("Timeout waiting for the Arduino", 504) from None
                except (serial.SerialException, OSError) as e:
                    raise CommandError(f"Serial write failed: {e}", 503) from None
                finally:
                    self.waiter = None
                    self._set_state(dict(busy=False, current=None))
                ok = any(l.startswith("done") for l in lines)
                if not ok:
                    msg = next((l for l in lines if l.strip()), "Arduino rejected the command")
                    raise CommandError(msg.strip(), 422)
                return {"ok": True, "line": line, "keys": keys, "output": lines}
        finally:
            if waiting:  # cancelled (client went away) before reaching the Arduino
                self._set_state(dict(queued=self.queued - 1))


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
        return {
            "code": code, "name": name, "price": p.get("price"),
            "image": f"/images/{p['image']}" if p.get("image") else None,
            "soldout": soldout, "keys": p.get("keys") or code,
            "custom_keys": bool(p.get("keys")),
            "empty": not name or soldout,
        }

    def public(self) -> dict:
        return {
            "type": "products",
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


async def select(request: web.Request) -> web.Response:
    """Press the keys for a slot. The only thing the kiosk can do."""
    body = await read_json(request)
    code = str(body.get("slot", "")).upper()
    if code not in SLOT_CODES:
        return json_error(f"No slot {code}", 404)
    slot = request.app["store"].slot(code)
    if slot["empty"] and not request.app["admin"]:
        return json_error(f"Slot {code} is empty", 409)
    try:
        return web.json_response(await request.app["machine"].send(slot["keys"]))
    except CommandError as e:
        return json_error(str(e), e.status)


async def send_raw(request: web.Request) -> web.Response:
    body = await read_json(request)
    try:
        return web.json_response(await request.app["machine"].send(str(body.get("keys", ""))))
    except CommandError as e:
        return json_error(str(e), e.status)


def changed(request: web.Request, slot: dict) -> web.Response:
    request.app["machine"].broadcast(request.app["store"].public())
    return web.json_response({"ok": True, "slot": slot})


async def update_slot(request: web.Request) -> web.Response:
    code = slot_code(request)
    body = await read_json(request)
    try:
        return changed(request, request.app["store"].update(code, body))
    except ValueError as e:
        return json_error(str(e), 400)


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
    if request.path == "/login" or request.path.startswith("/static/"):
        return await handler(request)
    if request.app["auth"].valid(request.cookies.get(COOKIE)):
        return await handler(request)
    if request.path.startswith("/api/") or request.path == "/ws":
        return json_error("Not logged in", 401)
    raise web.HTTPFound("/login")


# ---- apps -----------------------------------------------------------------------
def make_kiosk_app(machine: Machine, store: Store) -> web.Application:
    app = web.Application()
    app.update(machine=machine, store=store, admin=False)
    app.router.add_get("/", page("kiosk.html"))
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/products", products)
    app.router.add_post("/api/select", select)
    app.router.add_get("/ws", websocket(admin=False))
    app.router.add_static("/static", STATIC_DIR)
    app.router.add_static("/images", store.images)
    return app


def make_admin_app(machine: Machine, store: Store, auth: Auth) -> web.Application:
    app = web.Application(middlewares=[require_login], client_max_size=UPLOAD_MAX_BYTES)
    app.update(machine=machine, store=store, auth=auth, admin=True)
    app.router.add_get("/login", login_page)
    app.router.add_post("/login", login)
    app.router.add_get("/logout", logout)
    app.router.add_get("/", page("admin.html"))
    app.router.add_get("/keypad", page("keypad.html"))
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/products", products)
    app.router.add_put("/api/slots/{code}", update_slot)
    app.router.add_delete("/api/slots/{code}", clear_slot)
    app.router.add_post("/api/slots/{code}/image", upload_image)
    app.router.add_delete("/api/slots/{code}/image", delete_image)
    app.router.add_post("/api/select", select)
    app.router.add_post("/api/send", send_raw)
    app.router.add_get("/ws", websocket(admin=True))
    app.router.add_static("/static", STATIC_DIR)
    app.router.add_static("/images", store.images)
    return app


async def serve(args: argparse.Namespace) -> None:
    loop = asyncio.get_running_loop()
    data = Path(args.data)
    machine = Machine(args.serial, args.baud)
    store = Store(data)
    auth = Auth(data / "admin.json")
    if not auth.configured():
        log.warning("No admin password set yet; run: %s set-password", sys.argv[0])
    machine.start(loop)

    sites = [(make_kiosk_app(machine, store), args.host, args.port, "Kiosk")]
    if args.admin_port:
        sites.append((make_admin_app(machine, store, auth), args.admin_host, args.admin_port, "Admin"))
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


def main() -> None:
    env = os.environ.get
    default_data = env("SNOEP_DATA", str(Path(__file__).resolve().parent / "data"))
    p = argparse.ArgumentParser(description="Snoepautomaat web interface")
    p.add_argument("command", nargs="?", default="serve", choices=["serve", "set-password"])
    p.add_argument("--host", default=env("SNOEP_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(env("SNOEP_PORT", "8080")))
    p.add_argument("--admin-host", default=env("SNOEP_ADMIN_HOST", "0.0.0.0"))
    p.add_argument("--admin-port", type=int, default=int(env("SNOEP_ADMIN_PORT", "80")))
    p.add_argument("--serial", default=env("SNOEP_SERIAL", "auto"), help='serial device, or "auto"')
    p.add_argument("--baud", type=int, default=int(env("SNOEP_BAUD", "115200")))
    p.add_argument("--data", default=default_data, help="folder for products, pictures and login")
    p.add_argument("--user", default="admin", help="username for set-password")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if args.command == "set-password":
        set_password(args)
    else:
        asyncio.run(serve(args))


if __name__ == "__main__":
    main()
