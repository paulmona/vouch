"""Settings: the config file (agents, leak check, MQTT) and fixed paths."""
from __future__ import annotations

import ipaddress
import logging
import os
import pwd
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("credbroker")

SOCKET_PATH = os.environ.get("CREDBROKER_SOCKET", "/run/credbroker/broker.sock")
# The same agents, speaking HTTP: API calls made through the broker (proxy.py).
API_SOCKET_PATH = os.environ.get("CREDBROKER_API_SOCKET", "/run/credbroker/api.sock")
SOCKET_GROUP = "credbroker-clients"
DB_PATH = os.environ.get("CREDBROKER_DB", "/var/lib/credbroker/broker.db")
CONFIG_FILE = Path(os.environ.get("CREDBROKER_CONFIG", "/etc/credbroker/config.toml"))
VOUCH_SOCKET = os.environ.get("CREDBROKER_VOUCH_SOCKET", "/run/vouch/broker.sock")
# What the port guard says it is enforcing: "port uid" per line. Empty turns the check off,
# for a machine that restricts the DevTools ports some other way.
GUARD_STATE = os.environ.get("CREDBROKER_GUARD_STATE", "/run/vouch-browser/guarded")
# The admin page's account: a user name and an Argon2 hash of its password. Written by root with
# `credbroker admin set-password`, read by the broker, and never readable by an agent.
ADMIN_FILE = os.environ.get("CREDBROKER_ADMIN_FILE", "/etc/credbroker/admin.json")

FIELDS = {"op_token_key": str, "cdp_port": int, "api_port": int, "admin": bool}
LEAKCHECK_FIELDS = {"roots": list, "canary_file": str}
MQTT_FIELDS = {"url": str, "event_topic": str, "status_topic": str, "ha_discovery": bool}
ADMIN_FIELDS = {"enabled": bool, "listen": str, "tls_cert": str, "tls_key": str, "origin": str}


@dataclass(frozen=True)
class Agent:
    name: str
    uid: int
    admin: bool = False
    op_token_key: str | None = None
    cdp_port: int | None = None
    # Where the broker takes this agent's API calls over TCP, on 127.0.0.1. Whoever connects to it is
    # taken to be this agent, so it is served only while the port guard keeps everyone else off it.
    api_port: int | None = None


@dataclass(frozen=True)
class Leakcheck:
    """Where the daily leak check looks. `roots` are paths or globs."""
    roots: tuple[str, ...] = ("/home/*/.claude", "/var/lib/credbroker")
    canary_file: str | None = None


@dataclass(frozen=True)
class Mqtt:
    """Where events and the heartbeat are published. Off unless `url` is set."""
    url: str | None = None
    event_topic: str = "credbroker/events"
    status_topic: str = "credbroker/status"
    ha_discovery: bool = False


@dataclass(frozen=True)
class AdminPage:
    """The web page for managing API grants. On this machine only unless `listen` says otherwise."""
    enabled: bool = True
    listen: str = "127.0.0.1:8377"
    tls_cert: str | None = None
    tls_key: str | None = None
    # The address the page is opened at when something in front of the broker serves it (a reverse
    # proxy with TLS): "https://vouch-admin.example". Requests for any other address are refused.
    origin: str | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, _, port = self.listen.rpartition(":")
        return host.strip("[]"), int(port)


@dataclass(frozen=True)
class GrantChanges:
    """What happens when an API grant is added, changed or removed, from the admin page or the command line."""
    notify_grant_changes: bool = True  # tell the owner's phones of each change
    require_phone_for_grant_changes: bool = False  # hold each change until the owner approves it on a phone


@dataclass(frozen=True)
class Config:
    agents: dict[int, Agent]  # keyed by uid
    leakcheck: Leakcheck = field(default_factory=Leakcheck)
    mqtt: Mqtt = field(default_factory=Mqtt)
    admin: AdminPage = field(default_factory=AdminPage)
    grants: GrantChanges = field(default_factory=GrantChanges)


def _checked(path: Path, where: str, given: dict, fields: dict[str, type]) -> dict:
    """Refuse a field that is not known or not of its kind. `admin = "false"` must not read as yes."""
    if not isinstance(given, dict):
        raise ValueError(f"{path}: {where} must be a table")
    if extra := set(given) - set(fields):
        raise ValueError(f"{path}: {where}: unknown field(s) {sorted(extra)}")
    for key, value in given.items():
        kind = fields[key]
        # In Python true is also the number 1: a port must be a number and nothing else.
        if type(value) is not kind:
            raise ValueError(f"{path}: {where}.{key} must be {NAMES[kind]}, without quotes"
                             if kind in (bool, int) else f"{path}: {where}.{key} must be {NAMES[kind]}")
    return given


NAMES = {bool: "true or false", int: "a whole number", str: "text in quotes", list: "a list"}


def load(path: Path = CONFIG_FILE) -> Config:
    """Read the config file. A listed user that does not exist on this host is skipped."""
    try:
        with open(path, "rb") as f:
            table = tomllib.load(f)
    except FileNotFoundError:
        raise SystemExit(f"credbroker: no config file at {path} (set CREDBROKER_CONFIG to use another path)") from None
    if extra := set(table) - {"agents", "leakcheck", "mqtt", "admin", "grants"}:
        raise ValueError(f"{path}: unknown table(s) {sorted(extra)}")
    agents: dict[int, Agent] = {}
    for name, a in table.get("agents", {}).items():
        _checked(path, f"agents.{name}", a, FIELDS)
        try:
            uid = pwd.getpwnam(name).pw_uid
        except KeyError:
            log.warning("agents.%s: no such user on this host, skipped", name)
            continue
        if uid in agents:
            # The broker knows a caller by its uid alone. Two names for one would each get the other's grants.
            raise ValueError(f"{path}: agents.{name} and agents.{agents[uid].name} are the same unix user (uid {uid})")
        agents[uid] = Agent(name=name, uid=uid, **a)
    lc = _checked(path, "leakcheck", table.get("leakcheck", {}), LEAKCHECK_FIELDS)
    if "roots" in lc:
        if not all(type(r) is str for r in lc["roots"]):
            raise ValueError(f"{path}: leakcheck.roots must be a list of text in quotes")
        lc = {**lc, "roots": tuple(lc["roots"])}
    mq = _checked(path, "mqtt", table.get("mqtt", {}), MQTT_FIELDS)
    if "url" in mq and not mq["url"].startswith(("mqtt://", "mqtts://")):
        raise ValueError(f"{path}: mqtt.url must start with mqtts:// (TLS) or mqtt://")
    page = _admin(path, _checked(path, "admin", table.get("admin", {}), ADMIN_FIELDS))
    # An API port is an identity. Two agents on one, or one that is also a browser's or the admin page's, is neither's.
    taken: dict[int, str] = {page.address[1]: "the admin page"} if page.enabled else {}
    for a in agents.values():
        if a.cdp_port is not None:
            taken.setdefault(a.cdp_port, f"agents.{a.name}.cdp_port")
    for a in agents.values():
        if a.api_port is None:
            continue
        if not 1024 <= a.api_port <= 65535:
            raise ValueError(f"{path}: agents.{a.name}.api_port must be between 1024 and 65535")
        if a.api_port in taken:
            raise ValueError(f"{path}: agents.{a.name}.api_port {a.api_port} is already {taken[a.api_port]}")
        taken[a.api_port] = f"agents.{a.name}.api_port"
    changes = _checked(path, "grants", table.get("grants", {}), {"notify_grant_changes": bool, "require_phone_for_grant_changes": bool})
    return Config(agents, Leakcheck(**lc), Mqtt(**mq), page, GrantChanges(**changes))


def _admin(path: Path, given: dict) -> AdminPage:
    page = AdminPage(**given)
    try:
        host, port = page.address
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        raise ValueError(f'{path}: admin.listen must be an IP address and a port, like "127.0.0.1:8377"') from None
    if not 0 < port < 65536:
        raise ValueError(f"{path}: admin.listen: the port must be between 1 and 65535")
    if bool(page.tls_cert) != bool(page.tls_key):
        raise ValueError(f"{path}: admin.tls_cert and admin.tls_key go together")
    # The password crosses whatever network the page is served to.
    if not loopback and not page.tls_cert:
        raise ValueError(f"{path}: admin.listen is not this machine only, so it needs admin.tls_cert and admin.tls_key. "
                         "Or keep it on 127.0.0.1 and put a reverse proxy with TLS in front of it")
    if page.origin is not None:
        u = urlsplit(page.origin)
        if u.scheme != "https" or not u.netloc or u.path or u.query or u.fragment or "@" in u.netloc:
            raise ValueError(f'{path}: admin.origin must be an https address with no path, like "https://vouch-admin.example"')
    return page
