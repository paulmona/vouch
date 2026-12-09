"""Where API keys are kept. A grant names its key by reference, and the reference's scheme picks the store.

A store is any package that registers a factory under the entry-point group
`credbroker.secret_stores`, named for its scheme. The factory is called once, at
startup, with a `Context`, and returns an object with `check` and `resolve`.
1Password (`op://`) and HashiCorp Vault (`vault://`) are registered by this
package the same way.

No message or log line here carries a secret's value, and a store must keep to that.
"""
from __future__ import annotations

import asyncio
import http.client
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Protocol

from . import vault
from .onepw import _connect

log = logging.getLogger("credbroker")

GROUP = "credbroker.secret_stores"
TTL = 60  # how long a key that was read is kept, in memory only
CHECK_TTL = 60  # how long "this key can be read" is believed
FAIL_TTL = 15  # and "it cannot"
STORE_TIMEOUT = 20  # for one read of a store
LIST_TTL = 300  # 1Password allows 1,000 requests a day across every token


class SecretError(Exception):
    """`code`: bad_ref | no_store | not_found | no_field | denied | unreachable. The text is safe to show and to log."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SecretStore(Protocol):
    async def check(self, agent: str, ref: str) -> None:
        """Raise SecretError unless `agent` could be given the secret at `ref` right now. Returns nothing."""

    async def resolve(self, agent: str, ref: str) -> str:
        """The secret's value, or SecretError."""


@dataclass(frozen=True)
class Context:
    """What a store is built from."""
    tokens: Mapping[str, str] = field(default_factory=dict, repr=False)  # agent name -> its 1Password token
    secrets: Mapping[str, str] = field(default_factory=dict, repr=False)  # the broker's own startup secrets
    env: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)


@dataclass(frozen=True)
class Entry:
    """One line of what a store holds, for whoever is choosing a key: a name, and never a value."""
    label: str
    ref: str  # where to look next, or the finished reference when `final`
    final: bool = False
    note: str = ""


def scheme_of(ref: str) -> str:
    m = re.match(r"([a-z][a-z0-9+.-]*)://", ref) if isinstance(ref, str) else None
    if not m:
        raise SecretError("bad_ref", "a secret reference starts with its store, like op:// or vault://")
    return m.group(1)


def load(ctx: Context, found=None) -> dict[str, SecretStore]:
    """Every installed store, by scheme. One that fails to start is left out and logged."""
    stores: dict[str, SecretStore] = {}
    for ep in found if found is not None else entry_points(group=GROUP):
        if ep.name in stores:
            raise ValueError(f"two installed packages both provide the secret store {ep.name}://")
        try:
            stores[ep.name] = ep.load()(ctx)
        except Exception as e:
            log.error("secret store %s:// did not start: %s", ep.name, type(e).__name__)
    return stores


class Secrets:
    """The stores behind one door, with a short memory so a busy agent does not read the store on every call."""

    def __init__(self, stores: Mapping[str, SecretStore], clock: Callable[[], float] = time.monotonic):
        self._stores = stores
        self._clock = clock
        self._kept: dict[tuple[str, str], tuple[float, str]] = {}
        # What check last found, and when: None, or the error it raised.
        self._checked: dict[tuple[str, str], tuple[float, SecretError | None]] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _store(self, ref: str) -> SecretStore:
        scheme = scheme_of(ref)
        if scheme not in self._stores:
            raise SecretError("no_store", f"no secret store is installed for {scheme}://")
        return self._stores[scheme]

    @staticmethod
    async def _timed(read):
        """A store that does not answer must not hold a call, and the prompt behind it, for good."""
        try:
            return await asyncio.wait_for(read, STORE_TIMEOUT)
        except TimeoutError:
            raise SecretError("unreachable", "the secret store did not answer in time") from None

    def _sweep(self) -> None:
        """Nothing is kept past its time, a key least of all, whether or not it is asked for again."""
        now = self._clock()
        for key in [k for k, (at, _) in self._kept.items() if now - at >= TTL]:
            del self._kept[key]
        for key in [k for k, (at, error) in self._checked.items() if now - at >= (FAIL_TTL if error else CHECK_TTL)]:
            del self._checked[key]
        for key in [k for k, lock in self._locks.items() if not lock.locked() and k not in self._kept and k not in self._checked]:
            del self._locks[key]

    def shape(self, ref: str) -> None:
        """Raises SecretError unless `ref` names an installed store and is written the way that store
        reads one. Asks no store for anything: a reference that passes may still name nothing."""
        parse = getattr(self._store(ref), "parse", None)
        if parse:
            parse(ref)

    async def check(self, agent: str, ref: str) -> None:
        """Raises SecretError unless the key could be read just now. What the store said is remembered
        for a minute, or for a quarter of one if it said no, so that calls which are going to be
        refused anyway cannot spend the store's request limit: 1Password allows 1,000 a day."""
        store, key = self._store(ref), (agent, ref)
        async with self._locks.setdefault(key, asyncio.Lock()):
            self._sweep()
            if key in self._checked:
                error = self._checked[key][1]
                if error:
                    raise SecretError(error.code, str(error))
                return
            try:
                await self._timed(store.check(agent, ref))
            except SecretError as e:
                self._checked[key] = (self._clock(), e)
                raise
            self._checked[key] = (self._clock(), None)

    async def resolve(self, agent: str, ref: str) -> str:
        store, key = self._store(ref), (agent, ref)
        async with self._locks.setdefault(key, asyncio.Lock()):
            self._sweep()
            if key in self._kept:
                return self._kept[key][1]
            try:
                value = await self._timed(store.resolve(agent, ref))
                if not isinstance(value, str) or not value:
                    raise SecretError("no_field", "the secret is empty")
            except SecretError as e:
                self._checked[key] = (self._clock(), e)  # the next check need not ask the store to learn the same
                raise
            self._kept[key] = (self._clock(), value)
            return value

    async def browse(self, agent: str, at: str) -> list[Entry]:
        """The names under `at` ("op://", "op://Vault", "vault://mount/folder/"), as `agent` sees them."""
        store = self._store(at)
        if not hasattr(store, "browse"):
            raise SecretError("no_store", f"the {scheme_of(at)}:// store cannot be listed. Type the reference instead")
        return await self._timed(store.browse(agent, at))

    def known(self, agent: str, ref: str) -> bool:
        """True while a value read for this agent and reference is still kept: it was readable moments ago."""
        kept = self._kept.get((agent, ref))
        return bool(kept) and self._clock() - kept[0] < TTL

    def forget(self, ref: str | None = None) -> None:
        """Drop what is kept: everything, or everything for one reference (its grant was removed or changed)."""
        for kept in (self._kept, self._checked):
            for key in [k for k in kept if ref is None or k[1] == ref]:
                del kept[key]


class OnePasswordStore:
    """op://<vault>/<item>/<field>, read with the calling agent's own service account.

    An agent can only be given what its own account can read, whatever a grant says.
    Vault and item are matched by name or by id; the field by its label or id.
    """

    def __init__(self, ctx: Context, connect=_connect, clock: Callable[[], float] = time.monotonic):
        self._tokens = ctx.tokens
        self._connect = connect
        self._clock = clock
        self._clients: dict[str, object] = {}
        self._vaults: dict[str, list] = {}
        self._items: dict[tuple[str, str], tuple[float, list]] = {}
        self._starting: dict[str, asyncio.Lock] = {}

    @staticmethod
    def parse(ref: str) -> tuple[str, str, str]:
        parts = ref.removeprefix("op://").split("/")
        if not ref.startswith("op://") or len(parts) != 3 or not all(p and p == p.strip() for p in parts):
            raise SecretError("bad_ref", "a 1Password reference is op://<vault>/<item>/<field>")
        return parts[0], parts[1], parts[2]

    @staticmethod
    def _one(found: list, what: str, name: str):
        ids = [x for x in found if x.id == name]
        named = ids or [x for x in found if x.title == name]
        if not named:
            raise SecretError("not_found", f"1Password: no {what} named {name!r} that this agent's account can read")
        if len(named) > 1:
            raise SecretError("not_found", f"1Password: more than one {what} is named {name!r}; use its id")
        return named[0]

    async def _item(self, agent: str, vault_name: str | None, item_name: str | None):
        """The agent's vaults, or the items of one, or one item whole: whichever the names given reach."""
        if agent not in self._tokens:
            raise SecretError("denied", f"{agent} has no 1Password service account")
        try:
            # One at a time for an agent: its first calls, for several keys at once, would otherwise
            # each sign in and each list the vaults and the items.
            async with self._starting.setdefault(agent, asyncio.Lock()):
                if agent not in self._clients:
                    self._clients[agent] = await self._connect(self._tokens[agent])
                client = self._clients[agent]
                if agent not in self._vaults:
                    self._vaults[agent] = await client.vaults.list()
                if vault_name is None:
                    return self._vaults[agent]
                v = self._one(self._vaults[agent], "vault", vault_name)
                listed = self._items.get((agent, v.id))
                if not listed or self._clock() - listed[0] >= LIST_TTL:
                    listed = (self._clock(), [o for o in await client.items.list(v.id)
                                              if getattr(o.state, "value", o.state) == "active"])
                    self._items[agent, v.id] = listed
            if item_name is None:
                return listed[1]
            try:
                overview = self._one(listed[1], "item", item_name)
            except SecretError:
                self._items.pop((agent, v.id), None)  # it may have been added since: look again next time
                raise
            return await client.items.get(v.id, overview.id)
        except SecretError:
            raise
        except Exception as e:
            # The SDK's own text is not passed on: nothing says it can never quote what it read.
            raise SecretError("unreachable", f"1Password could not be read: {type(e).__name__}") from None

    @staticmethod
    def _names(found: list) -> list[tuple[str, str, object]]:
        """(what to show, what to write in a reference, the thing) for each: its name where that is enough
        to find it again, and its id where the name is shared, or could not be written in a reference."""
        titles = [x.title for x in found]
        ids = {x.id for x in found}
        return sorted(((x.title or x.id, x.title if x.title and "/" not in x.title and x.title == x.title.strip()
                        and titles.count(x.title) == 1 and x.title not in ids - {x.id} else x.id, x) for x in found),
                      key=lambda three: three[0].casefold())

    async def browse(self, agent: str, at: str) -> list[Entry]:
        """Vaults, then items, then the names of an item's fields. An item is read whole to learn
        its field names, as 1Password gives no other way, and only the names leave this function."""
        parts = at.removeprefix("op://").split("/") if at != "op://" else []
        if not at.startswith("op://") or len(parts) > 2 or not all(p and p == p.strip() for p in parts):
            raise SecretError("bad_ref", "a 1Password reference is op://<vault>/<item>/<field>")
        found = await self._item(agent, *parts, *[None] * (2 - len(parts)))
        if len(parts) < 2:
            return [Entry(label, f"{at}/{name}" if parts else f"op://{name}") for label, name, _ in self._names(found)]
        return [Entry(label, f"{at}/{name}", True, str(getattr(getattr(f, "field_type", ""), "value", getattr(f, "field_type", ""))))
                for label, name, f in self._names([f for f in found.fields if f.value])]

    async def _read(self, agent: str, ref: str) -> str:
        vault_name, item_name, field_name = self.parse(ref)
        item = await self._item(agent, vault_name, item_name)
        fields = [f for f in item.fields if f.id == field_name] or [f for f in item.fields if f.title == field_name]
        if len(fields) != 1 or not fields[0].value:
            why = "more than one field is" if len(fields) > 1 else "no field with a value is"
            raise SecretError("no_field", f"1Password: {why} named {field_name!r} in {item_name!r}")
        return fields[0].value

    async def check(self, agent: str, ref: str) -> None:
        await self._read(agent, ref)

    async def resolve(self, agent: str, ref: str) -> str:
        return await self._read(agent, ref)


class VaultStore:
    """vault://<mount>/<path>#<field>, a KV v2 secret read with the broker's AppRole.

    Every agent's grants read through the one AppRole, so its Vault policy is what
    limits the broker. Each read logs in, reads and revokes its token.
    """

    REF = re.compile(r"vault://([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)#([A-Za-z0-9_.-]+)")

    AT = re.compile(r"vault://([A-Za-z0-9_-]+)/((?:[A-Za-z0-9_.-]+/)*)([A-Za-z0-9_.-]+)?")
    NAME = re.compile(r"[A-Za-z0-9_.-]+")

    def __init__(self, ctx: Context, read=vault.read_kv, names=vault.list_kv):
        self._addr = ctx.env.get("VAULT_ADDR")
        self._creds = Path(ctx.env.get("CREDBROKER_VAULT_CREDS", Path.home() / ".vault-creds"))
        self._read_kv = read
        self._list_kv = names

    @classmethod
    def parse(cls, ref: str) -> tuple[str, str]:
        m = cls.REF.fullmatch(ref)
        if not m or any(set(part) == {"."} for part in m.group(2).split("/")):
            raise SecretError("bad_ref", "a Vault reference is vault://<mount>/<path>#<field>")
        return f"{m.group(1)}/data/{m.group(2)}", m.group(3)

    async def _ask(self, call, path: str):
        if not self._addr:
            raise SecretError("unreachable", "Vault is not set up for the broker: VAULT_ADDR is not set")
        try:
            return await asyncio.to_thread(call, self._addr, path, self._creds)
        except vault.VaultError as e:
            if e.status == 404:
                raise SecretError("not_found", "Vault: no secret at that path") from None
            if e.status == 403:
                raise SecretError("denied", "Vault: the broker's AppRole may not read that path") from None
            raise SecretError("unreachable", "Vault could not be read: " + (f"HTTP {e.status}" if e.status else "no answer")) from None
        except (OSError, KeyError, TypeError, ValueError, http.client.HTTPException) as e:
            raise SecretError("unreachable", f"Vault could not be read: {type(e).__name__}") from None

    async def browse(self, agent: str, at: str) -> list[Entry]:
        """`vault://mount/folder/` lists what is in a folder; `vault://mount/path` the names of a secret's
        fields. Vault has no list of mounts the broker may be assumed to read, so the mount is typed."""
        m = self.AT.fullmatch(at)
        if not m or any(set(part) == {"."} for part in (m.group(2) + (m.group(3) or "")).split("/") if part):
            raise SecretError("bad_ref", "to look in Vault, give a mount and a folder, like vault://secret/apis/")
        mount, folder, leaf = m.group(1), m.group(2), m.group(3)
        if leaf is None:
            keys = await self._ask(self._list_kv, f"{mount}/metadata/{folder}".rstrip("/"))
            return [Entry(k, at + k) for k in sorted(keys, key=str.casefold)
                    if self.NAME.fullmatch(k.removesuffix("/")) and set(k.removesuffix("/")) != {"."}]
        data = await self._ask(self._read_kv, f"{mount}/data/{folder}{leaf}")
        return [Entry(k, f"{at}#{k}", True) for k in sorted(data if isinstance(data, dict) else (), key=str.casefold)
                if isinstance(data[k], str) and data[k] and self.NAME.fullmatch(k)]

    async def _read(self, ref: str) -> str:
        path, name = self.parse(ref)
        data = await self._ask(self._read_kv, path)
        value = data.get(name) if isinstance(data, dict) else None
        if not isinstance(value, str) or not value:
            raise SecretError("no_field", f"Vault: the secret has no text field named {name!r}")
        return value

    async def check(self, agent: str, ref: str) -> None:
        await self._read(ref)

    async def resolve(self, agent: str, ref: str) -> str:
        return await self._read(ref)
