"""iButton -> RevBank account, via Bitlair's LDAP.

Configuration (KEY=value lines, see install.sh), by default /etc/snoep/ldap.env,
readable only by root and the service. Environment variables override the file.

    BITLAIR_LDAP_URL             ldaps://ldap.bitlair.nl  (or ldap://)
    BITLAIR_LDAP_ADMIN_DN        cn=...,dc=bitlair,dc=nl
    BITLAIR_LDAP_ADMIN_PASSWORD  ...
    BITLAIR_LDAP_SEARCH_BASE     dc=bitlair,dc=nl
    BITLAIR_LDAP_TLS_VERIFY      yes (default) / no: check the ldaps:// certificate

The lookup is the same as

    ldapsearch -H $URL -x -D "$ADMIN_DN" -w "$PASSWORD" -b "$SEARCH_BASE" "(iButtonID=33801c2a050000ba)"

and reads `revbank` (the RevBank account), `uid` and `cn` from the entry.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import ssl
import time
from pathlib import Path

try:
    import ldap3
    from ldap3.utils.conv import escape_filter_chars
except ImportError:   # apt install python3-ldap3
    ldap3 = None

log = logging.getLogger("snoep.ldap")

DEFAULT_CONFIG = "/etc/snoep/ldap.env"
KEYS = ("BITLAIR_LDAP_URL", "BITLAIR_LDAP_ADMIN_DN", "BITLAIR_LDAP_ADMIN_PASSWORD", "BITLAIR_LDAP_SEARCH_BASE")
# RevBank accounts that are shared by several people (generic DJO iButtons): the
# first scan asks who it is, and remembers that.
SHARED_ACCOUNTS = {"djo"}
CACHE_S = 5 * 60


class LdapError(Exception):
    """LDAP could not be asked. The message is for people."""


def ibutton_id(spaced: str) -> str:
    """'33 80 1C 2A 05 00 00 BA' (Arduino) -> '33801c2a050000ba' (LDAP iButtonID)."""
    return "".join(re.findall(r"[0-9A-Fa-f]{2}", spaced)).lower()


def load_config(path: str | None = None) -> dict[str, str]:
    path = path or os.environ.get("SNOEP_LDAP_CONFIG", DEFAULT_CONFIG)
    cfg: dict[str, str] = {}
    try:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            cfg[key.strip()] = value
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("Cannot read LDAP config %s: %s", path, e)
    for key in (*KEYS, "BITLAIR_LDAP_TLS_VERIFY"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    cfg["_path"] = path
    return cfg


class IButtonDirectory:
    def __init__(self, cfg: dict[str, str]):
        self.url = cfg.get("BITLAIR_LDAP_URL", "")
        self.dn = cfg.get("BITLAIR_LDAP_ADMIN_DN", "")
        self.password = cfg.get("BITLAIR_LDAP_ADMIN_PASSWORD", "")
        self.base = cfg.get("BITLAIR_LDAP_SEARCH_BASE", "")
        self.verify = cfg.get("BITLAIR_LDAP_TLS_VERIFY", "yes").lower() not in ("no", "0", "false", "off")
        self.config_path = cfg.get("_path", "")
        self._cache: dict[str, tuple[float, dict | None]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.url and self.base) and ldap3 is not None

    def missing(self) -> list[str]:
        missing = [k for k, v in zip(KEYS, (self.url, self.dn, self.password, self.base)) if not v]
        if ldap3 is None:
            missing.append("python3-ldap3")
        return missing

    def lookup(self, ib_id: str) -> dict | None:
        """The LDAP entry for this iButton: {"uid", "name", "revbank", "dn"}, or None."""
        ib_id = ibutton_id(ib_id)
        hit = self._cache.get(ib_id)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
        if not self.configured:
            raise LdapError("LDAP is niet ingesteld")
        try:
            tls = ldap3.Tls(validate=ssl.CERT_REQUIRED if self.verify else ssl.CERT_NONE)
            server = ldap3.Server(self.url, connect_timeout=5, tls=tls, get_info=ldap3.NONE)
            with ldap3.Connection(server, user=self.dn or None, password=self.password or None,
                                  auto_bind=True, receive_timeout=5, read_only=True) as conn:
                conn.search(self.base, f"(iButtonID={escape_filter_chars(ib_id)})",
                            attributes=["uid", "cn", "revbank"], size_limit=2)
                entries = list(conn.entries)
        except ldap3.core.exceptions.LDAPBindError as e:
            log.warning("LDAP refused the login for %s: %s", self.dn, e)
            raise LdapError("LDAP weigert de inlog (BITLAIR_LDAP_ADMIN_DN / _PASSWORD)") from None
        except ldap3.core.exceptions.LDAPException as e:
            log.warning("LDAP lookup for iButton %s failed: %s", ib_id, e)
            raise LdapError("LDAP is niet bereikbaar") from None
        result = None
        if entries:
            e = entries[0]
            def first(attr):
                v = e[attr].value if attr in e else None
                return (v[0] if isinstance(v, list) else v) or None
            result = {"dn": e.entry_dn, "uid": first("uid"), "name": first("cn"), "revbank": first("revbank")}
            if len(entries) > 1:
                log.warning("iButton %s is in LDAP %d times; using %s", ib_id, len(entries), e.entry_dn)
        self._cache[ib_id] = (time.time(), result)
        return result

    async def alookup(self, ib_id: str) -> dict | None:
        return await asyncio.get_running_loop().run_in_executor(None, self.lookup, ib_id)


class Pairings:
    """Shared (DJO) iButtons paired with a person's own RevBank account, in
    <data>/ibutton_pairings.json."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "ibutton_pairings.json"
        try:
            self.items: dict[str, dict] = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.items = {}
        except (ValueError, OSError) as e:
            log.error("Cannot read %s: %s", self.path, e)
            self.items = {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, indent=2))
        tmp.replace(self.path)

    def get(self, ib_id: str) -> str | None:
        p = self.items.get(ibutton_id(ib_id))
        return p["user"] if p else None

    def pair(self, ib_id: str, user: str, ldap_uid: str | None) -> None:
        self.items[ibutton_id(ib_id)] = {"user": user, "uid": ldap_uid, "paired": time.time()}
        self._save()

    def unpair(self, ib_id: str) -> bool:
        if self.items.pop(ibutton_id(ib_id), None) is None:
            return False
        self._save()
        return True
