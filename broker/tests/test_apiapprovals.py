"""Asking the phone about an API call, and what an hour or an "always" then covers."""
import asyncio
import dataclasses
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_proxy import GRANT, KEY, ME, Api, Env, api, ok, refused  # noqa: F401 - api is a fixture

from credbroker import client, grants
from credbroker.apiapprovals import ApiApprovals
from credbroker.approval import ApprovalError, Decision
from credbroker.config import Agent
from credbroker.grants import Grant, Rule
from credbroker.proxy import Call, Refusal
from credbroker.server import Broker
from credbroker.store import MIGRATIONS, Store

RESEARCH, ASSISTANT, OTHER = Agent("research", ME), Agent("assistant", ME + 1, admin=True), Agent("other", ME + 2)
T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
# Every rule may be allowed for as long as the phone offers.
OPEN = GRANT.replace('longest = "once"\n', "")


class Phone:
    """Stands in for Vouch and the owner: answers each request with the next of `says`."""

    def __init__(self, *says, wait=0.0):
        self.says, self.wait, self.asked, self.showing, self.most = list(says), wait, [], 0, 0

    async def ask_api(self, request_id, agent, site, longest, card):
        self.asked.append({"request_id": request_id, "agent": agent, "site": site, "longest": longest, "card": card})
        self.showing += 1
        self.most = max(self.most, self.showing)
        try:
            await asyncio.sleep(self.wait)
            said = self.says.pop(0) if len(self.says) > 1 else self.says[0]
            if isinstance(said, Exception):
                raise said
            return said if isinstance(said, Decision) else Decision(said, 5, 7)
        finally:
            self.showing -= 1


def setup(tmp_path, api, *says, toml=OPEN, wait=0.0, **kw):
    env = Env(tmp_path, api, toml=toml, **kw)
    env.now = [T0]
    env.phone = Phone(*says, wait=wait)
    env.asking = ApiApprovals(env.store, env.phone, clock=lambda: env.now[0])
    env.proxy.approve, env.proxy._finished = env.asking, env.asking.finished
    return env


def log_rows(env):
    return [dict(r) for r in env.store._q("SELECT * FROM requests ORDER BY rowid")]


# --- one call ---

def test_a_call_is_asked_about_then_made(tmp_path, api):
    env = setup(tmp_path, api, "once")
    status, _, _ = env.get("/api/items/7?page=2", extra=b"Vouch-Reason: weekly report\r\n")
    assert status == 200 and len(api.requests) == 1
    (asked,) = env.phone.asked
    assert (asked["agent"], asked["site"], asked["longest"]) == ("research", "127.0.0.1", "always")
    assert asked["card"] == {
        "title": "Read items 7", "api_name": "movies", "api_description": None, "rule_name": "read",
        "rule_matches": ["GET /api/**", "HEAD /api/**"], "method": "GET", "path": "/api/items/7", "query": "page=2",
        "reason": "weekly report", "body_rows": [], "body_rows_truncated": False, "raw": None}
    assert len(asked["request_id"]) == 16 and env.store.api_approvals() == []
    assert env.get()[0] == 200 and len(env.phone.asked) == 2  # once is once
    assert env.phone.asked[0]["request_id"] != env.phone.asked[1]["request_id"]


def test_the_rules_longest_is_what_the_phone_is_offered(tmp_path, api):
    env = setup(tmp_path, api, "once", toml=GRANT)
    env.get(method=b"POST", body=b'{"title": "Dune", "token": "abc"}', extra=b"Content-Type: application/json\r\n")
    (asked,) = env.phone.asked
    assert asked["longest"] == "once" and asked["card"]["title"] == "Send to items" and asked["card"]["rule_name"] == "write"
    assert asked["card"]["body_rows"] == [{"label": "title", "value": "Dune"}, {"label": "token", "value": "(hidden)"}]
    assert asked["card"]["raw"]["text"] == '{"title": "Dune", "token": "abc"}'


@pytest.mark.parametrize("said,status,code", [("deny", 403, "denied"), ("timeout", 504, "timeout")])
def test_no_and_no_answer(tmp_path, api, said, status, code):
    env = setup(tmp_path, api, said)
    refused(env.get(), status, code)
    assert api.requests == [] and env.keys.reads == 0 and env.store.api_approvals() == []


@pytest.mark.parametrize("error,says", [
    (ApprovalError("Vouch at /run/x: FileNotFoundError"), "could not be asked"),
    (ApprovalError("Vouch refused the request: HTTP 409 no_capable_device", "no_capable_device"), "update"),
    (ApprovalError("Vouch refused the request: HTTP 400 bad_request", "bad_request"), "could not be asked"),
])
def test_when_nobody_can_be_asked_the_call_is_not_made(tmp_path, api, error, says):
    env = setup(tmp_path, api, error)
    assert says in refused(env.get(), 503, "approval_unavailable")
    assert api.requests == [] and env.keys.reads == 0 and log_rows(env)[0]["result"] == "approval_unavailable"


def test_a_call_that_cannot_be_shown_is_refused_before_the_phone(tmp_path, api):
    env = setup(tmp_path, api, "always")
    assert "cannot be shown" in refused(env.get("/api/items?q=" + "a" * 2100), 400, "bad_request")
    assert env.phone.asked == [] and api.requests == []


# --- an hour, and always ---

def test_an_hour_covers_later_calls_and_then_it_is_asked_again(tmp_path, api):
    """Done when: a call under an active timed approval goes without a prompt, and asks again after the hour."""
    env = setup(tmp_path, api, "timed")
    assert env.get()[0] == 200 and len(env.phone.asked) == 1
    for minutes in (0, 1, 30, 59.9):
        env.now[0] = T0 + timedelta(minutes=minutes)
        assert env.get("/api/other/9")[0] == 200  # any path the rule covers
    assert len(env.phone.asked) == 1 and len(api.requests) == 5
    (a,) = env.store.api_approvals(at=env.now[0])
    assert a == {"agent": "research", "api": "movies", "rule": "read", "kind": "timed", "granted_at": a["granted_at"],
                 "expires_at": "2026-12-08T13:00:00+00:00"}
    env.now[0] = T0 + timedelta(hours=1)
    assert env.get()[0] == 200 and len(env.phone.asked) == 2  # the hour is up: asked again
    assert [r["decision"] for r in log_rows(env)] == ["timed", "standing", "standing", "standing", "standing", "timed"]


def test_always_covers_calls_until_it_is_revoked(tmp_path, api):
    env = setup(tmp_path, api, "always")
    for days in (0, 1, 400):
        env.now[0] = T0 + timedelta(days=days)
        assert env.get()[0] == 200
    assert len(env.phone.asked) == 1
    (a,) = env.store.api_approvals()
    assert (a["kind"], a["expires_at"]) == ("always", None)
    assert env.store.end_api("research", "movies", "read", by="research") and not env.store.end_api("research", "movies", "read", by="x")
    assert env.get()[0] == 200 and len(env.phone.asked) == 2


def test_an_approval_is_for_one_agent_one_api_and_one_rule(tmp_path, api):
    two = OPEN + OPEN.replace("apis.movies", "apis.shows")
    env = setup(tmp_path, api, "always", toml=two.replace('agents = ["research"]', 'agents = ["research", "other"]'),
                agents={ME: RESEARCH})
    assert env.get()[0] == 200 and len(env.phone.asked) == 1
    assert env.get(method=b"POST")[0] == 200 and len(env.phone.asked) == 2          # another rule
    assert env.get(host="shows")[0] == 200 and len(env.phone.asked) == 3            # another API
    env.proxy.agents = {ME: OTHER}
    assert env.get()[0] == 200 and len(env.phone.asked) == 4                        # another agent
    assert env.get()[0] == 200 and env.get(host="shows")[0] == 200 and len(env.phone.asked) == 5
    assert sorted((a["agent"], a["api"], a["rule"]) for a in env.store.api_approvals()) == [
        ("other", "movies", "read"), ("other", "shows", "read"), ("research", "movies", "read"), ("research", "movies", "write"),
        ("research", "shows", "read")]


def test_approvals_survive_a_restart(tmp_path, api):
    env = setup(tmp_path, api, "timed", "always")
    env.get()
    env.get(method=b"POST")
    again = setup(tmp_path, api, "deny")  # the same database, a new broker
    assert again.get()[0] == 200 and again.get(method=b"POST")[0] == 200 and again.phone.asked == []
    again.now[0] = T0 + timedelta(hours=2)
    refused(again.get(), 403, "denied")
    assert again.get(method=b"POST")[0] == 200


@pytest.mark.parametrize("decided,until", [
    ("2026-12-08T11:59:30.000Z", "2026-12-08T12:59:30+00:00"),   # the owner answered half a minute before the broker heard
    ("2026-12-08T06:59:30-05:00", "2026-12-08T12:59:30+00:00"),   # kept in UTC whatever zone it came in
    ("2026-12-08T12:30:00Z", "2026-12-08T13:00:00+00:00"),       # a clock ahead of the broker's never adds time
    ("2026-12-08T10:00:00Z", "2026-12-08T11:00:00+00:00"),       # an old answer is already over
    (None, "2026-12-08T13:00:00+00:00"), ("yesterday", "2026-12-08T13:00:00+00:00"), ("2026-12-08T11:59:30", "2026-12-08T13:00:00+00:00"),
])
def test_the_hour_runs_from_when_the_owner_answered_and_is_never_longer(tmp_path, api, decided, until):
    env = setup(tmp_path, api, Decision("timed", 1, 2, decided))
    env.get()
    row = env.store.api_approval("research", "movies", "read")
    assert row["expires_at"] == until and row["request_id"] == env.phone.asked[0]["request_id"]


# --- a change to the grant ends what was approved ---

def changed(env, **grant_fields):
    g = env.store.api_grant("movies")
    rules = grant_fields.pop("rules", None)
    env.store.save_api_grant(dataclasses.replace(g, **grant_fields, **({"rules": rules(g.rules)} if rules else {})), "test")


@pytest.mark.parametrize("change", [
    {"rules": lambda r: (dataclasses.replace(r[0], match=("GET /api/**", "HEAD /api/**", "GET /admin/**")), r[1])},   # the paths
    {"rules": lambda r: (dataclasses.replace(r[0], match=("GET /api/**",)), r[1])},
    {"rules": lambda r: (dataclasses.replace(r[0], longest="timed"), r[1])},
    {"upstream": "http://127.0.0.1:9"}, {"secret": "test://other"}, {"header": "Authorization: Bearer {secret}"},
    {"forward": ("X-Extra",)}, {"agents": ("someone-else",)},
    {"rules": lambda r: (dataclasses.replace(r[0], name="reads"), r[1])},
    {"rules": lambda r: (r[1],)},
])
def test_editing_a_rule_or_its_grant_ends_the_approval(tmp_path, api, change):
    """Done when: editing a rule's paths ends its standing approval."""
    env = setup(tmp_path, api, "always")
    assert env.get()[0] == 200 and env.get()[0] == 200 and len(env.phone.asked) == 1
    changed(env, **change)
    ended = env.store._q("SELECT ended_by FROM api_approvals")
    assert [r["ended_by"] for r in ended] == ["grant changed"] and env.store.api_approvals() == []


def test_a_change_elsewhere_leaves_the_approval(tmp_path, api):
    env = setup(tmp_path, api, "always")
    env.get()
    changed(env, description="Movies, renamed")
    changed(env, rules=lambda r: (r[0], dataclasses.replace(r[1], match=("POST /api/items",))))  # the other rule
    env.store.save_api_grant(dataclasses.replace(env.store.api_grant("movies"), name="another"), "test")
    assert len(env.store.api_approvals()) == 1 and env.get()[0] == 200 and len(env.phone.asked) == 1
    changed(env, rules=lambda r: (dataclasses.replace(r[0], match=("GET /api/**",)), r[1]))
    assert env.get()[0] == 200 and len(env.phone.asked) == 2  # asked again, for the rule as it now is


def test_a_grant_removed_and_put_back_does_not_bring_its_approval_back(tmp_path, api):
    env = setup(tmp_path, api, "always")
    env.get()
    g = env.store.api_grant("movies")
    env.store.remove_api_grant("movies", "test")
    # Ended with the removal itself, read straight from the table: the list would tidy it up and hide the difference.
    assert [r["ended_by"] for r in env.store._q("SELECT ended_by FROM api_approvals")] == ["grant changed"]
    env.store.save_api_grant(g, "test")  # exactly as it was, so the rule's hash is the same again
    assert env.get()[0] == 200 and len(env.phone.asked) == 2


def test_a_row_whose_hash_is_not_the_rules_is_not_believed(tmp_path, api):
    """Checked at each call as well, against the rule as it is: not only when a grant is saved."""
    env = setup(tmp_path, api, "deny")
    env.store.allow_api("research", "movies", "read", "0" * 64, "always", None, "by-hand")
    env.store.allow_api("research", "movies", "write", grants.rule_hash(*rule_of(env, "write")), "timed", "2026-12-08T11:00:00+00:00", "old")
    refused(env.get(), 403, "denied")
    refused(env.get(method=b"POST"), 403, "denied")
    assert [r["ended_by"] for r in env.store._q("SELECT ended_by FROM api_approvals ORDER BY id")] == ["grant changed", "expired"]


def rule_of(env, name):
    g = env.store.api_grant("movies")
    return g, next(r for r in g.rules if r.name == name)


# --- several calls at once ---

def at_once(env, n, path="/api/items"):
    async def client(connect):
        async def one(i):
            r, w = await connect()
            w.write(b"GET " + path.encode() + b"?n=%d HTTP/1.1\r\nHost: movies\r\n\r\n" % i)
            data = await asyncio.wait_for(r.read(-1), 20)
            w.close()
            return int(data.split()[1])
        return await asyncio.gather(*(one(i) for i in range(n)))
    return env.run(client)


@pytest.mark.parametrize("said", ["timed", "always"])
def test_ten_calls_at_once_under_one_rule_make_one_prompt(tmp_path, api, monkeypatch, said):
    """Done when: ten parallel calls under one rule produce one prompt."""
    monkeypatch.setattr("credbroker.proxy.MAX_PER_AGENT", 10)
    env = setup(tmp_path, api, said, wait=0.3)
    assert at_once(env, 10) == [200] * 10
    assert len(env.phone.asked) == 1 and len(api.requests) == 10
    assert sorted(r["decision"] for r in log_rows(env)) == sorted([said] + ["standing"] * 9)


def test_answered_once_only_the_first_goes_and_the_next_asks(tmp_path, api, monkeypatch):
    monkeypatch.setattr("credbroker.proxy.MAX_PER_AGENT", 10)
    env = setup(tmp_path, api, "once", wait=0.05)
    assert at_once(env, 5) == [200] * 5
    assert len(env.phone.asked) == 5 and env.phone.most == 1  # one card at a time, never five
    assert len({a["request_id"] for a in env.phone.asked}) == 5 and env.store.api_approvals() == []


@pytest.mark.parametrize("said,status", [("deny", 403), ("timeout", 504)])
def test_a_no_answers_every_call_that_was_waiting_on_it(tmp_path, api, monkeypatch, said, status):
    monkeypatch.setattr("credbroker.proxy.MAX_PER_AGENT", 10)
    env = setup(tmp_path, api, said, wait=0.3)
    assert at_once(env, 6) == [status] * 6
    assert len(env.phone.asked) == 1 and api.requests == []
    refused(env.get(), status, "denied" if said == "deny" else "timeout")
    assert len(env.phone.asked) == 2  # a later call is a new question


def test_calls_under_different_rules_do_not_wait_on_each_other(tmp_path, api):
    env = setup(tmp_path, api, "once", wait=0.2)

    async def client(connect):
        async def one(raw):
            r, w = await connect()
            w.write(raw)
            data = await asyncio.wait_for(r.read(-1), 20)
            w.close()
            return int(data.split()[1])
        return await asyncio.gather(one(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n"),
                                    one(b"POST /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: 0\r\n\r\n"))
    assert env.run(client) == [200, 200] and env.phone.most == 2


def a_call(env, rule="read", rid="aaaaaaaaaaaaaaaa"):
    g, r = rule_of(env, rule)
    return Call("research", g, r, "GET", "/api/items", None, None, None, b"", rid)


def test_when_the_asking_call_is_given_up_the_next_one_asks(tmp_path, api):
    """The agent hung up on the call whose card was on the phone. The others must not wait for an answer that will not come."""
    env = setup(tmp_path, api, "always", wait=0.3)

    async def go():
        first = asyncio.create_task(env.asking(a_call(env, rid="1111111111111111")))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(env.asking(a_call(env, rid="2222222222222222")))
        third = asyncio.create_task(env.asking(a_call(env, rid="3333333333333333")))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        return await asyncio.gather(second, third)
    assert sorted(asyncio.run(go())) == ["always", "standing"]
    assert [a["request_id"][0] for a in env.phone.asked] in (["1", "2"], ["1", "3"]) and env.asking._asking == {}
    assert {r["request_id"][0]: r["result"] for r in log_rows(env)}["1"] == "cancelled"


def test_a_waiting_call_given_up_does_not_take_the_answer_from_the_others(tmp_path, api):
    env = setup(tmp_path, api, "timed", wait=0.3)

    async def go():
        first = asyncio.create_task(env.asking(a_call(env, rid="1111111111111111")))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(env.asking(a_call(env, rid="2222222222222222")))
        third = asyncio.create_task(env.asking(a_call(env, rid="3333333333333333")))
        await asyncio.sleep(0.05)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        return await asyncio.gather(first, third)
    assert asyncio.run(go()) == ["timed", "standing"] and len(env.phone.asked) == 1


def test_when_nobody_can_be_asked_the_calls_waiting_are_told_the_same(tmp_path, api):
    env = setup(tmp_path, api, ApprovalError("Vouch at x: ConnectionRefusedError"), wait=0.2)

    async def go():
        return await asyncio.gather(*(env.asking(a_call(env, rid=str(i) * 16)) for i in range(4)), return_exceptions=True)
    out = asyncio.run(go())
    assert all(isinstance(e, Refusal) and e.code == "approval_unavailable" for e in out) and len(env.phone.asked) == 1


# --- the request log ---

def test_the_request_log_has_the_call_and_never_a_header_a_body_or_the_query(tmp_path):
    api = Api(lambda req: ok(b"made", status=b"201 Created"))
    env = setup(tmp_path, api, "once", "deny")
    body = b'{"title": "a body nobody logs"}'
    env.get("/api/items?search=a-query-nobody-logs", method=b"POST", body=body,
            extra=b"Content-Type: application/json\r\nVouch-Reason: add one\r\nX-Private: a-header-nobody-logs\r\n")
    env.get("/api/items/7?x=1")
    one, two = log_rows(env)
    assert {k: one[k] for k in ("agent", "kind", "api", "rule", "method", "path", "status", "decision", "result", "site", "reason")} == {
        "agent": "research", "kind": "api_call", "api": "movies", "rule": "write", "method": "POST", "path": "/api/items",
        "status": 201, "decision": "once", "result": "ok", "site": "127.0.0.1", "reason": "add one"}
    assert (one["notify_ms"], one["decide_ms"]) == (5, 7) and one["request_id"] == env.phone.asked[0]["request_id"]
    assert (two["rule"], two["path"], two["decision"], two["status"], two["result"]) == ("read", "/api/items/7", "deny", None, "denied")
    env.store._db.close()
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("b.db*"))
    for hidden in (KEY.encode(), b"nobody-logs", b"nobody logs", b"X-Private", b"x-api-key", b"X-Api-Key: the"):
        assert hidden not in raw, hidden


def test_what_stopped_an_approved_call_is_logged(tmp_path):
    env = setup(tmp_path, Api(lambda req: b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"), "once")
    refused(env.get(), 502, "response_refused")
    env.keys.fail_read = __import__("credbroker.stores", fromlist=["SecretError"]).SecretError("denied", "no")
    env.proxy.secrets.forget()
    refused(env.get(), 502, "store_unavailable")
    assert [(r["decision"], r["status"], r["result"]) for r in log_rows(env)] == [
        ("once", None, "response_refused"), ("once", None, "store_unavailable")]


def test_an_older_database_is_brought_up_with_its_sign_ins_kept(tmp_path):
    db = sqlite3.connect(tmp_path / "old.db", isolation_level=None)
    for i, sql in enumerate(MIGRATIONS[:3], start=1):
        db.executescript(f"BEGIN; {sql}; PRAGMA user_version = {i}; COMMIT;")
    db.execute("INSERT INTO requests (request_id, ts, agent, login_id, login_title, site, reason, decision, notify_ms, decide_ms, fill_ms,"
               " result) VALUES ('r1', '2026-11-01T00:00:00+00:00', 'research', 'l1', 'Example', 'example.com', 'why', 'always', 1, 2, 3,"
               " 'signed_in')")
    db.execute("INSERT INTO standing_approvals (agent, login_id, login_title, granted_at) VALUES ('research', 'l1', 'Example', 'then')")
    db.close()
    s = Store(tmp_path / "old.db")
    assert s._db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 4
    assert s.get_request("r1") == {
        "request_id": "r1", "ts": "2026-11-01T00:00:00+00:00", "agent": "research", "login_id": "l1", "login_title": "Example",
        "site": "example.com", "reason": "why", "decision": "always", "notify_ms": 1, "decide_ms": 2, "fill_ms": 3,
        "result": "signed_in", "kind": "sign_in", "api": None, "rule": None, "method": None, "path": None, "status": None}
    assert s.is_standing("research", "l1")
    rid = s.start_request("research", "example.com", "why")
    s.update_request(rid, decision="once", result="signed_in")
    assert s.get_request(rid)["kind"] == "sign_in"
    with pytest.raises(sqlite3.IntegrityError):
        s.update_request(rid, decision="yes")
    with pytest.raises(sqlite3.IntegrityError):  # an API call's row always says which API, rule, method and path
        s._q("INSERT INTO requests (request_id, ts, agent, site, reason, kind) VALUES ('x', 't', 'a', 's', '', 'api_call')")
    assert [r[1] for r in s._q("PRAGMA index_list(requests)") if r[1] == "requests_agent_ts"] == ["requests_agent_ts"]


# --- listing and revoking ---

def broker(env):
    return Broker({ME: RESEARCH, ME + 1: ASSISTANT, ME + 2: OTHER}, {}, env.store)


def op(b, who, name, **req):
    return asyncio.run(b.ops[name](who, req))


def test_an_agent_lists_and_ends_its_own_and_an_admin_anyones(tmp_path, api):
    env = setup(tmp_path, api, "always", "timed")
    env.now[0] = datetime.now(UTC)  # the broker's own list goes by the real clock
    env.get()
    env.get(method=b"POST")
    b = broker(env)
    mine = op(b, RESEARCH, "approvals")
    assert mine["ok"] and mine["approvals"] == [] and [(a["api"], a["rule"], a["kind"]) for a in mine["api"]] == [
        ("movies", "read", "always"), ("movies", "write", "timed")]
    assert op(b, OTHER, "approvals")["api"] == [] and op(b, OTHER, "approvals", all=True)["api"] == []  # not an admin: its own only
    assert len(op(b, ASSISTANT, "approvals", all=True)["api"]) == 2 and op(b, ASSISTANT, "approvals")["api"] == []
    # Another agent cannot end it. The agent itself can, and so can an admin.
    assert op(b, OTHER, "revoke", agent="research", api="movies", rule="read") == {"ok": False, "error": "not_admin"}
    assert op(b, OTHER, "revoke", api="movies", rule="read") == {"ok": False, "error": "not_found"}
    assert op(b, RESEARCH, "revoke", api="movies", rule="read") == {"ok": True, "revoked": 1}
    assert op(b, RESEARCH, "revoke", api="movies", rule="read") == {"ok": False, "error": "not_found"}
    assert op(b, ASSISTANT, "revoke", agent="research", api="movies", rule="write") == {"ok": True, "revoked": 1}
    assert op(b, RESEARCH, "approvals")["api"] == []
    assert [r["ended_by"] for r in env.store._q("SELECT ended_by FROM api_approvals ORDER BY id")] == ["research", "assistant"]
    assert env.get()[0] == 200 and len(env.phone.asked) == 3  # asked again
    for bad in ({"api": "movies"}, {"api": "movies", "rule": 5}, {"api": 5, "rule": "read"}, {"api": "movies", "rule": "read", "login": "x"},
                {"agent": 5, "api": "movies", "rule": "read"}, {}):
        assert op(b, RESEARCH, "revoke", **bad) == {"ok": False, "error": "bad_request"}, bad


def test_the_list_leaves_out_what_ran_out_or_whose_grant_changed(tmp_path, api):
    env = setup(tmp_path, api, "timed", "always")
    env.get()
    env.get(method=b"POST")
    assert len(env.store.api_approvals(at=T0 + timedelta(minutes=59))) == 2
    assert [a["rule"] for a in env.store.api_approvals(at=T0 + timedelta(hours=1))] == ["write"]
    assert [a["rule"] for a in env.store.api_approvals("research")] == ["write"] and env.store.api_approvals("other") == []
    env.store._db.execute("UPDATE grant_rules SET match = ? WHERE name = 'write'", (json.dumps(["POST /api/**"]),))  # behind the broker's back
    assert env.store.api_approvals() == []


def test_nothing_on_the_command_line_or_the_socket_grants(tmp_path, api):
    """An approval comes from the phone and nowhere else."""
    env = setup(tmp_path, api, "deny")
    b = broker(env)
    # `apis` (API 11) only lists: it is given the same requests below and grants nothing either.
    assert sorted(b.ops) == ["apis", "approvals", "begin_sign_in", "end_sign_in", "fill_field", "logins", "revoke", "sign_in", "whoami"]
    for req in ({"api": "movies", "rule": "read", "kind": "always"}, {"api": "movies", "rule": "read", "grant": True}):
        asyncio.run(b.ops["apis"](ASSISTANT, req))
        asyncio.run(b.ops["approvals"](ASSISTANT, req))
        asyncio.run(b.ops["revoke"](ASSISTANT, req))
    assert env.store._q("SELECT * FROM api_approvals") == []
    assert client.parse(["revoke", "--mine", "--api", "movies", "change", "movies"]) == ("revoke", {"api": "movies", "rule": "change movies"})
    assert client.parse(["revoke", "research", "--api", "movies", "read"]) == ("revoke", {"agent": "research", "api": "movies", "rule": "read"})
    assert client.parse(["revoke", "--mine", "Example", "login"]) == ("revoke", {"login": "Example login"})
    for argv in (["approve", "movies", "read"], ["allow", "--api", "movies", "read"], ["revoke", "--mine", "--api", "movies"],
                 ["grant-approval", "x"]):
        with pytest.raises(SystemExit):
            client.parse(argv)
    assert "approve" not in client.USAGE and "--api <api> <rule name>" in client.USAGE


def test_only_what_the_rule_offers_is_ever_recorded(tmp_path, api):
    """The approver stores what Vouch said, and Vouch's client turns an answer beyond `longest` into no answer (test_approval)."""
    g = Grant("movies", "https://x.example", "test://k", ("research",), (Rule("r", ("GET /a",), "once"),), header="K: {secret}")
    assert grants.rule_hash(g, g.rules[0]) != grants.rule_hash(g, dataclasses.replace(g.rules[0], longest="always"))
