"""Asking the owner about an API call, and remembering what they allowed for longer than one call.

The proxy calls this with each call that matched a rule and whose key can be read.
It answers from an approval already in force, or asks the phone through Vouch. An
"Allow for 1 hour" or "Always allow" is kept in the broker's database for that
agent, that API and that rule, with a hash of the rule as it was shown. It ends
when the hour does, when it is revoked, or when the rule or its grant changes.
Nothing here grants anything without the phone.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from . import summary
from .approval import ApprovalError, VouchApprovals
from .grants import rule_hash
from .proxy import Call, Refusal
from .store import Store

log = logging.getLogger("credbroker")

TIMED = timedelta(hours=1)  # fixed: the phone says "Allow for 1 hour"


class ApiApprovals:
    def __init__(self, store: Store, vouch: VouchApprovals, clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.store, self.vouch, self._clock = store, vouch, clock
        # The prompt on the phone right now for an agent, API and rule. Later calls under the same
        # three wait for its answer instead of each putting a card of their own on the phone.
        self._asking: dict[tuple[str, str, str], asyncio.Future[str]] = {}

    def _in_force(self, key: tuple[str, str, str], shown: str) -> bool:
        a = self.store.api_approval(*key)
        if a is None:
            return False
        if a["rule_hash"] != shown:
            self.store.end_api(*key, by="grant changed")
            log.info("%s: approval for %s, rule %r ended: the grant changed", *key)
            return False
        if a["expires_at"] is not None and datetime.fromisoformat(a["expires_at"]) <= self._clock():
            self.store.end_api(*key, by="expired")
            return False
        return True

    async def __call__(self, call: Call) -> str:
        """standing, once, timed, always, deny or timeout. Raises Refusal when nobody could be asked."""
        key, shown = (call.agent, call.grant.name, call.rule.name), rule_hash(call.grant, call.rule)
        self.store.start_api_request(call.request_id, call.agent, urlsplit(call.grant.upstream).hostname or "?",
                                     call.reason or "", call.grant.name, call.rule.name, call.method, call.path[:2048])
        try:
            while True:
                if self._in_force(key, shown):
                    self.store.update_request(call.request_id, decision="standing")
                    return "standing"
                first = self._asking.get(key)
                if first is None:
                    return await self._ask(call, key, shown)
                # Shielded: this call being given up must not take the answer from the others waiting.
                answer = await asyncio.shield(first)
                if answer in ("deny", "timeout"):
                    self.store.update_request(call.request_id, decision=answer, result="denied" if answer == "deny" else "timeout")
                    return answer
                if answer == "unavailable":
                    raise Refusal(503, "approval_unavailable", "your owner could not be asked right now")
                # once: that call went and this one asks for itself. timed, always: in force now. gone: nobody answered.
        except Refusal as r:
            self.store.update_request(call.request_id, result=r.code)
            raise
        except asyncio.CancelledError:
            self.store.update_request(call.request_id, result="cancelled")
            raise

    async def _ask(self, call: Call, key: tuple[str, str, str], shown: str) -> str:
        try:
            card = summary.api_call(call)
        except summary.Unshowable as e:
            raise Refusal(400, "bad_request", f"your owner cannot be shown this call: {e}") from None
        mine = self._asking[key] = asyncio.get_running_loop().create_future()
        said = "gone"
        try:
            d = await self.vouch.ask_api(call.request_id, call.agent, urlsplit(call.grant.upstream).hostname or "",
                                         call.rule.longest, card)
            said = d.decision
            if said in ("timed", "always"):
                self.store.allow_api(*key, shown, said, self._until(d.decided_at) if said == "timed" else None, call.request_id)
                log.info("%s: %s, rule %r allowed %s", *key, "for one hour" if said == "timed" else "until revoked")
            self.store.update_request(call.request_id, decision=said, notify_ms=d.notify_ms, decide_ms=d.decide_ms,
                                      **({"result": "denied" if said == "deny" else "timeout"} if said in ("deny", "timeout") else {}))
            return said
        except ApprovalError as e:
            said = "unavailable"
            log.error("%s: %s: the owner could not be asked: %s", call.agent, call.grant.name, e)
            if e.code == "no_capable_device":
                raise Refusal(503, "approval_unavailable", "no paired phone has a version of the app that can show an API call. "
                                                           "Your owner needs to update it") from None
            raise Refusal(503, "approval_unavailable", "your owner could not be asked right now") from None
        finally:
            del self._asking[key]
            mine.set_result(said)

    def _until(self, decided_at: str | None) -> str:
        """An hour from when the owner answered, by Vouch's clock if it is believable, and never more than an hour from now."""
        now = self._clock()
        try:
            at = datetime.fromisoformat(decided_at.replace("Z", "+00:00")) if decided_at else now
            at = at if at.tzinfo else now
        except ValueError:
            at = now
        return (min(at, now) + TIMED).astimezone(UTC).isoformat(timespec="seconds")

    def finished(self, call: Call, status: int | None, code: str | None) -> None:
        """What became of a call that was allowed: the API's status, or why the broker did not pass an answer on."""
        self.store.update_request(call.request_id, status=status, result=code or "ok")
