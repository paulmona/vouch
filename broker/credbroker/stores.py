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
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _store(self, ref: str) -> SecretStore:
        scheme = scheme_of(ref)
        if scheme not in self._stores:
            raise SecretError("no_store", f"no secret store is installed for {scheme}://")
        return self._stores[scheme]

    async def check(self, agent: str, ref: str) -> None:
        await self._store(ref).check(agent, ref)

    async def resolve(self, agent: str, ref: str) -> str:
        store, key = self._store(ref), (agent, ref)
        async with self._locks.setdefault(key, asyncio.Lock()):
            kept = self._kept.get(key)
            if kept and self._clock() - kept[0] < TTL:
                return kept[1]
            self._kept.pop(key, None)
            value = await store.resolve(agent, ref)
            if not isinstance(value, str) or not value:
                raise SecretError("no_field", "the secret is empty")
            self._kept[key] = (self._clock(), value)
            return value

    def known(self, agent: str, ref: str) -> bool:
        """True while a value read for this agent and reference is still kept: it was readable moments ago."""
        kept = self._kept.get((agent, ref))
        return bool(kept) and self._clock() - kept[0] < TTL

    def forget(self) -> None:
        self._kept.clear()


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

    async def _read(self, agent: str, ref: str) -> str:
        vault_name, item_name, field_name = self.parse(ref)
        if agent not in self._tokens:
            raise SecretError("denied", f"{agent} has no 1Password service account")
        try:
            if agent not in self._clients:
                self._clients[agent] = await self._connect(self._tokens[agent])
            client = self._clients[agent]
            if agent not in self._vaults:
                self._vaults[agent] = await client.vaults.list()
            v = self._one(self._vaults[agent], "vault", vault_name)
            listed = self._items.get((agent, v.id))
            if not listed or self._clock() - listed[0] >= LIST_TTL:
                listed = (self._clock(), [o for o in await client.items.list(v.id)
                                          if getattr(o.state, "value", o.state) == "active"])
                self._items[agent, v.id] = listed
            try:
                overview = self._one(listed[1], "item", item_name)
            except SecretError:
                self._items.pop((agent, v.id), None)  # it may have been added since: look again next time
                raise
            item = await client.items.get(v.id, overview.id)
        except SecretError:
            raise
        except Exception as e:
            # The SDK's own text is not passed on: nothing says it can never quote what it read.
            raise SecretError("unreachable", f"1Password could not be read: {type(e).__name__}") from None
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

    def __init__(self, ctx: Context, read=vault.read_kv):
        self._addr = ctx.env.get("VAULT_ADDR")
        self._creds = Path(ctx.env.get("CREDBROKER_VAULT_CREDS", Path.home() / ".vault-creds"))
        self._read_kv = read

    @classmethod
    def parse(cls, ref: str) -> tuple[str, str]:
        m = cls.REF.fullmatch(ref)
        if not m or any(set(part) == {"."} for part in m.group(2).split("/")):
            raise SecretError("bad_ref", "a Vault reference is vault://<mount>/<path>#<field>")
        return f"{m.group(1)}/data/{m.group(2)}", m.group(3)

    async def _read(self, ref: str) -> str:
        path, name = self.parse(ref)
        if not self._addr:
            raise SecretError("unreachable", "Vault is not set up for the broker: VAULT_ADDR is not set")
        try:
            data = await asyncio.to_thread(self._read_kv, self._addr, path, self._creds)
        except vault.VaultError as e:
            if e.status == 404:
                raise SecretError("not_found", "Vault: no secret at that path") from None
            if e.status == 403:
                raise SecretError("denied", "Vault: the broker's AppRole may not read that path") from None
            raise SecretError("unreachable", "Vault could not be read: " + (f"HTTP {e.status}" if e.status else "no answer")) from None
        except (OSError, KeyError, TypeError, ValueError) as e:
            raise SecretError("unreachable", f"Vault could not be read: {type(e).__name__}") from None
        value = data.get(name) if isinstance(data, dict) else None
        if not isinstance(value, str) or not value:
            raise SecretError("no_field", f"Vault: the secret has no text field named {name!r}")
        return value

    async def check(self, agent: str, ref: str) -> None:
        await self._read(ref)

    async def resolve(self, agent: str, ref: str) -> str:
        return await self._read(ref)
