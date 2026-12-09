"""`credbroker grant ...`: manage API grants from the command line.

These commands open the broker's database themselves, so they work only for
root or the broker's own user. An agent cannot run them: it cannot read the file.
"""
from __future__ import annotations

import asyncio
import os
import pwd
import sqlite3
import sys
from pathlib import Path

from . import config, grants
from .approval import VouchApprovals
from .grantchanges import Changes, Dropped
from .grants import Grant, GrantError, untrusted_file
from .store import Store
from .stores import Context, SecretError, Secrets, load

USAGE = """usage: credbroker grant list
       credbroker grant show <name>
       credbroker grant export [<name> ...]            TOML, to standard output
       credbroker grant add [--no-check] <file>        new grants only; - reads standard input
       credbroker grant import [--no-check] <file>     adds, and replaces grants of the same name
       credbroker grant remove <name>
       credbroker grant history [<name>]

A grant is checked before it is saved, and its key must be readable for every
agent on it. --no-check saves without reading the key or the ca file.

The owner's phones are told of each change. With require_phone_for_grant_changes
in the broker's config, a change waits here until it is approved on a phone."""


class Refused(Exception):
    pass


def actor(env=os.environ) -> str:
    user = pwd.getpwuid(os.getuid()).pw_name
    # SUDO_USER is whatever the caller's environment says. It is kept as a note of who it was, never
    # as proof, and with nothing in it that could break a line of the history or hide in one.
    sudo = "".join(c for c in env.get("SUDO_USER", "") if c.isprintable() and not c.isspace())[:64]
    return f"{sudo} (sudo, command line)" if sudo and sudo != user else f"{user} (command line)"


def open_store(path: str | None = None) -> Store:
    path = path or config.DB_PATH
    # Never create it: a database made by root is one the broker cannot write.
    if not os.path.exists(path):
        raise Refused(f"no broker database at {path}. Start the broker once, or run this as root")
    if not os.access(path, os.R_OK | os.W_OK):
        raise Refused(f"cannot open {path}. Run this as root")
    try:
        return Store(path)
    except sqlite3.Error as e:
        raise Refused(f"cannot open {path}: {type(e).__name__}") from None


def _broker_uid() -> int:
    """The user the broker runs as: whoever owns its database."""
    try:
        return os.stat(config.DB_PATH).st_uid
    except OSError:
        return 0


def default_secrets() -> Secrets:
    from .bootstrap import load_secrets
    boot = load_secrets()
    agents = config.load().agents.values()
    tokens = {a.name: boot[a.op_token_key] for a in agents if a.op_token_key and a.op_token_key in boot}
    return Secrets(load(Context(tokens=tokens, secrets=boot)))


async def readable(g: Grant, secrets: Secrets) -> None:
    """The ca file is there and every agent on the grant could be given its key. Reads no value into view."""
    if g.ca and not (os.path.isfile(g.ca) and os.access(g.ca, os.R_OK)):
        raise Refused(f"{g.name}: no ca file that can be read at {g.ca}")
    if g.ca and (why := untrusted_file(g.ca, {os.geteuid(), _broker_uid()})):
        raise Refused(f"{g.name}: the ca file {g.ca} cannot be trusted: {why}")
    for agent in g.agents:
        try:
            await secrets.check(agent, g.secret)
        except SecretError as e:
            raise Refused(f"{g.name}: the key cannot be read for {agent}: {e}") from None


def default_changes(store: Store) -> Changes:
    """As the broker makes them: the settings from its config, the phone through Vouch's socket."""
    return Changes(store, VouchApprovals(config.VOUCH_SOCKET), config.load().grants)


def _make(store: Store, changes, work, names: list[str]) -> list[str]:
    """Each change in turn, through grantchanges: the phone is told, or asked first. One that is
    dropped does not stop the rest, and the command fails so that a script notices."""
    changes = changes(store)
    out, dropped = [], False
    for name in names:
        if changes.policy.require_phone_for_grant_changes:
            print(f"{name}: waiting for approval on the phone", file=sys.stderr)
        try:
            out.append(f"{name}: {asyncio.run(work(changes, name))}")
        except Dropped as e:
            dropped = True
            out.append(f"{name}: not changed: {e}")
    if dropped:
        raise Refused("\n".join(out))
    return out


def run(argv: list[str], store: Store, secrets=default_secrets, stdin=sys.stdin, who: str | None = None,
        changes=default_changes) -> list[str]:
    """One command. Returns the lines to print; raises Refused with what went wrong."""
    who = who or actor()
    match argv:
        case ["list"]:
            return [f"{g.name}\t{g.upstream}\t{', '.join(g.agents)}\t{len(g.rules)} rule{'s' * (len(g.rules) != 1)}"
                    for g in store.api_grants()]
        case ["show", name]:
            g = store.api_grant(name)
            if not g:
                raise Refused(f"no grant named {name}")
            return [grants.dump([g]).rstrip("\n")]
        case ["export", *names]:
            found = [store.api_grant(n) for n in names] if names else store.api_grants()
            if None in found:
                raise Refused(f"no grant named {names[found.index(None)]}")
            return [grants.dump(found).rstrip("\n")] if found else []
        case ["add" | "import" as verb, *rest] if rest and len(rest) <= 2:
            check = rest[0] != "--no-check"
            if len(rest) != (1 if check else 2):
                raise Refused(USAGE)
            source = rest[-1]
            try:
                text = stdin.read() if source == "-" else Path(source).read_text()
                new = grants.parse(text)
            except OSError as e:
                raise Refused(f"cannot read {source}: {type(e).__name__}") from None
            except GrantError as e:
                raise Refused(str(e)) from None
            if verb == "add" and (taken := [g.name for g in new if store.api_grant(g.name)]):
                raise Refused(f"already there: {', '.join(taken)}. Use import to replace")
            if check:
                vault = secrets()

                async def all_readable():
                    for g in new:
                        await readable(g, vault)
                asyncio.run(all_readable())
            by_name = {g.name: g for g in new}

            async def save(made: Changes, name: str) -> str:
                return await made.save(by_name[name], who) or "unchanged"
            return _make(store, changes, save, list(by_name))
        case ["remove", name]:
            if not store.api_grant(name):
                raise Refused(f"no grant named {name}")

            async def remove(made: Changes, name: str) -> str:
                return await made.remove(name, who) or "unchanged"
            return _make(store, changes, remove, [name])
        case ["history", *name] if len(name) <= 1:
            return [f"{c['ts']}\t{c['grant']}\t{c['change']}\t{c['actor']}" for c in store.api_grant_changes(*name)]
    raise Refused(USAGE)


def main(argv: list[str]) -> None:
    try:
        lines = run(argv, open_store())
    except Refused as e:
        sys.exit(str(e) if str(e).startswith("usage:") else f"credbroker grant: {e}")
    if lines:
        print("\n".join(lines))
