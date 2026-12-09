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


def test_what_check_found_is_remembered_so_refused_calls_do_not_each_read_the_store():
    """300 calls that were all going to be denied made 300 reads of 1Password, which allows 1,000 a day."""
    now, c = [0.0], Counting()
    s = Secrets({"op": c}, clock=lambda: now[0])

    async def many(agent="research"):
        await asyncio.gather(*(s.check(agent, "op://a/b/c") for _ in range(300)))
    run(many())
    now[0] = 59.9
    run(many())
    assert c.checks == [("research", "op://a/b/c")]
    run(many("assistant"))  # each agent's own account is asked
    assert len(c.checks) == 2
    now[0] = 60.0
    run(many())
    assert len(c.checks) == 3 and c.reads == []


def test_a_key_that_cannot_be_read_is_asked_about_again_sooner():
    now = [0.0]

    class Down(Counting):
        async def check(self, agent, ref):
            await super().check(agent, ref)
            raise SecretError("not_found", "1Password: no item named 'Movies'")
    c = Down()
    s = Secrets({"op": c}, clock=lambda: now[0])
    for t in (0, 5, 14.9):
        now[0] = t
        assert "no item" in fails(s.check("research", "op://a/b/c"), "not_found")
    assert len(c.checks) == 1
    now[0] = 15.0
    fails(s.check("research", "op://a/b/c"), "not_found")
    assert len(c.checks) == 2
    # A read that failed after approval is remembered the same way: the next call does not reach the phone.
    r = Counting(SecretError("unreachable", "down"))
    s = Secrets({"op": r}, clock=lambda: now[0])
    fails(s.resolve("research", "op://a/b/c"), "unreachable")
    fails(s.check("research", "op://a/b/c"), "unreachable")
    assert r.checks == []
    now[0] = 30.0
    run(s.check("research", "op://a/b/c"))
    assert len(r.checks) == 1


def test_a_store_that_does_not_answer_is_given_up_on(monkeypatch):
    monkeypatch.setattr(stores, "STORE_TIMEOUT", 0.1)

    class Hung:
        async def check(self, agent, ref):
            await asyncio.sleep(30)

        async def resolve(self, agent, ref):
            await asyncio.sleep(30)
    s = Secrets({"op": Hung()})
    assert "in time" in fails(s.check("research", "op://a/b/c"), "unreachable")
    assert "in time" in fails(s.resolve("research", "op://a/b/d"), "unreachable")


def test_nothing_is_kept_past_its_time_and_a_reference_can_be_forgotten():
    now, c = [0.0], Counting()
    s = Secrets({"op": c}, clock=lambda: now[0])
    for i in range(50):
        run(s.resolve("research", f"op://a/b/{i}"))
        run(s.check("research", f"op://a/c/{i}"))
    assert len(s._kept) == 50 and len(s._checked) == 50 and len(s._locks) == 100
    assert s.known("research", "op://a/b/1") and not s.known("assistant", "op://a/b/1") and not s.known("research", "op://a/c/1")
    s.forget("op://a/b/1")
    assert not s.known("research", "op://a/b/1") and s.known("research", "op://a/b/2")
    now[0] = 59.9
    assert s.known("research", "op://a/b/2")
    now[0] = 60.0
    assert not s.known("research", "op://a/b/2") and len(s._kept) == 49  # no longer believed, and gone at the next call
    run(s.check("research", "op://x/y/z"))
    assert s._kept == {} and list(s._checked) == [("research", "op://x/y/z")] and list(s._locks) == [("research", "op://x/y/z")]
    assert KEY not in repr(vars(s))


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


def test_1password_each_agent_has_its_own_account_vault_list_and_item_list():
    """Two agents whose accounts each hold a vault called Agents, with different ids and different keys.
    Shared between them, any one of the three would hand an agent what the other's account holds."""
    def account(vault_id, item_id, value):
        return FakeOp([{"id": vault_id, "title": "Agents", "items": [
            {"id": item_id, "title": "Movies", "fields": [("f1", "api key", value)]}]}])
    clients = {"tok-r": account("v-r", "i-r", "the key of research"), "tok-a": account("v-a", "i-a", "the key of assistant")}
    seen = []

    async def connect(token):
        seen.append(token)
        return clients[token]
    now = [0.0]
    store = OnePasswordStore(Context(tokens={"research": "tok-r", "assistant": "tok-a"}), connect, lambda: now[0])
    ref = "op://Agents/Movies/api key"
    for _ in range(3):
        assert run(store.resolve("research", ref)) == "the key of research"
        assert run(store.resolve("assistant", ref)) == "the key of assistant"
        run(store.check("research", ref))
        run(store.check("assistant", ref))
    assert seen == ["tok-r", "tok-a"]  # signed in once each
    for client, v, i in ((clients["tok-r"], "v-r", "i-r"), (clients["tok-a"], "v-a", "i-a")):
        assert client.calls.count("vaults.list") == 1 and client.calls.count(("items.list", v)) == 1
        assert set(client.calls) == {"vaults.list", ("items.list", v), ("items.get", v, i)}
    # The item list is kept five minutes, for each agent apart.
    now[0] = 299.9
    run(store.resolve("research", ref))
    assert clients["tok-r"].calls.count(("items.list", "v-r")) == 1
    now[0] = 300.0
    run(store.resolve("research", ref))
    assert clients["tok-r"].calls.count(("items.list", "v-r")) == 2 and clients["tok-a"].calls.count(("items.list", "v-a")) == 1
    with pytest.raises(SecretError) as e:
        run(store.resolve("stranger", ref))
    assert e.value.code in ("denied", "unreachable", "not_found") and seen == ["tok-r", "tok-a"]


def test_known_is_true_for_sixty_seconds_for_the_agent_that_read_the_key():
    now, c = [0.0], Counting()
    s = Secrets({"op": c}, clock=lambda: now[0])
    assert not s.known("research", "op://a/b/c")
    run(s.check("research", "op://a/b/c"))
    assert not s.known("research", "op://a/b/c")  # a check reads no value
    run(s.resolve("research", "op://a/b/c"))
    for t, still in ((0.0, True), (30.0, True), (59.999, True), (60.0, False), (60.001, False), (3600.0, False)):
        now[0] = t
        assert s.known("research", "op://a/b/c") is still, t
        assert s.known("assistant", "op://a/b/c") is False and s.known("research", "op://a/b/d") is False
    now[0] = 0.0
    run(s.resolve("assistant", "op://a/b/c"))
    assert s.known("assistant", "op://a/b/c") and s.known("research", "op://a/b/c")
    s.forget()
    assert not s.known("assistant", "op://a/b/c") and not s.known("research", "op://a/b/c")


def test_1password_first_calls_for_several_keys_sign_in_and_list_once():
    seen = []
    store, client = op_store(seen=seen)
    real_list = client.vaults.list

    async def slow_list():
        await asyncio.sleep(0.01)
        return await real_list()
    client.vaults.list = slow_list

    async def many():
        return await asyncio.gather(*(store.resolve("research", "op://Agents/Movies/api key") for _ in range(10)),
                                    *(store.check("research", "op://Agents/Movies/f1") for _ in range(10)))
    run(many())
    assert seen == ["tok-r"] and client.calls.count("vaults.list") == 1 and client.calls.count(("items.list", "v1")) == 1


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


class Elsewhere(BaseHTTPRequestHandler):
    """Redirects everything to another server, as a Vault behind a misconfigured or hostile front would."""
    to, log = "", []

    def _do(self):
        Elsewhere.log.append(self.path)
        self.send_response(302)
        self.send_header("Location", Elsewhere.to + self.path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = _do

    def log_message(self, *a):
        pass


def test_vault_is_never_followed_to_another_address(tmp_path):
    """The token went along with the redirect."""
    (tmp_path / "role_id").write_text("r\n")
    (tmp_path / "secret_id").write_text("s\n")
    real, front = HTTPServer(("127.0.0.1", 0), FakeVault), HTTPServer(("127.0.0.1", 0), Elsewhere)
    for server in (real, front):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    Elsewhere.to = f"http://127.0.0.1:{real.server_port}"
    FakeVault.log.clear()
    Elsewhere.log.clear()
    try:
        s = VaultStore(Context(env={"VAULT_ADDR": f"http://127.0.0.1:{front.server_port}", "CREDBROKER_VAULT_CREDS": str(tmp_path)}))
        assert "HTTP 302" in fails(s.resolve("research", "vault://kv/apis/movies#key"), "unreachable")
        assert FakeVault.log == [] and Elsewhere.log == ["/v1/auth/approle/login"]
    finally:
        for server in (real, front):
            server.shutdown()
            server.server_close()


def test_vault_takes_no_proxy_from_the_environment(tmp_path, monkeypatch):
    (tmp_path / "role_id").write_text("r\n")
    (tmp_path / "secret_id").write_text("s\n")
    server, trap = HTTPServer(("127.0.0.1", 0), FakeVault), HTTPServer(("127.0.0.1", 0), Elsewhere)
    for one in (server, trap):
        threading.Thread(target=one.serve_forever, daemon=True).start()
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{trap.server_port}")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    import urllib.request
    monkeypatch.setattr(urllib.request, "_opener", None)  # urllib reads the environment once, when it first opens anything
    Elsewhere.log.clear()
    try:
        s = VaultStore(Context(env={"VAULT_ADDR": f"http://127.0.0.1:{server.server_port}", "CREDBROKER_VAULT_CREDS": str(tmp_path)}))
        assert run(s.resolve("research", "vault://kv/apis/movies#key")) == KEY and Elsewhere.log == []
    finally:
        for one in (server, trap):
            one.shutdown()
            one.server_close()


@pytest.mark.parametrize("addr,ok", [
    ("https://vault.example.com", True), ("https://vault.example.com:8200/", True), ("http://127.0.0.1:8200", True),
    ("http://192.168.0.71:8200", True), ("http://[::1]:8200", True), ("http://vault.lan:8200", True),
    ("http://vault.example.com:8200", False), ("http://8.8.8.8:8200", False), ("file:///etc/credbroker/secrets.env", False),
    ("ftp://vault.example.com", False), ("vault.example.com:8200", False), ("https://user:pw@vault.example.com", False),
    ("https://vault.example.com/?x=1", False), ("https://", False), ("", False), ("http://nowhere.invalid", False),
])
def test_where_vault_may_be(addr, ok, tmp_path):
    def resolve(host):
        if host == "vault.lan":
            return ["10.0.0.5"]
        if host == "vault.example.com":
            return ["203.0.113.5"]
        raise OSError("no such host")
    if ok:
        assert vault.check_addr(addr, resolve) == addr.rstrip("/")
    else:
        with pytest.raises(vault.VaultError, match="VAULT_ADDR"):
            vault.check_addr(addr, resolve)
        if addr.startswith("file"):
            (tmp_path / "role_id").write_text("r")
            (tmp_path / "secret_id").write_text("s")
            with pytest.raises(vault.VaultError, match="VAULT_ADDR"):
                vault.read_kv(addr, "kv/data/x", tmp_path)


def test_a_vault_that_answers_with_something_other_than_http_is_unreachable_not_a_crash(tmp_path):
    import socket
    (tmp_path / "role_id").write_text("r\n")
    (tmp_path / "secret_id").write_text("s\n")
    listener = socket.create_server(("127.0.0.1", 0))

    def junk():
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.sendall(b"SSH-2.0-not-vault\r\n\r\n")
        conn.close()
    threading.Thread(target=junk, daemon=True).start()
    with pytest.raises(vault.VaultError) as e:
        vault.read_kv(f"http://127.0.0.1:{listener.getsockname()[1]}", "kv/data/x", tmp_path)
    assert e.value.status is None

    def raises(addr, path, creds):
        import http.client
        raise http.client.BadStatusLine("junk")
    s = VaultStore(Context(env={"VAULT_ADDR": "https://vault.example.com", "CREDBROKER_VAULT_CREDS": str(tmp_path)}), read=raises)
    fails(s.resolve("research", "vault://kv/apis/movies#key"), "unreachable")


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


# --- listing names, for whoever is choosing a key ---

def test_1password_lists_vaults_items_and_field_names_and_no_value():
    store, client = op_store()
    assert run(store.browse("research", "op://")) == [stores.Entry("Agents", "op://Agents")]
    items = run(store.browse("research", "op://Agents"))
    assert [(e.label, e.ref, e.final) for e in items] == [("Movies", "op://Agents/Movies", False), ("Twin", "op://Agents/i2", False),
                                                           ("Twin", "op://Agents/i3", False)]  # no archived item; a shared name by id
    fields = run(store.browse("research", "op://Agents/Movies"))
    assert [(e.label, e.ref, e.final) for e in fields] == [("api key", "op://Agents/Movies/api key", True), ("dup", "op://Agents/Movies/f3", True),
                                                            ("dup", "op://Agents/Movies/f4", True)]  # no field without a value
    assert KEY not in repr((items, fields))
    for e in fields[:1]:  # what it offers is a reference the store reads
        assert run(store.resolve("research", e.ref)) == KEY
    assert run(store.browse("research", "op://v1/i2")) == []  # by id works too
    # The lists are the ones calls already keep: looking costs one read of the item and nothing else.
    assert client.calls.count("vaults.list") == 1 and client.calls.count(("items.list", "v1")) == 1


def test_1password_names_that_a_reference_cannot_hold_are_given_by_id():
    client = FakeOp([{"id": "v1", "title": "With/Slash", "items": [{"id": "i1", "title": " padded ", "fields": [("f1", "", "x"), ("f2", "a/b", "y")]}]},
                     {"id": "v2", "title": "v1", "items": []}, {"id": "v3", "title": "", "items": []}])
    store, _ = op_store(client)
    assert [(e.label, e.ref) for e in run(store.browse("research", "op://"))] == [("v1", "op://v2"), ("v3", "op://v3"), ("With/Slash", "op://v1")]
    assert [(e.label, e.ref) for e in run(store.browse("research", "op://v1"))] == [(" padded ", "op://v1/i1")]
    assert [(e.label, e.ref) for e in run(store.browse("research", "op://v1/i1"))] == [("a/b", "op://v1/i1/f2"), ("f1", "op://v1/i1/f1")]


@pytest.mark.parametrize("at,code", [("op://a/b/c", "bad_ref"), ("op:///x", "bad_ref"), ("op://a/", "bad_ref"), ("op:// a", "bad_ref"),
                                     ("op://Nope", "not_found"), ("op://Agents/Nope", "not_found"), ("op://Agents/Twin", "not_found")])
def test_1password_browse_refuses(at, code):
    fails(op_store()[0].browse("research", at), code)


def test_1password_browse_needs_the_agents_own_account_and_hides_sdk_errors():
    store, _ = op_store(tokens={"research": "tok-r"})
    assert "assistant has no 1Password" in fails(store.browse("assistant", "op://"), "denied")
    store, _ = op_store(FakeOp(op_vaults(), fail=RuntimeError(f"it said {KEY}")))
    assert KEY not in fails(store.browse("research", "op://Agents"), "unreachable")


def test_secrets_browse_picks_the_store_and_says_when_one_cannot_list():
    class Bare:
        async def check(self, agent, ref): ...
        async def resolve(self, agent, ref): ...
    keys = Secrets({"op": op_store()[0], "bare": Bare()})
    assert run(keys.browse("research", "op://"))[0].label == "Agents"
    assert "cannot be listed" in fails(keys.browse("research", "bare://"), "no_store")
    fails(keys.browse("research", "nope://"), "no_store")
    fails(keys.browse("research", "no scheme"), "bad_ref")


def test_a_store_that_does_not_answer_a_listing_is_given_up_on(monkeypatch):
    class Slow:
        async def browse(self, agent, at):
            await asyncio.sleep(5)
    monkeypatch.setattr(stores, "STORE_TIMEOUT", 0.05)
    fails(Secrets({"slow": Slow()}).browse("research", "slow://"), "unreachable")


def test_vault_lists_a_folder_and_a_secrets_field_names():
    asked = []

    def read(addr, path, creds):
        asked.append(path)
        return {"key": KEY, "n": 1, "none": "", "b": "x"}

    def names(addr, path, creds):
        asked.append(path)
        return ["zeta", "Alpha/", "has space", ".."]
    s = VaultStore(Context(env={"VAULT_ADDR": "https://vault.example"}), read, names)
    assert [(e.label, e.ref, e.final) for e in run(s.browse("research", "vault://kv/apis/"))] == [
        ("Alpha/", "vault://kv/apis/Alpha/", False), ("zeta", "vault://kv/apis/zeta", False)]
    assert [(e.label, e.ref, e.final) for e in run(s.browse("research", "vault://kv/"))][0] == ("Alpha/", "vault://kv/Alpha/", False)
    fields = run(s.browse("research", "vault://kv/apis/zeta"))
    assert [(e.label, e.ref, e.final) for e in fields] == [("b", "vault://kv/apis/zeta#b", True), ("key", "vault://kv/apis/zeta#key", True)]
    assert asked == ["kv/metadata/apis", "kv/metadata", "kv/data/apis/zeta"] and KEY not in repr(fields)
    assert VaultStore.parse(fields[1].ref) == ("kv/data/apis/zeta", "key")
    for bad in ("vault://", "vault://kv", "vault://kv/../x/", "vault://kv/a/..", "vault://kv/a b/", "vault://kv//", "vault://kv/a#b"):
        fails(s.browse("research", bad), "bad_ref")
    assert len(asked) == 3


@pytest.mark.parametrize("status,code", [(403, "denied"), (404, "not_found"), (500, "unreachable"), (None, "unreachable")])
def test_vault_listing_errors(status, code):
    def names(addr, path, creds):
        raise vault.VaultError("GET x: HTTP", status)
    fails(VaultStore(Context(env={"VAULT_ADDR": "https://vault.example"}), names=names).browse("research", "vault://kv/apis/"), code)
    assert "VAULT_ADDR" in fails(VaultStore(Context(env={}), names=names).browse("research", "vault://kv/apis/"), "unreachable")


def test_vault_list_against_a_server_logs_in_lists_and_revokes(tmp_path):
    (tmp_path / "role_id").write_text("r\n")
    (tmp_path / "secret_id").write_text("s\n")

    class Listing(FakeVault):
        def _do(self):
            if self.path == "/v1/kv/metadata/apis?list=true":
                FakeVault.log.append((self.command, self.path, self.headers.get("X-Vault-Token")))
                raw = json.dumps({"data": {"keys": ["movies", "more/", 7]}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                super()._do()
        do_GET = do_POST = _do
    server = HTTPServer(("127.0.0.1", 0), Listing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeVault.log.clear()
    try:
        s = VaultStore(Context(env={"VAULT_ADDR": f"http://127.0.0.1:{server.server_port}", "CREDBROKER_VAULT_CREDS": str(tmp_path)}))
        assert [e.ref for e in run(s.browse("research", "vault://kv/apis/"))] == ["vault://kv/apis/more/", "vault://kv/apis/movies"]
        assert FakeVault.log == [("POST", "/v1/auth/approle/login", None), ("GET", "/v1/kv/metadata/apis?list=true", "t-1"),
                                 ("POST", "/v1/auth/token/revoke-self", "t-1")]
        assert [e.ref for e in run(s.browse("research", "vault://kv/apis/movies"))] == ["vault://kv/apis/movies#key"]
        fails(s.browse("research", "vault://kv/nope/"), "not_found")
        assert FakeVault.log[-1] == ("POST", "/v1/auth/token/revoke-self", "t-1")
    finally:
        server.shutdown()
        server.server_close()
