"""Changes to API grants: the owner's phones are told of each one, and can be asked first.

The admin page is protected by a password and nothing else. A notice on the
phone for every change is how the owner learns of one they did not make, such
as a grant pointed at another server to collect its key. Two settings in the
broker's config.toml, which only root can write:

    [grants]
    notify_grant_changes = true               # tell the phones of each change
    require_phone_for_grant_changes = false   # hold each change until the owner approves it on a phone

Every change goes through here, from the admin page and from `credbroker grant`
alike. A change that waits for the phone is kept in this process and nowhere
else: the proxy reads grants from the database, so it never sees one that was
not approved.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from . import config
from .approval import ApprovalError, VouchApprovals
from .grants import Grant
from .store import Stale, Store

log = logging.getLogger("credbroker")

MAX_WAITING = 10  # changes waiting on the phone at once
KEPT = 20  # ended ones the admin page still lists


class Dropped(Exception):
    """A change that was not made, in words for whoever asked for it."""


@dataclass
class Held:
    """A change that waits, or waited, for the owner's answer."""
    id: str
    name: str
    change: str  # added | changed | removed
    who: str
    asked_at: str
    state: str = "waiting"  # waiting | made | dropped
    note: str = ""


def _auth(g: Grant) -> str:
    words = f"Basic sign-in as {g.username}" if g.basic else f"{g.header.partition(':')[0]} header"
    return words if len(words) <= 100 else words[:99] + "…"


def snapshot(g: Grant | None) -> dict | None:
    """A grant as Vouch shows it (GrantSnapshot in api/broker.yaml). The key's reference, never the key."""
    return g and {"description": g.description, "upstream": g.upstream, "secret_ref": g.secret, "auth": _auth(g),
                  "agents": list(g.agents), "forward": list(g.forward), "rules": [{"name": r.name, "matches": list(r.match), "longest": r.longest} for r in g.rules]}


class Changes:
    def __init__(self, store: Store, vouch: VouchApprovals | None = None, policy: config.GrantChanges | None = None,
                 forget: Callable[[str], None] | None = None):
        self.store, self.vouch, self.policy = store, vouch, policy or config.GrantChanges()
        self._forget = forget  # drops a key the broker has in memory, when its grant no longer names it
        self.held: list[Held] = []
        self._tasks: set[asyncio.Task] = set()

    @property
    def waiting(self) -> list[Held]:
        return [h for h in self.held if h.state == "waiting"]

    async def save(self, g: Grant, who: str, wait: bool = True) -> str | None:
        """Add or replace a grant that grants.check has passed. Returns 'added' or 'changed', None when
        nothing differs, or 'asked' when `wait` is false and the phone is being asked. Raises Dropped."""
        return await self._change(g.name, self.store.api_grant(g.name), g, who, wait)

    async def remove(self, name: str, who: str, wait: bool = True) -> str | None:
        """'removed', 'asked', or None when there is no such grant. Raises Dropped."""
        return await self._change(name, self.store.api_grant(name), None, who, wait)

    async def _change(self, name: str, before: Grant | None, after: Grant | None, who: str, wait: bool) -> str | None:
        if before == after:
            return None
        kind = "added" if before is None else "removed" if after is None else "changed"
        detail = {"change": kind, "grant_name": name, "before": snapshot(before), "after": snapshot(after)}
        if not self.policy.require_phone_for_grant_changes:
            self._make(name, before, after, who)
            if self.policy.notify_grant_changes:
                telling = asyncio.to_thread(self.tell, detail, who)
                if wait:
                    await telling
                else:
                    self._later(telling)
            return kind
        if self.vouch is None:
            raise Dropped("a change needs approval on the phone, and this broker has no way to ask")
        if any(h.name == name for h in self.waiting):
            raise Dropped(f"a change to {name} is already waiting for approval on the phone")
        if len(self.waiting) >= MAX_WAITING:
            raise Dropped("too many changes are waiting for approval on the phone")
        held = Held("gch_" + secrets.token_hex(12), name, kind, who, datetime.now(UTC).isoformat(timespec="seconds"))
        ended = [h for h in self.held if h.state != "waiting"]
        self.held = [h for h in self.held if h.state == "waiting" or h in ended[-KEPT:]] + [held]
        deciding = self._decide(held, before, after, who, detail)
        if wait:
            await deciding
            return kind
        self._later(self._quietly(deciding))
        return "asked"

    async def _decide(self, held: Held, before: Grant | None, after: Grant | None, who: str, detail: dict) -> None:
        """Ask, and make the change on a yes. Anything else drops it, and so does a grant that is no
        longer what the owner was shown as `before`."""
        try:
            try:
                answer = (await self.vouch.ask_grant_change(held.id, who, detail)).decision
            except ApprovalError as e:
                raise Dropped("no paired phone has an app that can show a change to a grant. Update the app"
                              if e.code == "no_capable_device" else f"the phone could not be asked ({e})") from None
            if answer != "once":
                raise Dropped("it was denied on the phone" if answer == "deny" else "nobody approved it on the phone in time")
            self._make(held.name, before, after, f"{who}, approved on the phone")
        except Dropped as e:
            held.state, held.note = "dropped", str(e)
            log.warning("grant %s: the change by %s was dropped: %s", held.name, who, e)
            raise
        except BaseException:
            held.state, held.note = "dropped", "the broker stopped before it was answered"
            raise
        held.state = "made"
        log.info("grant %s: the change by %s was approved on the phone and made", held.name, who)

    @staticmethod
    async def _quietly(deciding) -> None:
        try:
            await deciding
        except Dropped:
            pass  # recorded on the change, where the admin page shows it

    def _later(self, work) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _make(self, name: str, before: Grant | None, after: Grant | None, who: str) -> None:
        try:
            if after is None:
                self.store.remove_api_grant(name, who, was=before)
            else:
                self.store.save_api_grant(after, who, was=before)
        except Stale:
            raise Dropped(f"someone else changed {name} in the meantime. Look at it again") from None
        if self._forget and before and (after is None or after.secret != before.secret):
            self._forget(before.secret)

    def tell(self, detail: dict, who: str) -> None:
        """A notice on the owner's phones. The change is already made: a notice that cannot be sent is
        logged, and an alert with no detail is tried, so that a change Vouch will not show is not a silent one."""
        kind, name = detail["change"], detail["grant_name"]
        try:
            if self.vouch is None:
                raise ApprovalError("this broker has no Vouch socket")
            self.vouch.notice("gcn_" + secrets.token_hex(12), detail)
            return
        except ApprovalError as e:
            log.error("grant %s was %s by %s and the notice to the phone failed: %s", name, kind, who, e)
        try:
            if self.vouch is not None:
                self.vouch.alert("gca_" + secrets.token_hex(12), "warning", f"Grant {kind}: {name}",
                                 f"The grant {name} was {kind} on the broker by {who}. The change could not be shown here. "
                                 "See Changes on the broker's admin page, or run: credbroker grant history " + name)
        except ApprovalError as e:
            log.error("grant %s was %s by %s and the alert to the phone failed too: %s", name, kind, who, e)
