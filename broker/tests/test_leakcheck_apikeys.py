"""The daily check looks for the key of every API grant, from whichever store the grant names.

An API key is never given to an agent, so one in an agent's files got there some
other way: pasted into a chat, written into a config file, or handed back by the
API itself. The check finds it as it finds a password.
"""
import asyncio
import json
import logging
import os
import sqlite3
from urllib.parse import quote

import pytest
from test_leakcheck import ALERTS, setup

from credbroker import grants, leakcheck
from credbroker.config import Agent, Config, Leakcheck, Mqtt
from credbroker.store import Store
from credbroker.stores import SecretError, Secrets

PW = "long-enough-pw"   # what test_leakcheck's fake vault hands out
KEY, OTHER_KEY = "k3y-From/1Password+=&x", "vault-held-key-0123456789"
UNFINISHED = "The daily leak check did not finish"

GRANTS = '''
[apis.movies]
upstream = "https://movies.example"
secret = "op://Agents/Movies/credential"
header = "X-Api-Key: {secret}"
agents = ["research", "assistant"]
[[apis.movies.rules]]
name = "read"
match = ["GET /api/**"]

[apis.shows]
upstream = "https://shows.example"
secret = "vault://hive/agents/research#SHOWS_KEY"
header = "Authorization: Bearer {secret}"
agents = ["research"]
[[apis.shows.rules]]
name = "read"
match = ["GET /api/**"]
'''


class Held:
    """A secret store: one value for every agent, or a value for each."""

    def __init__(self, value):
        self.value, self.asked = value, []

    async def check(self, agent, ref):
        await self.resolve(agent, ref)

    async def resolve(self, agent, ref):
        self.asked.append((agent, ref))
        v = self.value.get(agent, SecretError("denied", "the store refused")) if isinstance(self.value, dict) else self.value
        if isinstance(v, Exception):
            raise v
        return v


def alerts():
    return {title: body for _, _, title, body in ALERTS}


def any_ref(ref):
    return None


@pytest.fixture
def run(monkeypatch, tmp_path):
    """The whole check, over tmp_path/home, with the two grants above in a broker database and the two
    stores they name. `run.op` and `run.vault` are the stores; `run()` returns the exit status."""
    home = tmp_path / "home"
    home.mkdir()
    db = tmp_path / "broker.db"
    store = Store(db)
    for g in grants.parse(GRANTS, any_ref):
        store.save_api_grant(g, "test")
    store._db.close()

    def go(canary=False, mqtt=None, **lc):
        go.published = setup(monkeypatch, Leakcheck(roots=(str(home),), **lc), mqtt)
        monkeypatch.setattr(leakcheck.config, "load", lambda: Config(
            {1: Agent("research", 1, op_token_key="OP_RESEARCH"), 2: Agent("assistant", 2)}, Leakcheck(roots=(str(home),), **lc), mqtt or Mqtt()))
        monkeypatch.setattr(leakcheck.config, "DB_PATH", str(go.db))
        monkeypatch.setattr(leakcheck, "load_stores", go.stores)
        return asyncio.run(leakcheck.run(canary=canary))
    go.op, go.vault = Held(KEY), Held(OTHER_KEY)
    go.contexts = []

    def stores(ctx):
        go.contexts.append(ctx)
        return {"op": go.op, "vault": go.vault}
    go.home, go.db, go.stores = home, db, stores
    return go


def test_a_key_from_either_store_is_found_in_an_agents_files(run, caplog):
    """The story: every secret a grant names, from both stores."""
    (run.home / "notes.md").write_text(f"curl -H 'X-Api-Key: {KEY}' https://movies.example/api")
    (run.home / "t.jsonl").write_text(json.dumps({"content": f"Authorization: Bearer {OTHER_KEY}"}) + "\n")
    (run.home / "clean.md").write_text("nothing here, and not long-enough either")
    caplog.set_level(logging.INFO)
    assert run(mqtt=Mqtt(url="mqtt://broker.example")) == leakcheck.EXIT_LEAK
    (title, body), = alerts().items()
    assert title == "An API key is where an agent can read it"
    assert f"assistant+research/movies (API key) in {run.home / 'notes.md'}" in body
    assert f"research/shows (API key) in {run.home / 't.jsonl'}" in body
    assert "found a password, security answer or API key in 2 place(s)" in body and "assistant+research: 1, research: 1" in body
    ((_, event),) = run.published
    assert event["count"] == 2 and sorted(p.split(" in ")[0] for p in event["places"]) == [
        "assistant+research/movies (API key)", "research/shows (API key)"]
    everything = caplog.text + json.dumps(ALERTS) + json.dumps(event)
    assert KEY not in everything and OTHER_KEY not in everything and quote(KEY, safe="") not in everything
    assert "possible leak: assistant+research/movies (API key)" in caplog.text
    assert "leak check: 4 secrets (1 too short to check) across 3 files" in caplog.text  # the login's two, and the two keys
    # Each agent on a grant was asked for, by the grant's own reference, and with the agent's own token.
    assert run.op.asked == [("assistant", "op://Agents/Movies/credential"), ("research", "op://Agents/Movies/credential")]
    assert run.vault.asked == [("research", "vault://hive/agents/research#SHOWS_KEY")]
    (ctx,) = run.contexts
    assert dict(ctx.tokens) == {"research": "t"} and dict(ctx.secrets) == {"OP_RESEARCH": "t"}


def test_a_clean_run_with_grants_says_nothing(run, caplog):
    (run.home / "ok.md").write_text("X-Api-Key: [vouch:redacted]")
    assert run() == 0 and ALERTS == [] and run.published == []


@pytest.mark.parametrize("written", [
    lambda k: json.dumps({"tool_result": f"key={k}"}),            # a transcript
    lambda k: "https://movies.example/api?apikey=" + quote(k, safe=""),  # a URL in a log
    lambda k: "GET /api?apikey=" + quote(k, safe="") + " HTTP/1.1",
    lambda k: json.dumps(json.dumps({"k": k}))[1:-1] if '"' not in k and "\\" not in k else k,
])
def test_a_key_is_found_as_a_file_would_hold_it(run, written):
    odd = 'k3y "quoted" \\ & more/+='
    run.op.value = odd
    (run.home / "f.txt").write_text("before " + written(odd) + " after")
    assert run() == leakcheck.EXIT_LEAK and "movies (API key)" in alerts()["An API key is where an agent can read it"]


def test_a_password_and_a_key_are_both_named(run):
    (run.home / "a.txt").write_text(f"{PW} and {OTHER_KEY}")
    assert run() == leakcheck.EXIT_LEAK
    (title, body), = alerts().items()
    assert title == "A password and an API key are where an agent can read them"
    assert "research/Example (password)" in body and "research/shows (API key)" in body
    ALERTS.clear()
    (run.home / "a.txt").write_text(PW)
    assert run() == leakcheck.EXIT_LEAK and list(alerts()) == ["A password is where an agent can read it"]


def test_a_store_that_hands_each_agent_its_own_key_has_each_looked_for(run):
    run.op.value = {"research": "researchs-own-key", "assistant": "assistants-own-key"}
    (run.home / "a.txt").write_text("assistants-own-key")
    assert run() == leakcheck.EXIT_LEAK
    body = alerts()["An API key is where an agent can read it"]
    assert "assistant/movies (API key)" in body and "research/movies" not in body and "1 place(s)" in body


def test_a_key_that_could_not_be_read_is_said_and_the_rest_is_still_looked_for(run, caplog):
    run.op.value = {"research": KEY}   # the store refuses the assistant
    run.vault.value = SecretError("unreachable", "the secret store did not answer in time")
    (run.home / "a.txt").write_text(f"{KEY} {OTHER_KEY} {PW}")
    assert run() == leakcheck.EXIT_FAILED
    got = alerts()
    assert "research/movies (API key)" in got["A password and an API key are where an agent can read them"]
    assert "shows" not in got["A password and an API key are where an agent can read them"]  # not read, so not looked for
    assert "the key of the API movies could not be read for 1 agent(s)" in got[UNFINISHED]
    assert "the key of the API shows could not be read for 1 agent(s)" in got[UNFINISHED]
    assert "API movies, the key for assistant: could not be read (denied), so not looked for" in caplog.text
    assert "API shows, the key for research: could not be read (unreachable), so not looked for" in caplog.text


def test_a_grant_whose_store_is_not_installed_is_said(run):
    run.stores = lambda ctx: {"op": run.op}
    assert run() == leakcheck.EXIT_FAILED
    assert "the key of the API shows could not be read for 1 agent(s)" in alerts()[UNFINISHED]


@pytest.mark.parametrize("broken", ["not a database", "another shape", "stores"])
def test_grants_that_cannot_be_read_do_not_cost_the_passwords(run, broken, caplog):
    """Whatever keeps the keys from being read, the owner hears it, and the logins are still checked."""
    (run.home / "a.txt").write_text(PW)
    if broken == "not a database":
        run.db.write_bytes(b"this is not sqlite" * 100)
    elif broken == "another shape":
        db = sqlite3.connect(run.db, isolation_level=None)
        db.execute("ALTER TABLE grants RENAME COLUMN secret TO gone")
    else:
        def stores(ctx):
            raise RuntimeError("two packages provide op://")
        run.stores = stores
    assert run() == leakcheck.EXIT_FAILED
    got = alerts()
    assert "research/Example (password)" in got["A password is where an agent can read it"]
    assert "the API grants could not be read (" in got[UNFINISHED] and "so no API key was looked for" in got[UNFINISHED]
    assert "could not read the API grants" in caplog.text


def test_no_database_or_one_from_before_grants_is_a_broker_with_no_grants(run, tmp_path):
    (run.home / "a.txt").write_text(KEY)
    run.db = tmp_path / "never-made.db"
    assert run() == 0 and ALERTS == [] and not run.db.exists(), "the check made a database, which the broker could not then write"
    old = sqlite3.connect(run.db)
    old.executescript("CREATE TABLE requests (request_id TEXT); PRAGMA user_version = 3;")
    old.close()
    before = run.db.read_bytes()
    assert run() == 0 and ALERTS == [] and run.db.read_bytes() == before, "the check brought the broker's database up to date"
    assert run.contexts == []


def test_no_grants_means_no_store_is_asked(run):
    store = Store(run.db)
    for name in ("movies", "shows"):
        store.remove_api_grant(name, "test")
    store._db.close()
    assert run() == 0 and run.contexts == [] and run.op.asked == []


def test_a_grant_no_agent_of_today_is_on_is_left_out(run):
    store = Store(run.db)
    g = store.api_grant("shows")
    store.save_api_grant(type(g)(**{**g.__dict__, "agents": ("gone",)}), "test")
    store._db.close()
    (run.home / "a.txt").write_text(OTHER_KEY)
    assert run() == 0 and run.vault.asked == []


def test_a_short_key_is_counted_and_not_looked_for(run, caplog):
    run.vault.value = "abc"
    (run.home / "a.txt").write_text("abc abc abc")
    caplog.set_level(logging.INFO)
    assert run() == 0 and "(2 too short to check)" in caplog.text


@pytest.mark.skipif(os.getuid() == 0, reason="root can write anywhere")
def test_the_check_reads_a_database_it_cannot_write(run):
    """As installed, the check sees the broker's folder read-only."""
    (run.home / "a.txt").write_text(KEY)
    before = run.db.read_bytes()
    run.db.chmod(0o444)
    run.db.parent.chmod(0o555)
    try:
        assert run() == leakcheck.EXIT_LEAK
        assert sorted(p.name for p in run.db.parent.iterdir()) == ["broker.db", "home"] and run.db.read_bytes() == before
    finally:
        run.db.parent.chmod(0o755)


def test_a_store_opened_to_read_cannot_write_and_is_not_made(tmp_path, run):
    s = Store(run.db, readonly=True)
    assert [g.name for g in s.api_grants()] == ["movies", "shows"]
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        s.remove_api_grant("movies", "test")
    with pytest.raises(sqlite3.OperationalError):
        Store(tmp_path / "none.db", readonly=True)
    assert not (tmp_path / "none.db").exists()
    odd = tmp_path / "a?mode=rwc#x.db"   # a path is a path, not part of the address it is opened by
    with pytest.raises(sqlite3.OperationalError):
        Store(odd, readonly=True)
    assert list(tmp_path.glob("a*")) == []


def test_the_canary_plants_an_api_key_and_it_is_found(run, caplog):
    """The story: the canary test passes with an API secret planted."""
    canary = run.home / "canary.jsonl"
    seen = []
    real = leakcheck.scan_each

    async def looking(roots, secrets, *rest):
        seen.append((canary.read_text(), [s for s in secrets if s.agent == "canary"]))
        return await real(roots, secrets, *rest)
    leakcheck.scan_each, was = looking, real
    try:
        assert run(canary=True, canary_file=str(canary)) == leakcheck.EXIT_LEAK
    finally:
        leakcheck.scan_each = was
    ((text, fakes),) = seen
    assert [(f.login, f.kind) for f in fakes] == [("TEST canary (not a real login)", "password"), ("TEST canary (not a real grant)", "API key")]
    assert all(f.value in text for f in fakes) and fakes[0].value != fakes[1].value and len(text.splitlines()) == 2
    (title, body), = alerts().items()
    assert title == "A password and an API key are where an agent can read them"
    assert f"canary/TEST canary (not a real grant) (API key) in {canary}" in body
    assert f"canary/TEST canary (not a real login) (password) in {canary}" in body
    assert not canary.exists() and all(f.value not in caplog.text + body for f in fakes)


def test_load_api_keys_alone():
    class Grants:
        def api_grants(self):
            return grants.parse(GRANTS, any_ref)
    op, unread = Held({"research": KEY, "assistant": KEY}), []
    secrets = Secrets({"op": op, "vault": Held("12345")})
    found, short = asyncio.run(leakcheck.load_api_keys(Grants(), secrets, ["research", "assistant", "other"], unread))
    assert [(s.agent, s.login, s.kind, s.value) for s in found] == [("assistant+research", "movies", "API key", KEY)]
    assert short == 1 and unread == [] and KEY not in repr(found)
