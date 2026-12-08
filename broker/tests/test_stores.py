import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import entry_points
from types import SimpleNamespace as NS

import pytest

from credbroker import stores, vault
from credbroker.stores import Context, OnePasswordStore, SecretError, Secrets, VaultStore

KEY = "the value no log line may hold"


def run(coro):
    return asyncio.run(coro)


def fails(coro, code):
    with pytest.raises(SecretError) as e:
        run(coro)
    assert e.value.code == code
    assert KEY not in str(e.value)
    return str(e.value)


# --- the front door: the scheme picks the store, and a key is kept for a minute ---

class Counting:
    def __init__(self, value=KEY):
        self.value, self.reads, self.checks = value, [], []

    async def check(self, agent, ref):
        self.checks.append((agent, ref))

    async def resolve(self, agent, ref):
        self.reads.append((agent, ref))
        await asyncio.sleep(0)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def test_the_scheme_picks_the_store():
    a, b = Counting("from-a"), Counting("from-b")
    s = Secrets({"op": a, "vault": b})
    assert run(s.resolve("research", "op://Agents/Movies/api key")) == "from-a"
    assert run(s.resolve("research", "vault://kv/apis/movies#key")) == "from-b"
    assert run(s.check("research", "vault://kv/apis/movies#key")) is None
    assert b.checks == [("research", "vault://kv/apis/movies#key")]


@pytest.mark.parametrize("ref", ["", "Movies/api key", "op:/x/y/z", "://x", "OP://a/b/c", None, 7])
def test_a_reference_without_a_scheme_is_refused(ref):
    assert "op://" in fails(Secrets({"op": Counting()}).resolve("research", ref), "bad_ref")


def test_a_scheme_with_no_store_installed_says_so():
    assert "aws://" in fails(Secrets({"op": Counting()}).resolve("research", "aws://x/y"), "no_store")
    fails(Secrets({"op": Counting()}).check("research", "aws://x/y"), "no_store")


def test_a_key_is_kept_for_sixty_seconds_and_per_agent():
    now, c = [0.0], Counting()
    s = Secrets({"op": c}, clock=lambda: now[0])
    for t in (0, 30, 59.9):
        now[0] = t
        assert run(s.resolve("research", "op://a/b/c")) == KEY
    assert len(c.reads) == 1
    run(s.resolve("assistant", "op://a/b/c"))  # another agent's account may not be allowed the same key
    assert c.reads == [("research", "op://a/b/c"), ("assistant", "op://a/b/c")]
    now[0] = 60.0
    run(s.resolve("research", "op://a/b/c"))
    assert len(c.reads) == 3
    s.forget()
    run(s.resolve("research", "op://a/b/c"))
    assert len(c.reads) == 4


def test_calls_at_the_same_moment_read_the_store_once():
    c = Counting()
    s = Secrets({"op": c})

    async def many():
        return await asyncio.gather(*(s.resolve("research", "op://a/b/c") for _ in range(20)))
    assert run(many()) == [KEY] * 20
    assert len(c.reads) == 1


def test_a_failed_read_is_not_kept_and_check_never_keeps():
    c = Counting(SecretError("unreachable", "down"))
    s = Secrets({"op": c})
    fails(s.resolve("research", "op://a/b/c"), "unreachable")
    c.value = KEY
    assert run(s.resolve("research", "op://a/b/c")) == KEY
    run(s.check("research", "op://a/b/d"))
    assert len(c.reads) == 2 and len(c.checks) == 1


@pytest.mark.parametrize("value", ["", None, b"bytes", 5])
def test_a_store_that_returns_no_text_is_an_error(value):
    fails(Secrets({"x": Counting(value)}).resolve("research", "x://a"), "no_field")


# --- 1Password ---

class FakeOp:
    def __init__(self, vaults, fail=None):
        self.calls, self.fail = [], fail
        outer = self

        class Vaults:
            async def list(self):
                outer.calls.append("vaults.list")
                return [NS(id=v["id"], title=v["title"]) for v in vaults]

        class Items:
            async def list(self, vault_id):
                outer.calls.append(("items.list", vault_id))
                if outer.fail:
                    raise outer.fail
                v = next(v for v in vaults if v["id"] == vault_id)
                return [NS(id=i["id"], title=i["title"], state=NS(value=i.get("state", "active"))) for i in v["items"]]

            async def get(self, vault_id, item_id):
                outer.calls.append(("items.get", vault_id, item_id))
                v = next(v for v in vaults if v["id"] == vault_id)
                i = next(i for i in v["items"] if i["id"] == item_id)
                return NS(title=i["title"], fields=[NS(id=f[0], title=f[1], value=f[2]) for f in i["fields"]])

        self.vaults, self.items = Vaults(), Items()


def op_vaults():
    return [{"id": "v1", "title": "Agents", "items": [
        {"id": "i1", "title": "Movies", "fields": [("f1", "api key", KEY), ("f2", "notes", ""), ("f3", "dup", "a"), ("f4", "dup", "b")]},
        {"id": "i2", "title": "Twin", "fields": []},
        {"id": "i3", "title": "Twin", "fields": []},
        {"id": "i4", "title": "Gone", "state": "archived", "fields": [("f", "api key", KEY)]},
    ]}]


def op_store(client=None, tokens=None, clock=lambda: 0.0, seen=None):
    client = client or FakeOp(op_vaults())

    async def connect(token):
        if seen is not None:
            seen.append(token)
        return client
    return OnePasswordStore(Context(tokens=tokens or {"research": "tok-r", "assistant": "tok-a"}), connect, clock), client


def test_1password_reads_a_field_by_name_or_by_id():
    s, c = op_store()
    assert run(s.resolve("research", "op://Agents/Movies/api key")) == KEY
    assert run(s.resolve("research", "op://v1/i1/f1")) == KEY
    assert run(s.check("research", "op://Agents/Movies/api key")) is None
    assert ("items.get", "v1", "i1") in c.calls


def test_1password_reads_with_the_calling_agents_own_account():
    seen = []
    s, _ = op_store(seen=seen)
    run(s.resolve("assistant", "op://Agents/Movies/api key"))
    run(s.resolve("research", "op://Agents/Movies/api key"))
    assert seen == ["tok-a", "tok-r"]
    assert "sinclair" in fails(s.resolve("sinclair", "op://Agents/Movies/api key"), "denied")
    assert seen == ["tok-a", "tok-r"]


@pytest.mark.parametrize("ref,code,says", [
    ("op://Nope/Movies/api key", "not_found", "vault"),
    ("op://Agents/Nope/api key", "not_found", "item"),
    ("op://Agents/Gone/api key", "not_found", "item"),  # archived
    ("op://Agents/Twin/api key", "not_found", "more than one item"),
    ("op://Agents/Movies/nope", "no_field", "no field"),
    ("op://Agents/Movies/notes", "no_field", "no field"),  # there, but empty
    ("op://Agents/Movies/dup", "no_field", "more than one field"),
])
def test_1password_missing_item_or_field(ref, code, says):
    s, _ = op_store()
    assert says in fails(s.resolve("research", ref), code)
    assert says in fails(s.check("research", ref), code)


@pytest.mark.parametrize("ref", ["op://Agents/Movies", "op://Agents/Movies/sec/key", "op:///Movies/key",
                                 "op://Agents//key", "op://Agents/Movies/", "op://Agents/ Movies/key"])
def test_1password_reference_shape(ref):
    s, c = op_store()
    fails(s.resolve("research", ref), "bad_ref")
    assert c.calls == []


def test_1password_unreachable_never_repeats_what_the_sdk_said():
    s, _ = op_store(FakeOp(op_vaults(), fail=RuntimeError(f"rate limited while reading {KEY}")))
    assert "RuntimeError" in fails(s.resolve("research", "op://Agents/Movies/api key"), "unreachable")

    async def connect(token):
        raise OSError(f"bad token {token}")
    down = OnePasswordStore(Context(tokens={"research": KEY}), connect)
    fails(down.check("research", "op://Agents/Movies/api key"), "unreachable")


def test_1password_item_list_is_kept_five_minutes_but_a_miss_looks_again():
    now = [0.0]
    vaults = op_vaults()
    s, c = op_store(FakeOp(vaults), clock=lambda: now[0])
    run(s.resolve("research", "op://Agents/Movies/api key"))
    now[0] = 299
    run(s.resolve("research", "op://Agents/Movies/api key"))
    assert c.calls.count(("items.list", "v1")) == 1 and c.calls.count("vaults.list") == 1
    now[0] = 300
    run(s.resolve("research", "op://Agents/Movies/api key"))
    assert c.calls.count(("items.list", "v1")) == 2
    fails(s.resolve("research", "op://Agents/New/api key"), "not_found")
    vaults[0]["items"].append({"id": "i9", "title": "New", "fields": [("f", "api key", "new-key-value")]})
    assert run(s.resolve("research", "op://Agents/New/api key")) == "new-key-value"


# --- Vault ---

def vault_store(data=None, error=None, env=None, seen=None):
    def read(addr, path, creds):
        if seen is not None:
            seen.append((addr, path, str(creds)))
        if error:
            raise error
        return data
    env = {"VAULT_ADDR": "https://vault.example", "CREDBROKER_VAULT_CREDS": "/creds"} if env is None else env
    return VaultStore(Context(env=env), read)


def test_vault_reads_one_field_of_a_kv2_secret():
    seen = []
    s = vault_store({"key": KEY, "other": "x"}, seen=seen)
    assert run(s.resolve("research", "vault://kv/apis/movies#key")) == KEY
    assert run(s.check("research", "vault://kv/apis/movies#key")) is None
    assert seen[0] == ("https://vault.example", "kv/data/apis/movies", "/creds")


@pytest.mark.parametrize("error,code,says", [
    (vault.VaultError("GET x: HTTP 404", 404), "not_found", "no secret"),
    (vault.VaultError("GET x: HTTP 403", 403), "denied", "AppRole"),
    (vault.VaultError("GET x: HTTP 503", 503), "unreachable", "HTTP 503"),
    (vault.VaultError("GET x: ConnectionRefusedError"), "unreachable", "no answer"),
    (FileNotFoundError("/creds/role_id"), "unreachable", "FileNotFoundError"),
    (KeyError("auth"), "unreachable", "KeyError"),
])
def test_vault_missing_refused_or_unreachable(error, code, says):
    s = vault_store(error=error)
    assert says in fails(s.resolve("research", "vault://kv/apis/movies#key"), code)
    assert says in fails(s.check("research", "vault://kv/apis/movies#key"), code)


@pytest.mark.parametrize("data", [{"other": KEY}, {"key": ""}, {"key": 5}, {"key": {"nested": KEY}}, None])
def test_vault_missing_field(data):
    assert "'key'" in fails(vault_store(data).resolve("research", "vault://kv/apis/movies#key"), "no_field")


@pytest.mark.parametrize("ref", ["vault://kv/apis/movies", "vault://kv#key", "vault://kv/apis/movies#", "vault://kv/../sys#key",
                                 "vault://kv/apis/./x#key", "vault://kv//x#key", "vault://kv/apis/movies?version=1#key",
                                 "vault://kv/data/x#a#b", "vault://kv/a b#key", "vault:///x#key"])
def test_vault_reference_shape(ref):
    seen = []
    fails(vault_store({"key": KEY}, seen=seen).resolve("research", ref), "bad_ref")
    assert seen == []


def test_vault_not_set_up():
    assert "VAULT_ADDR" in fails(vault_store({"key": KEY}, env={}).resolve("research", "vault://kv/x#key"), "unreachable")


class FakeVault(BaseHTTPRequestHandler):
    log = []

    def _do(self):
        FakeVault.log.append((self.command, self.path, self.headers.get("X-Vault-Token")))
        if self.path == "/v1/auth/approle/login":
            body = {"auth": {"client_token": "t-1"}}
        elif self.path == "/v1/kv/data/apis/movies":
            body = {"data": {"data": {"key": KEY}}}
        elif self.path == "/v1/auth/token/revoke-self":
            body = None
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(body).encode() if body else b""
        self.send_response(200 if raw else 204)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _do

    def log_message(self, *a):
        pass


def test_vault_store_against_a_server_logs_in_reads_and_revokes(tmp_path):
    (tmp_path / "role_id").write_text("r\n")
    (tmp_path / "secret_id").write_text("s\n")
    server = HTTPServer(("127.0.0.1", 0), FakeVault)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    addr = f"http://127.0.0.1:{server.server_port}"
    FakeVault.log.clear()
    try:
        s = VaultStore(Context(env={"VAULT_ADDR": addr, "CREDBROKER_VAULT_CREDS": str(tmp_path)}))
        assert run(s.resolve("research", "vault://kv/apis/movies#key")) == KEY
        assert FakeVault.log == [("POST", "/v1/auth/approle/login", None), ("GET", "/v1/kv/data/apis/movies", "t-1"),
                                 ("POST", "/v1/auth/token/revoke-self", "t-1")]
        assert "no secret" in fails(s.resolve("research", "vault://kv/apis/nope#key"), "not_found")
        assert FakeVault.log[-1] == ("POST", "/v1/auth/token/revoke-self", "t-1")  # revoked after a failed read too
    finally:
        server.shutdown()
        server.server_close()
    assert "no answer" in fails(s.resolve("research", "vault://kv/apis/movies#key"), "unreachable")


# --- stores are found by entry point ---

def test_both_built_in_stores_are_registered():
    found = {ep.name: ep.value for ep in entry_points(group=stores.GROUP)}
    assert found == {"op": "credbroker.stores:OnePasswordStore", "vault": "credbroker.stores:VaultStore"}
    loaded = stores.load(Context(env={}))
    assert isinstance(loaded["op"], OnePasswordStore) and isinstance(loaded["vault"], VaultStore)


def test_a_store_from_another_package_is_picked_up_by_its_scheme(tmp_path, monkeypatch):
    """A package the broker has never heard of, installed next to it."""
    (tmp_path / "acme_store.py").write_text(
        "class Store:\n"
        "    def __init__(self, ctx):\n"
        "        self.prefix = ctx.secrets['ACME_PREFIX']\n"
        "    async def check(self, agent, ref):\n"
        "        pass\n"
        "    async def resolve(self, agent, ref):\n"
        "        return self.prefix + agent + ':' + ref.removeprefix('acme://')\n")
    info = tmp_path / "acme_store-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: acme-store\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text("[credbroker.secret_stores]\nacme = acme_store:Store\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    loaded = stores.load(Context(secrets={"ACME_PREFIX": "k-"}, env={}))
    assert set(loaded) == {"op", "vault", "acme"}
    assert run(Secrets(loaded).resolve("research", "acme://movies")) == "k-research:movies"


def ep(name, factory):
    return NS(name=name, load=lambda: factory)


def test_a_store_that_fails_to_start_is_left_out_and_logged(caplog):
    def broken(ctx):
        raise RuntimeError(f"could not start with {KEY}")
    with caplog.at_level(logging.INFO, logger="credbroker"):
        loaded = stores.load(Context(env={}), [ep("bad", broken), ep("ok", lambda ctx: Counting())])
    assert set(loaded) == {"ok"}
    assert "bad://" in caplog.text and "RuntimeError" in caplog.text and KEY not in caplog.text


def test_two_packages_cannot_both_provide_a_scheme():
    with pytest.raises(ValueError, match="op://"):
        stores.load(Context(env={}), [ep("op", lambda ctx: Counting()), ep("op", lambda ctx: Counting())])


# --- nothing here writes a secret down ---

def test_no_value_reaches_a_log_line_an_error_or_a_repr(caplog):
    ctx = Context(tokens={"research": "ops_" + KEY}, secrets={"OP_TOKEN_RESEARCH": "ops_" + KEY}, env={"X": KEY})
    with caplog.at_level(logging.DEBUG):
        op, _ = op_store()
        s = Secrets({"op": op, "vault": vault_store({"key": KEY})})
        assert run(s.resolve("research", "op://Agents/Movies/api key")) == KEY
        assert run(s.resolve("research", "vault://kv/apis/movies#key")) == KEY
        for ref in ("op://Agents/Movies/nope", "op://Agents/Movies/dup", "vault://kv/apis/movies#nope", "aws://x"):
            with pytest.raises(SecretError) as e:
                run(s.resolve("research", ref))
            assert KEY not in str(e.value) and KEY not in repr(e.value)
    assert KEY not in caplog.text
    assert KEY not in repr(ctx) and KEY not in repr(s) and KEY not in repr(vars(s)["_stores"])
