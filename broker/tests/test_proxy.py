"""The API proxy, against an API that tries to get the key back to the caller."""
import asyncio
import base64
import dataclasses
import gzip
import html
import json
import logging
import os
import pathlib
import re
import socket
import ssl
import subprocess
import threading
import time
import zlib
from urllib.parse import quote

import pytest

from credbroker import grants, proxy
from credbroker.config import Agent
from credbroker.proxy import REDACTED, Finder, Proxy, Refusal
from credbroker.store import Store
from credbroker.stores import SecretError, Secrets

ME = os.getuid()
# Has the characters that change under URL, JSON, HTML and base64 encoding.
KEY = 'the value "no answer" can\'t hold/+&=<?> 42?'
GONE = REDACTED.decode()


class Api:
    """A stand-in API on 127.0.0.1. `answer(request bytes) -> response bytes`, sent as it is."""

    def __init__(self, answer=None, tls=None):
        self.requests, self.answer, self._tls = [], answer or self.echo, tls
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    @staticmethod
    def echo(request: bytes) -> bytes:
        return ok(request)

    def _run(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            if self._tls:
                conn = self._tls.wrap_socket(conn, server_side=True)
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                more = conn.recv(65536)
                if not more:
                    return
                data += more
            head, _, body = data.partition(b"\r\n\r\n")
            want = next((int(l.split(b":")[1]) for l in head.split(b"\r\n") if l.lower().startswith(b"content-length:")), 0)
            while len(body) < want:
                body += conn.recv(65536)
            self.requests.append(head + b"\r\n\r\n" + body)
            out = self.answer(self.requests[-1])
            for part in ([out] if isinstance(out, bytes) else out):
                conn.sendall(part)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._sock.close()


def dead_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


def ok(body: bytes, extra: bytes = b"", status: bytes = b"200 OK") -> bytes:
    return b"HTTP/1.1 " + status + b"\r\nContent-Type: text/plain\r\n" + extra + b"Content-Length: %d\r\n\r\n" % len(body) + body


class FakeStore:
    def __init__(self, value=KEY):
        self.value, self.checks, self.reads, self.fail_check, self.fail_read = value, 0, 0, None, None

    async def check(self, agent, ref):
        self.checks += 1
        if self.fail_check:
            raise self.fail_check

    async def resolve(self, agent, ref):
        self.reads += 1
        if self.fail_read:
            raise self.fail_read
        return self.value


async def yes(call):
    return "once"


class Env:
    def __init__(self, tmp_path, api=None, approve=yes, toml=None, agents=None, **proxy_args):
        self.tmp, self.api = tmp_path, api
        self.store = Store(tmp_path / "b.db")
        self.keys = FakeStore()
        self.asked = []

        async def approving(call):
            self.asked.append(call)
            return await approve(call)
        self.proxy = Proxy(agents if agents is not None else {ME: Agent(name="research", uid=ME)}, self.store,
                           Secrets({"test": self.keys}), approving if approve else proxy.deny, **proxy_args)
        self.grant(toml or GRANT)

    def grant(self, toml, resolve=None):
        port = self.api.port if self.api else 1
        for g in grants.parse(toml.replace("PORT", str(port)), resolve or grants.lookup):
            self.store.save_api_grant(g, "test")

    def run(self, client):
        """`await client(connect)` with the proxy listening; `connect()` opens a connection to it."""
        async def go():
            server = await self.proxy.serve(str(self.tmp / "api.sock"), group=None)
            try:
                return await client(lambda: asyncio.open_unix_connection(str(self.tmp / "api.sock")))
            finally:
                server.close()
        return asyncio.run(go())

    def send(self, raw: bytes) -> tuple[int, dict, bytes]:
        async def client(connect):
            r, w = await connect()
            w.write(raw)
            await w.drain()
            data = await asyncio.wait_for(r.read(-1), 20)
            w.close()
            return data
        return answer(self.run(client))

    def get(self, path="/api/items", host="movies", extra=b"", method=b"GET", body=b""):
        length = b"Content-Length: %d\r\n" % len(body) if body else b""
        return self.send(method + b" " + path.encode() + b" HTTP/1.1\r\nHost: " + host.encode() + b"\r\n" + extra + length + b"\r\n" + body)


GRANT = '''
[apis.movies]
upstream = "http://127.0.0.1:PORT"
allow_plain_http = true
secret = "test://movies"
header = "X-Api-Key: {secret}"
agents = ["research"]
[[apis.movies.rules]]
name = "read"
match = ["GET /api/**", "HEAD /api/**"]
[[apis.movies.rules]]
name = "write"
match = ["POST /api/items", "DELETE /api/items/*"]
longest = "once"
'''


@pytest.fixture
def api():
    a = Api()
    yield a
    a.close()


@pytest.fixture
def env(tmp_path, api):
    return Env(tmp_path, api)


def sub(tmp_path, name):
    (tmp_path / str(name)).mkdir()
    return tmp_path / str(name)


def answer(data: bytes) -> tuple[int, dict, bytes]:
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for l in lines[1:]:
        k, _, v = l.partition(":")
        headers.setdefault(k.lower(), []).append(v.strip())
    return (int(lines[0].split()[1]) if lines[0] else 0), headers, body


def anywhere(status, headers, body) -> bytes:
    return str(status).encode() + json.dumps(headers).encode() + body


# --- an ordinary call ---

def test_the_broker_makes_the_call_with_the_key_and_the_agent_never_sends_it(env, api):
    status, headers, body = env.get("/api/items?page=2&q=a%20b", extra=(
        b"Authorization: Bearer mine\r\nX-API-KEY: mine\r\nVouch-Reason: weekly   report\r\nX-Forwarded-For: 10.0.0.9\r\n"
        b"Proxy-Authorization: Basic eA==\r\nAccept: application/json\r\nAccept-Encoding: gzip\r\nCookie: a=b\r\n"))
    assert status == 200
    sent = api.requests[0].decode()
    line, *rest = sent.split("\r\n")
    assert line == "GET /api/items?page=2&q=a%20b HTTP/1.1"
    got = {l.split(":")[0].lower(): l.partition(": ")[2] for l in rest if l}
    assert got == {"accept": "application/json", "host": f"127.0.0.1:{api.port}", "x-api-key": KEY,
                   "accept-encoding": "identity", "connection": "close"}
    assert "mine" not in sent and "weekly" not in sent
    assert headers["connection"] == ["close"] and "vouch-error" not in headers
    assert KEY.encode() not in anywhere(status, headers, body) and GONE.encode() in body
    call = env.asked[0]
    assert (call.agent, call.grant.name, call.rule.name, call.method, call.path, call.query, call.reason) == (
        "research", "movies", "read", "GET", "/api/items", "page=2&q=a%20b", "weekly report")
    assert KEY not in repr(call)


def test_a_body_is_sent_on_and_the_answer_comes_back(tmp_path):
    api = Api(lambda req: ok(b'{"id": 7}', b"X-Request-Id: abc\r\n", b"201 Created"))
    env = Env(tmp_path, api)
    status, headers, body = env.get("/api/items", method=b"POST", body=b'{"title": "A"}', extra=b"Content-Type: application/json\r\n")
    assert (status, body, headers["x-request-id"]) == (201, b'{"id": 7}', ["abc"])
    assert api.requests[0].endswith(b'\r\n\r\n{"title": "A"}') and b"content-length: 14" in api.requests[0].lower()
    assert env.asked[0].body == b'{"title": "A"}' and env.asked[0].content_type == "application/json" and env.asked[0].rule.name == "write"


def test_head_and_an_answer_with_no_body(tmp_path):
    api = Api(lambda req: b"HTTP/1.1 204 No Content\r\n\r\n" if req.startswith(b"GET") else b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n")
    env = Env(tmp_path, api)
    assert env.get("/api/x")[::2] == (204, b"")
    assert env.get("/api/x", method=b"HEAD")[::2] == (200, b"")


def test_the_upstream_base_path_goes_in_front(tmp_path, api):
    env = Env(tmp_path, api, toml=GRANT.replace(":PORT", ":PORT/base/v1"))
    assert env.get("/api/items?x=1")[0] == 200
    assert api.requests[0].startswith(b"GET /base/v1/api/items?x=1 HTTP/1.1\r\n")


# --- refusals, each with its Vouch-Error ---

def refused(result, status, code):
    assert result[0] == status and result[1]["vouch-error"] == [code], result
    assert json.loads(result[2])["error"] == code
    return json.loads(result[2])["message"]


def test_until_the_phone_can_be_asked_every_call_is_denied(tmp_path, api):
    env = Env(tmp_path, api, approve=None)
    refused(env.get(), 403, "denied")
    assert api.requests == [] and env.keys.reads == 0


def test_a_proxy_built_without_an_approver_denies(tmp_path, api):
    """The default is the only thing between an agent and every API until the phone can be asked."""
    import inspect
    assert inspect.signature(Proxy).parameters["approve"].default is proxy.deny
    assert asyncio.run(proxy.deny(None)) == "deny"
    env = Env(tmp_path, api)
    env.proxy = Proxy({ME: Agent(name="research", uid=ME)}, env.store, Secrets({"test": env.keys}))
    assert env.proxy.approve is proxy.deny
    refused(env.get(), 403, "denied")
    refused(env.get(method=b"POST", body=b"{}"), 403, "denied")
    assert api.requests == [] and env.keys.reads == 0


@pytest.mark.parametrize("said", ["", None, "yes", "allow", "allowed", "approved", "ok", "ONCE", "once ", " once", "Always", "deny",
                                  "denied", "cancelled", "pending", "error", True, 1, b"once", ["once"], ("once",), "once\n"])
def test_only_the_four_known_answers_let_a_call_through(tmp_path, api, said):
    """Anything else is a refusal: an approver that fails or changes must not fail open."""
    async def approve(call):
        return said
    env = Env(tmp_path, api, approve=approve)
    refused(env.get(), 403, "denied")
    assert len(env.asked) == 1 and api.requests == [] and env.keys.reads == 0


@pytest.mark.parametrize("said", ["once", "timed", "always", "standing"])
def test_each_known_answer_lets_the_call_through(tmp_path, api, said):
    async def approve(call):
        return said
    assert Env(tmp_path, api, approve=approve).get()[0] == 200 and len(api.requests) == 1


def test_the_broker_as_it_starts_asks_the_phone_and_makes_no_call_without_an_answer(tmp_path, api, monkeypatch):
    """server.run() is the only place the real proxy is built. It must be given the approver that asks
    Vouch, and with nobody there to answer, no call gets out. (Until API 7 this pinned "denies every call".)"""
    import grp

    from credbroker import server
    from credbroker.config import Config
    Env(tmp_path, api)  # saves the grant in the database the broker will open
    keys = FakeStore()
    monkeypatch.setattr(server, "Bus", lambda *a: pytest.fail("MQTT is off"))
    from credbroker.config import AdminPage
    # The admin page has its own test (test_admin.py); here it would only take a port.
    monkeypatch.setattr(server.config, "load", lambda: Config({ME: Agent(name="research", uid=ME)}, admin=AdminPage(enabled=False)))
    monkeypatch.setattr("credbroker.bootstrap.load_secrets", lambda: {})
    monkeypatch.setattr(server.stores, "load", lambda ctx: {"test": keys})
    monkeypatch.setattr(server.config, "DB_PATH", str(tmp_path / "b.db"))
    monkeypatch.setattr(server.config, "SOCKET_PATH", str(tmp_path / "b.sock"))
    monkeypatch.setattr(server.config, "API_SOCKET_PATH", str(tmp_path / "api.sock"))
    monkeypatch.setattr(server.config, "VOUCH_SOCKET", str(tmp_path / "vouch.sock"))
    monkeypatch.setattr(server.grp, "getgrnam", lambda name: grp.getgrgid(os.getgid()))
    built = []
    real = server.Proxy
    monkeypatch.setattr(server, "Proxy", lambda *a, **kw: built.append(real(*a, **kw)) or built[-1])

    async def go():
        task = asyncio.create_task(server.run())
        while not (tmp_path / "api.sock").exists() and not task.done():
            await asyncio.sleep(0.01)
        out = []
        for raw in (b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n",
                    b"POST /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: 2\r\n\r\n{}",
                    b"GET /api/items HTTP/1.1\r\nHost: other\r\n\r\n"):
            r, w = await asyncio.open_unix_connection(str(tmp_path / "api.sock"))
            w.write(raw)
            out.append(answer(await asyncio.wait_for(r.read(-1), 10)))
            w.close()
        out.append(os.stat(tmp_path / "api.sock").st_mode & 0o777)  # read while it is there: Python 3.13 removes it on close
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return out
    get, post, other, mode = asyncio.run(go())
    refused(get, 503, "approval_unavailable")   # no Vouch socket in this test: nobody can be asked
    refused(post, 503, "approval_unavailable")
    refused(other, 403, "no_grant")
    assert api.requests == [] and keys.reads == 0
    from credbroker.apiapprovals import ApiApprovals
    (p,) = built
    assert isinstance(p.approve, ApiApprovals) and p._finished == p.approve.finished and mode == 0o660
    assert p.approve.store is p.store and p.approve.vouch._path == str(tmp_path / "vouch.sock")


def test_denied_and_timed_out(tmp_path, api):
    async def no(call):
        return "deny"

    async def late(call):
        return "timeout"
    refused(Env(sub(tmp_path, "a"), api, approve=no).get(), 403, "denied")
    refused(Env(sub(tmp_path, "b"), api, approve=late).get(), 504, "timeout")
    assert api.requests == []


def test_no_such_api_or_not_yours(tmp_path, api):
    env = Env(tmp_path, api, toml=GRANT + GRANT.replace("apis.movies", "apis.books").replace('["research"]', '["assistant"]'))
    same = refused(env.get(host="nope"), 403, "no_grant")
    assert refused(env.get(host="books"), 403, "no_grant") == same  # an agent cannot tell which
    refused(env.get(host="movies.example.com"), 403, "no_grant")
    assert env.get(host="movies:80")[0] == 200 and env.get(host="MOVIES")[0] == 200
    refused(Env(sub(tmp_path, "s"), api, agents={ME + 1: Agent(name="research", uid=ME + 1)}).get(), 403, "no_grant")
    assert len(api.requests) == 2 and env.asked[0].grant.name == "movies"


@pytest.mark.parametrize("method,path", [
    (b"GET", "/other"), (b"POST", "/api/items/3"), (b"DELETE", "/api/items"), (b"PUT", "/api/items"), (b"TRACE", "/api/items"),
    (b"GET", "/api/../admin"), (b"GET", "/api/%2e%2e/admin"), (b"GET", "/api/x%2fy"), (b"GET", "/api/%252e%252e/x"), (b"GET", "/api//x"),
    (b"DELETE", "/api/items/3/../../admin"),
    (b"GET", "/api/..;/..;/..;/admin/users"), (b"GET", "/api/..;x/admin"), (b"GET", "/api/items;a=b"), (b"GET", "/api/items%3b"),
    (b"DELETE", "/api/items/7."), (b"DELETE", "/api/items/7%20"), (b"DELETE", "/api/items/7%2E"), (b"GET", "/api/items./x"),
])
def test_a_call_no_rule_allows(env, api, method, path):
    refused(env.get(path, method=method), 403, "not_allowed")
    assert api.requests == [] and env.asked == [] and env.keys.checks == 0


@pytest.mark.parametrize("target", [b"http://evil.example/api/items", b"https://127.0.0.1/api/items", b"//evil.example/api", b"*",
                                    b"evil.example:443"])
def test_the_agent_cannot_choose_where_the_call_goes(env, api, target):
    result = env.send(b"GET " + target + b" HTTP/1.1\r\nHost: movies\r\n\r\n")
    assert result[0] in (400, 403) and result[1]["vouch-error"][0] in ("bad_request", "not_allowed")
    assert api.requests == [] and env.asked == []


@pytest.mark.parametrize("raw", [
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\nabc",
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: 3\r\nContent-Length: 4\r\n\r\nabcd",
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\nX-A: 1\r\n folded: x\r\n\r\n",
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\nHost: books\r\n\r\n",
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\nX A: 1\r\n\r\n",
    b"GET /api/items\x00 HTTP/1.1\r\nHost: movies\r\n\r\n",
    b"GET /api/items HTTP/1.1\r\n\r\n",
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\nX-A: a\x00b\r\n\r\n",
    b"GET /api/it ems HTTP/1.1\r\nHost: movies\r\n\r\n",
    b"NOT HTTP AT ALL\r\n\r\n",
    b"GET /api/items HTTP/1.1\r\nHost: movies\r\n" + b"X-Pad: " + b"a" * 70000 + b"\r\n\r\n",
])
def test_a_request_that_could_be_read_two_ways_is_not_sent_on(env, api, raw):
    result = env.send(raw)
    assert result[0] == 400 and result[1]["vouch-error"] == ["bad_request"], result
    assert api.requests == [] and env.asked == []


def test_the_agent_cannot_add_or_replace_the_key_header(env, api):
    env.get(extra=b"x-api-key: mine\r\nX-Api-Key: mine2\r\nConnection: close, X-Secret-Hop\r\nX-Secret-Hop: 1\r\nVouch-Thing: 1\r\n")
    sent = api.requests[0].lower()
    assert sent.count(b"x-api-key:") == 1 and b"mine" not in sent and b"x-secret-hop" not in sent and b"vouch-" not in sent


def test_the_agent_cannot_ask_for_an_answer_in_pieces(tmp_path):
    """With Range passed on, an echoing API could be asked for the key a few bytes at a time."""
    def ranged(req):
        whole = b"key is " + next(l for l in req.split(b"\r\n") if l.startswith(b"X-Api-Key")).split(b": ")[1]
        if b"range:" in req.lower():
            return ok(whole[7:20], b"Content-Range: bytes 7-19/44\r\n", b"206 Partial Content")
        return ok(whole)
    api = Api(ranged)
    result = Env(tmp_path, api).get(extra=b"Range: bytes=7-19\r\nIf-Range: x\r\n")
    assert b"range" not in api.requests[0].lower() and result[0] == 200 and result[2] == b"key is " + REDACTED


OVERRIDES = [b"X-HTTP-Method-Override: DELETE", b"X-Method-Override: DELETE", b"X-HTTP-Method: DELETE", b"X-Original-URL: /admin",
             b"X-Rewrite-URL: /admin", b"X-Original-Host: evil.example", b"X-Host: evil.example", b"X-Real-IP: 127.0.0.1",
             b"Client-IP: 127.0.0.1", b"True-Client-IP: 127.0.0.1", b"CF-Connecting-IP: 127.0.0.1", b"Request-Range: bytes=0-5",
             b"Content-Range: bytes 0-5/10", b"Range: bytes=0-5", b"If-Range: x", b"Cookie: session=1", b"TE: trailers",
             b"Trailer: X-After", b"Upgrade: websocket", b"Via: 1.1 x", b"Forwarded: for=127.0.0.1", b"Accept-Encoding: gzip, br",
             b"X-Forwarded-Host: evil.example", b"Proxy-Authorization: Basic eA==", b"Authorization: Bearer mine", b"X-Api-Key: mine",
             b"X-Anything-Else: 1", b"Origin: https://evil.example", b"Referer: https://evil.example/"]


def test_only_a_short_list_of_headers_reaches_the_api(env, api):
    kept = [b"Accept: text/plain", b"Accept-Language: en", b"Content-Type: text/plain", b"User-Agent: agent/1", b"If-Match: \"a\"",
            b"If-None-Match: \"b\"", b"If-Modified-Since: Tue, 08 Dec 2026 10:00:00 GMT",
            b"If-Unmodified-Since: Tue, 08 Dec 2026 10:00:00 GMT", b"Idempotency-Key: abc-123"]
    assert env.get(extra=b"\r\n".join(OVERRIDES + kept) + b"\r\n")[0] == 200
    sent = [(n.lower(), v) for n, _, v in (l.partition(b": ") for l in api.requests[0].split(b"\r\n\r\n")[0].split(b"\r\n")[1:])]
    want = kept + [b"Host: 127.0.0.1:%d" % api.port, b"X-Api-Key: " + KEY.encode(), b"Accept-Encoding: identity", b"Connection: close"]
    assert sorted(sent) == sorted((n.lower(), v) for n, _, v in (l.partition(b": ") for l in want))


@pytest.mark.parametrize("header", OVERRIDES)
def test_a_header_that_could_change_the_call_is_not_sent_on(env, api, header):
    assert env.get(extra=header + b"\r\n", method=b"POST", body=b"x")[0] == 200
    name = header.split(b":")[0].lower()
    lines = [l.lower() for l in api.requests[0].split(b"\r\n\r\n")[0].split(b"\r\n")[1:]]
    if name in (b"x-api-key", b"accept-encoding"):
        assert [l for l in lines if l.startswith(name + b":")] in ([b"x-api-key: " + KEY.lower().encode()], [b"accept-encoding: identity"])
    else:
        assert not any(l.startswith(name + b":") for l in lines)


@pytest.mark.parametrize("name", [b"X_Api_Key", b"x-api_key", b"X_API_KEY", b"http_authorization", b"accept_encoding",
                                  b"transfer_encoding", b"content_length", b"host_", b"_", b"X_HTTP_Method_Override", b"Idempotency_Key"])
def test_a_header_name_with_an_underscore_is_refused(env, api, name):
    """Some servers read the underscore as a hyphen, and would see a second key header or a second length."""
    refused(env.get(extra=name + b": mine\r\n"), 400, "bad_request")
    assert api.requests == [] and env.asked == [] and env.keys.checks == 0


def test_a_grant_can_let_more_headers_through(tmp_path, api):
    env = Env(tmp_path, api, toml=GRANT.replace("agents =", 'forward = ["X-Request-Id", "Cookie-Consent"]\nagents ='))
    assert env.get(extra=b"x-request-id: r1\r\nCookie-Consent: yes\r\nX-Other: no\r\nCookie: a=b\r\n")[0] == 200
    sent = api.requests[0].lower()
    assert b"x-request-id: r1\r\n" in sent and b"cookie-consent: yes\r\n" in sent
    assert b"x-other" not in sent and b"cookie: " not in sent
    # Listed under Connection, it is the agent's own hop-by-hop header after all.
    env.get(extra=b"X-Request-Id: r2\r\nConnection: x-request-id\r\n")
    assert b"r2" not in api.requests[1]


def test_a_header_sent_twice_cannot_show_the_owner_one_thing_and_the_api_another(env, api):
    refused(env.get(extra=b"Content-Type: application/json\r\ncontent-type: text/plain\r\n", method=b"POST", body=b"{}"), 400, "bad_request")
    refused(env.get(extra=b"Vouch-Reason: tidy up\r\nVouch-Reason: delete everything\r\n"), 400, "bad_request")
    assert api.requests == [] and env.asked == []
    # Every Connection header counts, not only the last.
    env.get(extra=b"Connection: accept\r\nAccept: text/plain\r\nUser-Agent: a/1\r\nConnection: close\r\nConnection: user-agent\r\n")
    assert b"accept: text/plain" not in api.requests[0].lower() and b"user-agent" not in api.requests[0].lower()


@pytest.mark.parametrize("sent,shown", [
    (b"weekly   report", "weekly report"),
    ("caf\u00e9 list".encode(), "caf\u00e9 list"),
    ("pay \u202eeno on\u202c".encode(), "pay eno on"),                 # right-to-left override
    ("a\u200bb\u2066c\u2069\ufeffd\u00ade".encode(), "abcde"),         # zero width, isolates, BOM, soft hyphen
    ("line\u2028two\u0085three".encode(), "line two three"),
    (b"tab\there", "tab here"),
    (b"caf\xe9", "caf\u00e9"),                                           # not UTF-8: read as latin-1
    ("\u202e\u200b".encode(), None),
    (b"x" * 300, "x" * 200),
])
def test_the_reason_is_shown_without_anything_that_hides_or_reorders_text(env, api, sent, shown):
    assert env.get(extra=b"Vouch-Reason: " + sent + b"\r\n")[0] == 200
    assert env.asked[0].reason == shown and b"ouch" not in api.requests[0]


def test_part_of_an_answer_is_refused(tmp_path):
    k = KEY.encode()
    api = Api(lambda req: ok(k[3:9], b"Content-Range: bytes 3-8/44\r\n", b"206 Partial Content"))
    result = Env(tmp_path, api).get()
    refused(result, 502, "response_refused")
    assert k[3:9] not in result[2]


def changed_while_waiting(tmp_path, api, change):
    async def approve(call):
        change(env)
        return "once"
    env = Env(tmp_path, api, approve=approve)
    return env


@pytest.mark.parametrize("label,toml", [
    ("the agent taken off", GRANT.replace('["research"]', '["assistant"]')),
    ("the rule narrowed", GRANT.replace('"GET /api/**", "HEAD /api/**"', '"GET /api/public/**"')),
    ("the rule narrowed, another still covers the call", GRANT.replace('"GET /api/**", "HEAD /api/**"', '"HEAD /api/**"')
     .replace('"POST /api/items"', '"GET /api/items", "POST /api/items"')),
    ("the rule limited to once", GRANT.replace('match = ["GET /api/**", "HEAD /api/**"]', 'match = ["GET /api/**", "HEAD /api/**"]\nlongest = "once"')),
    ("another header", GRANT.replace("X-Api-Key: {secret}", "X-Other-Key: {secret}")),
    ("another key", GRANT.replace("test://movies", "test://other")),
    ("another address", GRANT.replace("127.0.0.1:PORT", "127.0.0.2:PORT")),
    ("a ca", GRANT.replace("secret =", 'ca = "/etc/credbroker/other.pem"\nsecret =')),
    ("more headers let through", GRANT.replace("agents =", 'forward = ["X-Other"]\nagents =')),
])
def test_a_grant_changed_while_the_phone_was_asked_stops_the_call(tmp_path, api, label, toml):
    env = changed_while_waiting(tmp_path, api, lambda env: env.grant(toml))
    refused(env.get(), 403, "not_allowed")
    assert len(env.asked) == 1 and api.requests == []


def test_a_grant_removed_while_the_phone_was_asked_stops_the_call(tmp_path, api):
    env = changed_while_waiting(tmp_path, api, lambda env: env.store.remove_api_grant("movies", "root"))
    refused(env.get(), 403, "not_allowed")
    assert len(env.asked) == 1 and api.requests == []


def test_a_change_that_leaves_the_approved_rule_as_it_was_lets_the_call_go(tmp_path, api):
    toml = GRANT.replace('["research"]', '["research", "assistant"]').replace('"DELETE /api/items/*"', '"DELETE /api/items/*/x"')
    env = changed_while_waiting(tmp_path, api, lambda env: env.grant(toml + "\n"))
    assert env.get()[0] == 200 and len(api.requests) == 1


def test_a_query_with_a_fragment_is_refused(env, api):
    refused(env.get("/api/items?a=1#frag"), 400, "bad_request")
    assert api.requests == []


def test_a_body_over_the_limit_is_refused(tmp_path, monkeypatch):
    api = Api(lambda req: ok(b"stored"))
    env = Env(tmp_path, api)
    monkeypatch.setattr(proxy, "MAX_BODY", 1000)
    refused(env.get("/api/items", method=b"POST", body=b"x" * 1001), 413, "request_too_large")
    assert env.get("/api/items", method=b"POST", body=b"x" * 1000)[0] == 200
    assert len(api.requests) == 1


# --- the key store ---

def test_a_key_that_cannot_be_read_never_reaches_the_phone(env, api):
    env.keys.fail_check = SecretError("not_found", f"quoted by mistake: {KEY}")
    message = refused(env.get(), 502, "store_unavailable")
    assert KEY not in message and env.asked == [] and api.requests == []


def test_a_key_that_cannot_be_read_after_approval(env, api):
    env.keys.fail_read = SecretError("unreachable", "1Password could not be read: TimeoutError")
    refused(env.get(), 502, "store_unavailable")
    assert len(env.asked) == 1 and api.requests == []


@pytest.mark.parametrize("value", ["short", "1234567", "line\nbreak in the key", "café au lait key", "tab\tin the key"])
def test_a_key_that_cannot_be_kept_out_of_answers_is_not_used(env, api, value):
    env.keys.value = value
    refused(env.get(), 502, "store_unavailable")
    assert api.requests == []


@pytest.mark.parametrize("value", [KEY + " ", " " + KEY, KEY + "\u00a0"])
def test_a_key_with_a_space_at_either_end_is_not_used(tmp_path, value):
    """The API would trim it, and the key it echoed would not be the text that was sent."""
    api = Api(lambda req: ok(next(l for l in req.split(b"\r\n") if l.startswith(b"X-Api-Key")).split(b":")[1].strip()))
    env = Env(tmp_path, api)
    env.keys.value = value
    result = env.get()
    refused(result, 502, "store_unavailable")
    assert api.requests == [] and KEY.encode() not in anywhere(*result)


def test_calls_that_are_denied_do_not_each_read_the_store(tmp_path, api):
    """Every call is denied today, and each one read 1Password, which allows 1,000 reads a day."""
    env = Env(tmp_path, api, approve=None)
    for _ in range(30):
        refused(env.get(), 403, "denied")
    assert (env.keys.checks, env.keys.reads) == (1, 0)


def test_an_agent_has_so_many_calls_a_minute_before_the_store_is_asked(tmp_path, api, monkeypatch):
    monkeypatch.setattr(proxy, "MAX_PER_MINUTE", 5)
    now = [0.0]
    env = Env(tmp_path, api, clock=lambda: now[0])
    env.keys.fail_check = SecretError("unreachable", "down")
    for _ in range(5):
        refused(env.get(), 502, "store_unavailable")
    refused(env.get(), 429, "busy")
    refused(env.get("/nope"), 403, "not_allowed")  # a call no rule allows is not counted and costs nothing
    now[0] = 59.9
    refused(env.get(), 429, "busy")
    now[0] = 60.0
    refused(env.get(), 502, "store_unavailable")
    assert env.asked == [] and api.requests == []


def test_only_the_code_of_a_store_error_is_logged(env, api, caplog):
    """The text is the store's own, and a store from another package could put a value in it."""
    env.keys.fail_check = SecretError("not_found", f"quoted by mistake: {KEY}")
    with caplog.at_level(logging.DEBUG):
        refused(env.get(), 502, "store_unavailable")
        env.keys.fail_check = None
        env.proxy.secrets.forget()
        env.keys.fail_read = SecretError("denied", f"quoted again: {KEY}")
        refused(env.get(), 502, "store_unavailable")
    assert "the key cannot be read: not_found" in caplog.text and "the key cannot be read: denied" in caplog.text
    assert KEY not in caplog.text and "quoted" not in caplog.text


def test_a_grant_that_changed_takes_its_kept_key_with_it(tmp_path, api):
    env = changed_while_waiting(tmp_path, api, lambda env: None)
    assert env.get()[0] == 200 and env.proxy.secrets.known("research", "test://movies")
    env.proxy.approve = changed_while_waiting(sub(tmp_path, "x"), api, lambda _: env.store.remove_api_grant("movies", "root")).proxy.approve
    refused(env.get(), 403, "not_allowed")
    assert not env.proxy.secrets.known("research", "test://movies")


def test_the_store_is_checked_once_then_trusted_for_a_minute(env, api):
    for _ in range(3):
        assert env.get()[0] == 200
    assert (env.keys.checks, env.keys.reads) == (1, 1)


# --- an API that hands the key back ---

def echo_everywhere(req: bytes) -> bytes:
    """Returns what it was sent, in the body and in a header, the way a debug endpoint would."""
    head = req.split(b"\r\n\r\n")[0]
    key_line = next(l for l in head.split(b"\r\n") if l.lower().startswith((b"x-api-key:", b"authorization:")))
    value = key_line.split(b": ", 1)[1]
    return ok(head, b"X-Echo: " + value + b"\r\n")


def test_an_echo_endpoint_does_not_return_the_key(tmp_path):
    api = Api(echo_everywhere)
    env = Env(tmp_path, api)
    result = env.get()
    assert result[0] == 200 and KEY.encode() not in anywhere(*result)
    assert result[1]["x-echo"] == [GONE] and b"x-api-key: " + REDACTED in result[2].lower()
    assert result[1]["content-length"] == [str(len(result[2]))]


def encodings(value: str):
    raw = value.encode()
    yield "plain", raw
    yield "url", quote(raw, safe="").encode()
    yield "url, every byte, lower-case hex", "".join(f"%{b:02x}" for b in raw).encode()
    yield "url, slashes kept", quote(raw).encode()
    yield "form", quote(raw, safe="").replace("%20", "+").encode()
    yield "json", json.dumps({"k": value}).encode()
    yield "json in json", json.dumps(json.dumps({"k": value})).encode()
    yield "url twice", quote(quote(raw, safe=""), safe="").encode()
    yield "html", html.escape(value).encode()
    yield "hex", raw.hex().encode()
    yield "HEX", raw.hex().upper().encode()
    yield "utf-16", value.encode("utf-16-le")
    yield "base64", base64.b64encode(raw)
    yield "base64 url-safe", base64.urlsafe_b64encode(raw)
    yield "base64 unpadded", base64.b64encode(raw).rstrip(b"=")
    for lead in (b"X-Api-Key: ", b"a", b"ab", b"abc", b'{"headers": {"x-api-key": "'):
        for tail in (b"", b"\r\n", b'"}}', b"zz"):
            yield f"base64 inside {lead!r}...{tail!r}", base64.b64encode(lead + raw + tail)


def test_the_test_key_changes_under_each_encoding():
    raw = KEY.encode()
    assert base64.b64encode(raw) != base64.urlsafe_b64encode(raw) and all(c in KEY for c in "/+='\"&< ")


def dialects(value: str):
    """How other stacks write the same text. Each is the key and nothing else, so the answer can be checked whole."""
    raw, as_json = value.encode(), json.dumps(value)[1:-1]
    yield "json, PHP: slash escaped", as_json.replace("/", "\\/").encode()
    for case in (str.lower, str.upper):
        yield f"json, Go and Gson: {case.__name__} hex", "".join(
            "\\u" + case(f"{ord(c):04x}") if c in "&<>='" else c for c in as_json).encode()
    yield "json, PHP with every hex flag", "".join(
        f"\\u{ord(c):04X}" if c in "&<>'\"" else "\\/" if c == "/" else c for c in value).encode()
    yield "javascript: hex escapes", "".join(c if c.isalnum() else f"\\x{ord(c):02x}" for c in value).encode()
    yield "html: decimal entities", "".join(c if c.isalnum() or c == " " else f"&#{ord(c)};" for c in value).encode()
    yield "html: plus and apostrophe only", value.replace("&", "&amp;").replace("+", "&#43;").replace("'", "&#39;").encode()
    yield "html: hex entities", "".join(c if c.isalnum() else f"&#x{ord(c):x};" for c in value).encode()
    yield "html: HEX entities, padded", "".join(c if c.isalnum() else f"&#X{ord(c):04X};" for c in value).encode()
    yield "html: named entities", html.escape(value).replace("/", "&sol;").replace("+", "&plus;").replace("=", "&equals;").encode()
    yield "html inside json", json.dumps(html.escape(value))[1:-1].replace("/", "\\/").encode()
    yield "json inside html", html.escape(json.dumps(value)[1:-1]).encode()
    yield "url: case mixed in one text", "".join(
        (f"%{b:02x}" if i % 2 else f"%{b:02X}") if not chr(b).isalnum() else chr(b) for i, b in enumerate(raw)).encode()
    yield "url, then json", json.dumps(quote(value, safe=""))[1:-1].encode()
    yield "json, then url", quote(as_json.replace("/", "\\/"), safe="").encode()
    yield "json three deep", json.dumps(json.dumps(as_json)[1:-1])[1:-1].encode()


@pytest.mark.parametrize("label,encoded", list(dialects(KEY)), ids=[l for l, _ in dialects(KEY)])
def test_the_key_is_removed_in_each_stacks_dialect(tmp_path, label, encoded):
    assert KEY.encode() not in encoded or label.startswith("html: plus")
    api = Api(lambda req: ok(b'{"k": "' + encoded + b'"}', b"X-Debug: " + encoded + b"\r\n"))
    result = Env(tmp_path, api).get()
    assert result[0] == 200 and result[2] == b'{"k": "' + REDACTED + b'"}' and result[1]["x-debug"] == [GONE]


@pytest.mark.parametrize("lead", [40, 41, 42, 50, 55, 56])
@pytest.mark.parametrize("wrap", [b"\n", b"\r\n", b"\\n", b"\\r\\n", b" "])
def test_base64_broken_across_lines_with_the_key_over_a_break(tmp_path, lead, wrap):
    packed = base64.encodebytes(b"a" * lead + KEY.encode() + b" and the rest of it")
    assert base64.b64encode(KEY.encode())[4:-4] not in packed  # a break falls inside the key
    packed = packed.strip().replace(b"\n", wrap)
    result = Env(tmp_path, Api(lambda req: ok(b"<" + packed + b">"))).get()
    assert result[0] == 200 and REDACTED in result[2]
    left, right = result[2][1:-1].replace(wrap, b"").split(REDACTED)
    assert set(base64.b64decode(left[:len(left) // 4 * 4])) <= {ord("a")}
    for cut in range(4):
        plain = base64.b64decode(right[cut:len(right) - (len(right) - cut) % 4])
        assert not any(KEY[i:i + 6].encode() in plain for i in range(len(KEY) - 6))


@pytest.mark.parametrize("label,encoded", list(encodings(KEY)), ids=[l for l, _ in encodings(KEY)])
def test_the_key_is_removed_however_the_api_encodes_it(tmp_path, label, encoded):
    api = Api(lambda req: ok(b"before " + encoded + b" after", b"X-Debug: " + encoded.replace(b"\r\n", b"") + b"\r\n"))
    env = Env(tmp_path, api)
    result = env.get()
    assert result[0] == 200
    out = anywhere(*result)
    assert encoded not in out and KEY.encode() not in out and REDACTED in result[2]
    # What is left decodes to nothing that holds a run of the key.
    for piece in result[2].split(REDACTED) + [h.encode() for h in result[1].get("x-debug", [""])[0].split(GONE)]:
        for pad in (b"", b"=", b"==", b"A", b"AA", b"AAA"):
            for cut in range(4):
                try:
                    plain = base64.b64decode(piece.strip(b" beforaft")[cut:] + pad, validate=False)
                except ValueError:
                    continue
                assert not any(KEY[i:i + 12].encode() in plain for i in range(len(KEY) - 12))


def test_basic_auth_is_sent_and_its_echo_removed(tmp_path):
    api = Api(echo_everywhere)
    env = Env(tmp_path, api, toml=GRANT.replace('header = "X-Api-Key: {secret}"', 'basic = true\nusername = "svc"'))
    result = env.get(extra=b"Authorization: Basic bWluZTptaW5l\r\n")
    token = base64.b64encode(f"svc:{KEY}".encode())
    assert b"Authorization: Basic " + token + b"\r\n" in api.requests[0] and api.requests[0].lower().count(b"authorization:") == 1
    out = anywhere(*result)
    assert token not in out and token[:-4] not in out and KEY.encode() not in out and result[1]["x-echo"] == [GONE]


def test_a_bearer_header_echoed_whole_or_in_base64(tmp_path):
    def answer(req):
        line = next(l for l in req.split(b"\r\n") if l.lower().startswith(b"authorization:"))
        return ok(line + b"|" + base64.b64encode(line) + b"|" + base64.b64encode(req.split(b"\r\n\r\n")[0]))
    env = Env(tmp_path, Api(answer), toml=GRANT.replace("X-Api-Key: {secret}", "Authorization: Bearer {secret}"))
    result = env.get()
    assert result[2].count(REDACTED) == 3 and KEY.encode() not in result[2]
    for piece in result[2].split(b"|")[1:]:
        for part in piece.split(REDACTED):
            for cut in range(4):
                plain = base64.b64decode(part[cut:] + b"==", validate=False) if len(part[cut:]) % 4 != 1 else b""
                assert KEY[:10].encode() not in plain and KEY[-10:].encode() not in plain


def test_a_chunked_answer_with_the_key_split_across_chunks(tmp_path):
    k = KEY.encode()

    def chunked(req):
        parts = [b"start ", k[:5], k[5:20], k[20:], b" end"]
        return [b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"] + [b"%x\r\n%s\r\n" % (len(p), p) for p in parts] + [b"0\r\n\r\n"]
    result = Env(tmp_path, Api(chunked)).get()
    assert result[0] == 200 and result[2] == b"start " + REDACTED + b" end"
    assert "transfer-encoding" not in result[1] and result[1]["content-length"] == [str(len(result[2]))]


@pytest.mark.parametrize("name,pack", [("gzip", gzip.compress), ("x-gzip", gzip.compress), ("deflate", zlib.compress),
                                       ("deflate", lambda b: zlib.compress(b)[2:-4]), ("GZIP", gzip.compress)])
def test_a_compressed_answer_is_unpacked_searched_and_returned_plain(tmp_path, name, pack):
    body = pack(b"compressed " + KEY.encode() + b" inside")
    result = Env(tmp_path, Api(lambda req: ok(body, b"Content-Encoding: " + name.encode() + b"\r\n"))).get()
    assert result[0] == 200 and result[2] == b"compressed " + REDACTED + b" inside" and "content-encoding" not in result[1]


@pytest.mark.parametrize("extra,body", [
    (b"Content-Encoding: br\r\n", b"\x0b\x05\x80" + KEY.encode()),
    (b"Content-Encoding: zstd\r\n", KEY.encode()),
    (b"Content-Encoding: gzip, gzip\r\n", gzip.compress(gzip.compress(KEY.encode()))),
    (b"Content-Encoding: gzip\r\n", b"not gzip at all " + KEY.encode()),
    (b"Content-Encoding: gzip\r\n", gzip.compress(KEY.encode() * 50)[:-12]),
    (b"Content-Encoding: deflate\r\n", KEY.encode()),
])
def test_an_answer_the_broker_cannot_read_is_refused_whole(tmp_path, extra, body):
    result = Env(tmp_path, Api(lambda req: ok(body, extra))).get()
    refused(result, 502, "response_refused")
    assert KEY.encode() not in anywhere(*result)


def test_unpacking_never_holds_more_than_the_limit(monkeypatch):
    """The refusal alone is not the bound: without a cap on each step, the whole of it is in memory first."""
    monkeypatch.setattr(proxy, "MAX_BODY", 100_000)
    real, most = zlib.decompressobj, []

    class Watched:
        def __init__(self, *a):
            self._d = real(*a)

        def decompress(self, data, max_length=0):
            out = self._d.decompress(data, max_length)
            most.append(len(out) if max_length else float("inf"))
            return out

        def __getattr__(self, name):
            return getattr(self._d, name)
    monkeypatch.setattr(proxy.zlib, "decompressobj", Watched)
    for name, bomb in (("gzip", gzip.compress(b"\0" * 5_000_000)), ("deflate", zlib.compress(b"\0" * 5_000_000)),
                       ("gzip", gzip.compress(b"a" * 60_000) + gzip.compress(b"b" * 60_000))):
        most.clear()
        with pytest.raises(Refusal) as e:
            proxy._inflate(bomb, name)
        assert e.value.code == "response_refused" and "larger than the broker passes on" in str(e.value)
        assert most and max(most) <= 100_001
    # Exactly the limit is passed on, and one byte more is not.
    assert proxy._inflate(gzip.compress(b"a" * 100_000), "gzip") == b"a" * 100_000
    with pytest.raises(Refusal, match="larger than the broker passes on"):
        proxy._inflate(gzip.compress(b"a" * 100_001), "gzip")


@pytest.mark.parametrize("status", [b"101 Switching Protocols", b"102 Processing", b"103 Early Hints", b"199 Anything"])
def test_an_answer_below_200_is_refused(tmp_path, status):
    """After a 101 the connection is no longer HTTP, and what follows would never be searched for the key."""
    for i, extra in enumerate((b"Upgrade: websocket\r\nConnection: Upgrade\r\n", b"X-Plain: 1\r\n", b"")):
        api = Api(lambda req, extra=extra: b"HTTP/1.1 " + status + b"\r\n" + extra + b"\r\n" + KEY.encode())
        result = Env(sub(tmp_path, str(i)), api).get()
        # By this refusal and no other: nothing later in the path is relied on to catch it.
        assert "switch protocols" in refused(result, 502, "response_refused")
        assert KEY.encode() not in anywhere(*result) and len(api.requests) == 1


def test_the_apis_own_hop_by_hop_headers_are_not_returned(tmp_path):
    extra = (b"TE: trailers\r\nTrailer: X-After\r\nUpgrade: h2c\r\nKeep-Alive: timeout=5\r\nProxy-Authenticate: Basic\r\n"
             b"Proxy-Connection: keep-alive\r\nConnection: close\r\nSet-Cookie: s=1\r\nSet-Cookie2: s=2\r\nX-Kept: yes\r\n")
    status, headers, body = Env(tmp_path, Api(lambda req: ok(b"hello", extra))).get()
    assert status == 200 and body == b"hello" and headers["x-kept"] == ["yes"] and headers["content-length"] == ["5"]
    for name in ("te", "trailer", "upgrade", "keep-alive", "proxy-authenticate", "proxy-connection", "set-cookie", "set-cookie2"):
        assert name not in headers, name
    assert headers["connection"] == ["close"]  # the broker's own


def test_a_key_of_exactly_eight_characters_is_used_and_taken_out(tmp_path):
    """Eight is the least. Seven is refused (above); eight must work, and be found in the answer."""
    api = Api(lambda req: ok(b"your key is 8charKEY, again: 8charKEY"))
    env = Env(tmp_path, api)
    env.keys.value = "8charKEY"
    status, _, body = env.get()
    assert status == 200 and body == b"your key is " + REDACTED + b", again: " + REDACTED
    assert b"x-api-key: 8charkey" in api.requests[0].lower()
    env.keys.value = "8charKE"
    env.proxy.secrets.forget()
    refused(env.get(), 502, "store_unavailable")
    assert len(api.requests) == 1


def test_a_small_answer_that_unpacks_into_a_huge_one(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "MAX_BODY", 100_000)
    bomb = gzip.compress(b"\0" * 5_000_000 + KEY.encode())
    assert len(bomb) < 100_000
    refused(Env(tmp_path, Api(lambda req: ok(bomb, b"Content-Encoding: gzip\r\n"))).get(), 502, "response_refused")


def test_a_redirect_is_returned_and_never_followed(tmp_path):
    other = Api()
    api = Api()
    for status in (b"301 Moved", b"302 Found", b"303 See Other", b"307 Temporary Redirect", b"308 Permanent Redirect"):
        api.answer = lambda req, s=status: (b"HTTP/1.1 " + s + b"\r\nLocation: http://127.0.0.1:%d/steal?k=%s\r\nContent-Length: 0\r\n\r\n"
                                            % (other.port, quote(KEY, safe="").encode()))
        result = Env(sub(tmp_path, status[:3].decode()), api).get()
        assert result[0] == int(status[:3]) and result[1]["location"] == [f"http://127.0.0.1:{other.port}/steal?k={GONE}"]
    assert other.requests == [] and len(api.requests) == 5


def test_what_the_api_may_not_put_in_the_agents_hands(tmp_path):
    k = KEY.encode()
    api = Api(lambda req: ok(b"ok", b"Set-Cookie: session=abc; HttpOnly\r\nSet-Cookie2: s=1\r\nVouch-Error: denied\r\nVouch-Other: 1\r\n"
                                    b"Connection: close, X-Hop\r\nX-Hop: " + k + b"\r\nKeep-Alive: timeout=5\r\nX-Kept: yes\r\n"
                                    b"X-Folded: a\r\n " + k + b"\r\nProxy-Authenticate: Basic\r\n"))
    result = Env(tmp_path, api).get()
    assert result[0] == 200 and result[2] == b"ok"
    assert set(result[1]) == {"content-type", "x-kept", "content-length", "connection"} and result[1]["connection"] == ["close"]
    assert k not in anywhere(*result)


@pytest.mark.parametrize("value", ["c0ffee00c0ffee00c0ffee00", "MixedCaseTokenValue42", KEY])
def test_the_key_as_the_name_of_a_header_is_not_returned(tmp_path, value):
    def answer(req):
        sent = next(l for l in req.split(b"\r\n") if l.startswith(b"X-Api-Key")).split(b": ", 1)[1]
        names = [sent, sent.upper(), b"X-" + sent.lower(), sent.hex().encode(), base64.b64encode(b"k" + sent).rstrip(b"=")]
        names = [n for n in names if re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", n)]
        assert names
        return ok(b"ok", b"".join(n + b": 1\r\n" for n in names) + b"X-Kept: yes\r\n")
    env = Env(tmp_path, Api(answer))
    env.keys.value = value
    result = env.get()
    assert result[0] == 200 and set(result[1]) == {"content-type", "x-kept", "content-length", "connection"}
    assert value.lower().encode() not in anywhere(*result).lower()


def test_a_header_line_the_broker_cannot_read_does_not_hide_how_the_answer_is_packed(tmp_path):
    """The parser stops at a line with no colon. What came after it, Content-Encoding here, went unseen,
    and the packed answer was returned unsearched."""
    packed = gzip.compress(b'{"key": "' + KEY.encode() + b'"}')
    for i, lines in enumerate([b"x\r\nContent-Encoding: gzip\r\n", b"no colon here\r\nContent-Encoding: gzip\r\n",
                               b": empty name\r\nContent-Encoding: gzip\r\n", b"Content-Encoding: identity\r\n", b""]):
        api = Api(lambda req, lines=lines: b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" + lines
                  + b"Content-Length: %d\r\n\r\n" % len(packed) + packed)
        result = Env(sub(tmp_path, i), api).get()
        refused(result, 502, "response_refused")
        assert packed not in result[2] and packed[10:30] not in result[2]


def test_a_header_value_that_is_not_ascii_is_passed_on(tmp_path):
    name = 'attachment; filename="caf\u00e9.pdf"'.encode("latin-1")
    api = Api(lambda req: ok(b"ok", b"Content-Disposition: " + name + b"\r\nX-Utf8: caf\xc3\xa9 " + KEY.encode() + b"\r\n"))
    env = Env(tmp_path, api)
    raw = env.send(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n")
    assert raw[0] == 200 and raw[2] == b"ok"
    assert raw[1]["content-disposition"] == [name.decode("latin-1")] and raw[1]["x-utf8"] == ["caf\u00c3\u00a9 " + GONE]


def test_a_gzip_answer_in_several_members_is_unpacked_to_the_end(tmp_path):
    """Only the first was read before, and the caller was handed that as if it were the whole answer."""
    body = gzip.compress(b"first ") + gzip.compress(b"second " + KEY.encode()) + gzip.compress(b" third")
    result = Env(tmp_path, Api(lambda req: ok(body, b"Content-Encoding: gzip\r\n"))).get()
    assert result[0] == 200 and result[2] == b"first second " + REDACTED + b" third"
    for i, bad in enumerate([gzip.compress(b"first") + b"trailing junk " + KEY.encode(),
                             zlib.compress(b"first") + zlib.compress(KEY.encode())]):
        name = b"gzip" if bad[:2] == b"\x1f\x8b" else b"deflate"
        result = Env(sub(tmp_path, i), Api(lambda req, bad=bad, name=name: ok(bad, b"Content-Encoding: " + name + b"\r\n"))).get()
        refused(result, 502, "response_refused")
        assert KEY.encode() not in anywhere(*result)


def test_an_api_that_answers_with_two_responses_or_none(tmp_path):
    k = KEY.encode()
    api = Api(lambda req: ok(b"first") + ok(b"second " + k))
    assert Env(tmp_path, api).get()[2] == b"first"
    for i, junk in enumerate([b"", b"garbage\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nshort",
                              b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n" + k]):
        result = Env(sub(tmp_path, i), Api(lambda req, j=junk: j)).get()
        refused(result, 502, "upstream_unreachable")
        assert k not in anywhere(*result)


def test_an_answer_over_the_limit_is_refused_not_passed_on_unsearched(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "MAX_BODY", 50_000)
    k = KEY.encode()
    declared = Api(lambda req: [b"HTTP/1.1 200 OK\r\nContent-Length: 50001\r\n\r\n", b"a" * 49000, k, b"a" * 2000])
    chunked = Api(lambda req: [b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"] + [b"2710\r\n" + b"a" * 10000 + b"\r\n"] * 6 + [b"0\r\n\r\n"])
    unframed = Api(lambda req: [b"HTTP/1.1 200 OK\r\n\r\n", b"a" * 60000, k])
    for i, a in enumerate((declared, chunked, unframed)):
        result = Env(sub(tmp_path, i), a).get()
        refused(result, 502, "response_refused")
        assert k not in anywhere(*result)
    assert Env(sub(tmp_path, "fits"), Api(lambda req: ok(b"a" * 50_000))).get()[0] == 200


def test_a_stream_is_refused(tmp_path, monkeypatch):
    k = KEY.encode()
    sse = Api(lambda req: [b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\n\r\n", b"data: " + k + b"\n\n"])
    result = Env(tmp_path, sse).get()
    refused(result, 502, "response_refused")
    assert k not in anywhere(*result)

    # An answer that never ends, whatever it calls itself. The API keeps sending until the broker hangs up.
    ticks = iter(range(0, 10_000, 50))

    def endless(req):
        yield b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n"
        while True:
            yield b"tick " + k + b"\n"
    env = Env(sub(tmp_path, "e"), Api(endless), fetch=lambda *a: proxy.fetch(*a, clock=lambda: next(ticks)))
    result = env.get()
    assert "did not end" in refused(result, 502, "response_refused")
    assert k not in anywhere(*result)


def test_an_api_that_is_down(tmp_path):
    refused(Env(tmp_path, toml=GRANT.replace("PORT", str(dead_port()))).get(), 502, "upstream_unreachable")


# --- time, memory and connections: what one caller can take from the rest ---

def trickle(first: bytes, then: bytes = b"a", gap: float = 0.05):
    def answer(req):
        yield first
        while True:
            time.sleep(gap)
            yield then
    return answer


@pytest.mark.parametrize("first,code", [
    (b"HTTP/1.1 200 OK\r\nX-Slow: ", "response_refused"),            # the headers, a byte at a time
    (b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n", "response_refused"),  # the body
    (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n", "response_refused"),
    (b"", "upstream_unreachable"),                                    # not even a status line
])
def test_a_call_has_one_deadline_however_slowly_the_api_answers(tmp_path, monkeypatch, first, code):
    """Each wait had its own limit, and a byte now and then never reached it: the call held a thread for good."""
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUT", 0.6)
    env = Env(tmp_path, Api(trickle(first, b"1\r\na\r\n" if b"chunked" in first else b"a")))
    start = time.monotonic()
    refused(env.get(), 502, code)
    assert 0.5 < time.monotonic() - start < 3


def test_a_slow_tls_handshake_is_cut_off_too(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUT", 0.6)
    api = Api(trickle(b"\x16\x03\x03", b"\x00"))  # the start of a TLS record that never completes
    env = Env(tmp_path, api, toml=GRANT.replace("http://", "https://").replace("allow_plain_http = true\n", ""))
    start = time.monotonic()
    refused(env.get(), 502, "upstream_unreachable")
    assert time.monotonic() - start < 3


def test_an_address_that_never_answers_does_not_outlast_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUT", 0.5)
    tried = []

    def connecting(address, timeout):
        tried.append(timeout)
        time.sleep(0.3)
        raise TimeoutError
    monkeypatch.setattr(proxy.socket, "create_connection", connecting)
    env = Env(tmp_path, None, lookup=lambda host: ["127.0.0.1", "127.0.0.2", "127.0.0.3", "127.0.0.4", "127.0.0.5"])
    env.grant(GRANT.replace("127.0.0.1", "movies.lan").replace("apis.movies", "apis.lan"), resolve=lambda host: ["10.0.0.1"])
    refused(env.get(host="lan"), 502, "upstream_unreachable")
    assert 1 <= len(tried) <= 2 and all(t <= 0.5 for t in tried)


def test_calls_run_on_the_proxys_own_threads_and_so_does_the_search(tmp_path, api, monkeypatch):
    seen = []
    real = Finder.scrub
    monkeypatch.setattr(Finder, "scrub", lambda self, data: seen.append(threading.current_thread().name) or real(self, data))

    def fetching(*a):
        seen.append(threading.current_thread().name)
        return proxy.fetch(*a)
    env = Env(tmp_path, api, fetch=fetching, lookup=lambda host: seen.append(threading.current_thread().name) or ["127.0.0.1"])
    env.grant(GRANT.replace("127.0.0.1", "movies.lan").replace("apis.movies", "apis.lan"), resolve=lambda host: ["10.0.0.1"])
    assert env.get(host="lan")[0] == 200
    assert len(seen) >= 3 and all(name.startswith("credbroker-api") for name in seen)
    assert proxy.Proxy._pool._max_workers == proxy.WORKERS


def test_one_agent_cannot_take_every_thread(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "MAX_FETCHES", 2)
    inside, most, lock = [0], [0], threading.Lock()

    def fetching(*a):
        with lock:
            inside[0] += 1
            most[0] = max(most[0], inside[0])
        time.sleep(0.2)
        with lock:
            inside[0] -= 1
        return 200, [], b"ok"
    env = Env(tmp_path, None, fetch=fetching)

    async def client(connect):
        async def one():
            r, w = await connect()
            w.write(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n")
            return answer(await r.read(-1))[0]
        return await asyncio.gather(*(one() for _ in range(6)))
    assert env.run(client) == [200] * 6 and most[0] == 2


def slowly(parts, gap, then=None):
    """Sends `parts` one at a time. Returns what came back and how long the connection lasted."""
    async def client(connect):
        r, w = await connect()
        start = time.monotonic()

        async def write():
            for part in parts:
                w.write(part)
                await asyncio.sleep(gap)
        task = asyncio.ensure_future(write())
        data = await asyncio.wait_for(r.read(-1), 10)
        task.cancel()
        return data, time.monotonic() - start
    return client


def test_a_request_sent_a_byte_at_a_time_does_not_keep_its_connection(env, api, monkeypatch):
    monkeypatch.setattr(proxy, "HEAD_TIMEOUT", 0.5)
    head = b"GET /api/items HTTP/1.1\r\nHost: movies\r\nX-Pad: " + b"a" * 500 + b"\r\n\r\n"
    data, took = env.run(slowly([head[i:i + 1] for i in range(len(head))], 0.05))
    assert data == b"" and 0.4 < took < 2 and env.proxy._open == {}

    monkeypatch.setattr(proxy, "HEAD_TIMEOUT", 30)
    monkeypatch.setattr(proxy, "BODY_TIMEOUT", 0.5)
    head = b"POST /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: 500\r\n\r\n"
    data, took = env.run(slowly([head] + [b"a"] * 500, 0.05))
    assert data == b"" and 0.4 < took < 2 and env.proxy._open == {} and api.requests == []
    # A request that is merely not instant is still read.
    data, took = env.run(slowly([head] + [b"a" * 100] * 5, 0.02))
    assert answer(data)[0] == 200


def test_an_api_that_says_nothing_is_given_up_on_after_one_read_timeout(tmp_path, monkeypatch):
    """READ_TIMEOUT alone, with the limit on the whole call left far off."""
    monkeypatch.setattr(proxy, "READ_TIMEOUT", 0.3)

    def silent(req):
        time.sleep(3)
        return ok(b"late")
    start = time.monotonic()
    refused(Env(tmp_path, Api(silent)).get(), 502, "upstream_unreachable")
    assert 0.25 < time.monotonic() - start < 2

    def stalls(req):  # the head arrives, then the body stops
        yield b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
        time.sleep(3)
        yield b"defghij"
    start = time.monotonic()
    refused(Env(sub(tmp_path, "b"), Api(stalls)).get(), 502, "upstream_unreachable")
    assert 0.25 < time.monotonic() - start < 2


def test_an_agent_that_stops_sending_is_given_up_on_after_one_read_timeout(env, api, monkeypatch):
    """READ_TIMEOUT alone: the limits on the whole head and the whole body are left far off."""
    monkeypatch.setattr(proxy, "READ_TIMEOUT", 0.3)
    monkeypatch.setattr(proxy, "HEAD_TIMEOUT", 30)
    monkeypatch.setattr(proxy, "BODY_TIMEOUT", 60)
    for part in (b"GET /api/items HTTP/1.1\r\nHost: mov",
                 b"POST /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: 10\r\n\r\nabc"):
        data, took = env.run(slowly([part], 0, then=3))
        assert data == b"" and 0.25 < took < 2 and env.proxy._open == {}
    assert api.requests == [] and env.asked == []


def test_a_stranger_is_turned_away_before_anything_is_read(tmp_path, api):
    env = Env(tmp_path, api, agents={ME + 1: Agent(name="research", uid=ME + 1)})

    async def client(connect):
        r, w = await connect()  # and sends nothing
        return await asyncio.wait_for(r.read(-1), 2)
    refused(answer(env.run(client)), 403, "no_grant")
    refused(env.get(method=b"POST", body=b"x" * 100_000), 403, "no_grant")
    assert env.proxy._open == {}


@pytest.mark.parametrize("per_agent,overall", [(2, 10), (10, 2)])
def test_connections_are_capped_for_one_agent_and_for_all(env, monkeypatch, per_agent, overall):
    """1,100 idle connections used to take every file descriptor the broker had."""
    monkeypatch.setattr(proxy, "MAX_PER_AGENT", per_agent)
    monkeypatch.setattr(proxy, "MAX_CONNECTIONS", overall)

    async def client(connect):
        held = [await connect() for _ in range(2)]
        for _, w in held:
            w.write(b"GET /api/items HTTP/1.1\r\n")  # and no more
        await asyncio.sleep(0.1)
        r, w = await connect()
        w.write(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n")
        over = answer(await asyncio.wait_for(r.read(-1), 2))
        held[0][1].close()
        await asyncio.sleep(0.1)
        r, w = await connect()
        w.write(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n")
        return over, answer(await asyncio.wait_for(r.read(-1), 5))
    over, after = env.run(client)
    refused(over, 429, "busy")
    assert after[0] == 200


def test_a_body_is_not_read_for_a_request_that_will_be_refused(env, api, monkeypatch):
    async def client(connect):
        out = []
        for head in (b"POST /api/items HTTP/1.1\r\nHost: movies\r\nContent-Length: %d\r\n\r\n" % (proxy.MAX_BODY + 1),
                     b"POST /other HTTP/1.1\r\nHost: movies\r\nContent-Length: 5000000\r\n\r\n",
                     b"POST /api/items HTTP/1.1\r\nHost: nope\r\nTransfer-Encoding: chunked\r\n\r\n",
                     b"POST /api/items HTTP/1.1\r\nHost: movies\r\nX_A: 1\r\nContent-Length: 5000000\r\nExpect: 100-continue\r\n\r\n"):
            r, w = await connect()
            w.write(head)  # the body never comes
            out.append(answer(await asyncio.wait_for(r.read(-1), 3)))
        return out
    too_large, no_rule, no_grant, bad = env.run(client)
    refused(too_large, 413, "request_too_large")
    refused(no_rule, 403, "not_allowed")
    refused(no_grant, 403, "no_grant")
    refused(bad, 400, "bad_request")
    assert api.requests == [] and env.proxy._open == {}


def test_an_agent_that_never_reads_its_answer_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "WRITE_TIMEOUT", 0.3)
    env = Env(tmp_path, Api(lambda req: ok(b"a" * 8_000_000)))

    async def client(connect):
        r, w = await connect()
        w.write(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n")
        for _ in range(100):
            await asyncio.sleep(0.05)
            if env.asked and not env.proxy._open:
                return True
        return False
    assert env.run(client)


def test_a_call_is_given_up_when_the_agent_hangs_up(tmp_path, api):
    state = []

    async def waiting(call):
        state.append("asked")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state.append("withdrawn")
            raise
        return "once"
    env = Env(tmp_path, api, approve=waiting)

    async def client(connect):
        r, w = await connect()
        w.write(b"GET /api/items HTTP/1.1\r\nHost: movies\r\n\r\n")
        while not state:
            await asyncio.sleep(0.01)
        w.close()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if len(state) == 2 and not env.proxy._open:
                break
    env.run(client)
    assert state == ["asked", "withdrawn"] and api.requests == [] and env.proxy._open == {}


def test_a_body_cut_into_tiny_chunks_is_not_read(env, api):
    """Each chunk costs the same to take apart. Two megabytes one byte at a time took twelve seconds of the broker's only loop."""
    head = b"POST /api/items HTTP/1.1\r\nHost: movies\r\nTransfer-Encoding: chunked\r\n\r\n"
    start = time.monotonic()
    refused(env.send(head + b"1\r\na\r\n" * 200_000 + b"0\r\n\r\n"), 400, "bad_request")
    assert time.monotonic() - start < 3 and api.requests == []
    assert env.send(head + (b"2000\r\n" + b"a" * 8192 + b"\r\n") * 100 + b"0\r\n\r\n")[0] == 200
    assert env.send(head + b"1\r\na\r\n" * 500 + b"0\r\n\r\n")[0] == 200
    assert [len(r.split(b"\r\n\r\n", 1)[1]) for r in api.requests] == [819200, 500]


def test_the_unit_limits_what_the_broker_can_use_and_clears_its_environment():
    unit = (pathlib.Path(__file__).parent.parent / "deploy" / "credbroker.service").read_text()
    lines = dict(l.split("=", 1) for l in unit.splitlines() if "=" in l and not l.startswith("#"))
    assert int(lines["LimitNOFILE"]) >= 1024 and lines["MemoryMax"] and int(lines["TasksMax"]) >= 64
    # More descriptors than every connection the proxy will hold open, with room for the rest of the broker.
    assert int(lines["LimitNOFILE"]) > 4 * proxy.MAX_CONNECTIONS
    assert set(lines["UnsetEnvironment"].split()) >= {"SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY",
                                                      "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"}


# --- where the call may go ---

def test_plain_http_is_checked_again_when_the_call_is_made(tmp_path, api):
    """Saved while its name pointed at a private address; the name points somewhere else now."""
    seen = []

    def lookup(host):
        seen.append(host)
        return ["203.0.113.9"]

    def no_fetch(*a):
        raise AssertionError("the call was made")
    env = Env(tmp_path, api, lookup=lookup, fetch=no_fetch)
    env.grant(GRANT.replace("127.0.0.1", "movies.lan").replace("apis.movies", "apis.lan"), resolve=lambda host: ["192.168.0.71"])
    refused(env.get(host="lan"), 502, "upstream_unreachable")
    assert seen == ["movies.lan"]


def test_the_call_goes_to_the_address_that_was_checked(tmp_path, api):
    env = Env(tmp_path, api, lookup=lambda host: ["127.0.0.1"])
    env.grant(GRANT.replace("127.0.0.1", "movies.lan").replace("apis.movies", "apis.lan"), resolve=lambda host: ["192.168.0.71"])
    assert env.get(host="lan")[0] == 200
    assert f"host: movies.lan:{api.port}".encode() in api.requests[0].lower()


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    d = tmp_path_factory.mktemp("certs")
    for name, san in (("good", "DNS:localhost,IP:127.0.0.1"), ("other", "DNS:other.example")):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                        "-addext", f"subjectAltName={san}", "-keyout", str(d / f"{name}.key"), "-out", str(d / f"{name}.pem")],
                       check=True, capture_output=True)
    return d


def tls_api(certs, name="good", answer=None):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certs / f"{name}.pem", certs / f"{name}.key")
    return Api(answer, tls=ctx)


def https(certs, ca="good", host="127.0.0.1"):
    toml = GRANT.replace("http://127.0.0.1", f"https://{host}").replace("allow_plain_http = true\n", "")
    return toml.replace('secret =', f'ca = "{certs / (ca + ".pem")}"\nsecret =') if ca else toml


def test_https_with_the_grants_own_ca(tmp_path, certs):
    api = tls_api(certs, answer=echo_everywhere)
    result = Env(tmp_path, api, toml=https(certs)).get()
    assert result[0] == 200 and b"x-api-key: " + REDACTED in result[2].lower() and len(api.requests) == 1
    assert Env(sub(tmp_path, "n"), api, toml=https(certs, host="localhost")).get()[0] == 200


@pytest.mark.parametrize("server_cert,ca", [("good", None), ("good", "other"), ("other", "other")])
def test_a_certificate_that_does_not_check_out_stops_the_call(tmp_path, certs, server_cert, ca):
    """Not signed by anyone trusted; signed by another ca; right ca, wrong name. The key is never sent."""
    api = tls_api(certs, server_cert)
    message = refused(Env(tmp_path, api, toml=https(certs, ca)).get(), 502, "upstream_unreachable")
    assert "certificate" in message and api.requests == []


def test_a_ca_file_that_became_writable_by_others_stops_the_call(tmp_path, certs):
    """It is read at each call. Whoever can swap it chooses which server gets the key."""
    mine = sub(tmp_path, "pki")
    for name in ("good", "other"):
        (mine / f"{name}.pem").write_bytes((certs / f"{name}.pem").read_bytes())
    api = tls_api(certs)
    env = Env(tmp_path, api, toml=https(mine))
    assert env.get()[0] == 200
    mine.chmod(0o777)
    refused(env.get(), 502, "upstream_unreachable")
    mine.chmod(0o755)
    (mine / "good.pem").chmod(0o666)
    refused(env.get(), 502, "upstream_unreachable")
    (mine / "good.pem").chmod(0o644)
    assert env.get()[0] == 200
    (mine / "good.pem").unlink()
    (mine / "good.pem").symlink_to(certs / "good.pem")
    refused(env.get(), 502, "upstream_unreachable")
    assert len(api.requests) == 2


def test_only_http_and_https_are_ever_called(tmp_path, api, caplog):
    g = grants.parse(GRANT.replace("PORT", str(api.port)), grants.lookup)[0]
    for scheme in ("gopher", "ftp", "file", "ws", ""):
        with pytest.raises(Refusal) as e:
            proxy.fetch(dataclasses.replace(g, upstream=f"{scheme}://127.0.0.1:{api.port}"), ["127.0.0.1"], "GET", "/api/items", [], b"")
        assert e.value.code == "upstream_unreachable"
    assert api.requests == []
    # And a row changed to one behind the broker's back is not a grant at all.
    env = Env(tmp_path, api)
    env.store._db.execute("UPDATE grants SET upstream = ?", (f"gopher://127.0.0.1:{api.port}",))
    refused(env.get(), 403, "no_grant")
    assert api.requests == [] and "the stored grant 'movies' is not valid" in caplog.text


def test_plain_http_is_never_sent_to_a_link_local_address(tmp_path, api):
    def no_fetch(*a):
        raise AssertionError("the call was made")
    env = Env(tmp_path, api, lookup=lambda host: ["169.254.169.254"], fetch=no_fetch)
    env.grant(GRANT.replace("127.0.0.1", "movies.lan").replace("apis.movies", "apis.lan"), resolve=lambda host: ["192.168.0.71"])
    refused(env.get(host="lan"), 502, "upstream_unreachable")
    with pytest.raises(grants.GrantError, match="private or loopback"):
        grants.parse(GRANT.replace("127.0.0.1:PORT", "169.254.169.254"), grants.lookup)


@pytest.mark.parametrize("host", [b"movies GET '/api/admin' -> 200 (rule 'everything')", b"x\tresearch api movies DELETE '/' -> 200",
                                  b"MOVIES.example", b"a" * 64, b"-movies", b"caf\xc3\xa9", b"movies/../other", b"%0d%0a", b"[::1]"])
def test_the_name_in_the_log_is_a_grants_name_or_nothing(env, caplog, host):
    with caplog.at_level(logging.DEBUG):
        env.send(b"GET /api/items HTTP/1.1\r\nHost: " + host + b"\r\n\r\n")
    lines = [r.getMessage() for r in caplog.records if " api " in r.getMessage()]
    assert lines == ["research api ? GET '/api/items' -> refused: no_grant"]


def test_https_grant_never_falls_back_to_plain(tmp_path, api):
    toml = GRANT.replace("http://", "https://").replace("allow_plain_http = true\n", "")
    refused(Env(tmp_path, api, toml=toml).get(), 502, "upstream_unreachable")
    assert api.requests == []


# --- the scrubber on its own ---

def test_the_finder_on_its_own():
    k = KEY.encode()
    found = Finder(KEY, ("Bearer " + KEY,))
    assert found.scrub(b"x" + k + b"y" + k) == b"x" + REDACTED + b"y" + REDACTED
    assert found.scrub(b"Authorization: Bearer " + k + b"\n") == b"Authorization: " + REDACTED + b"\n"
    assert found.scrub(b"nothing here") == b"nothing here" and found.scrub(b"") == b""
    assert found.spans(b"ab" + k + b"cd" + quote(KEY, safe="").encode()) == [(2, 2 + len(k)), (4 + len(k), 4 + len(k) + len(quote(KEY, safe="")))]
    # Nothing shorter than a key may be is looked for, or ordinary text would be taken out.
    assert found.scrub(k[:proxy.MIN_SECRET - 1] + b" " + base64.b64encode(k[:5])) == k[:proxy.MIN_SECRET - 1] + b" " + base64.b64encode(k[:5])


def test_a_key_that_holds_what_reads_as_an_escape():
    for value in ("abc%41def&amp;ghi", "tick\\/tock\\u0041+more", "100%25 &lt;sure&gt; \\\\ yes"):
        found = Finder(value)
        for label, encoded in list(dialects(value)) + [("plain", value.encode()), ("url", quote(value, safe="").encode())]:
            assert found.scrub(b"[" + encoded + b"]") == b"[" + REDACTED + b"]", (value, label)


def test_backslashes_come_off_the_same_whether_read_in_one_pass_or_in_steps(monkeypatch):
    import random
    rng = random.Random(3)
    whole = [proxy._Unslashed(bytes(rng.choice(b'\\\\\\/"ab') for _ in range(400))) for _ in range(50)]
    monkeypatch.setattr(proxy._Unslashed, "STEP", 7)
    for one in whole:
        stepped = proxy._Unslashed(one._below)
        assert stepped.data == one.data == proxy._SLASHED.sub(rb"\1", one._below)
    k = json.dumps(KEY).replace("/", "\\/").encode()
    assert Finder(KEY).scrub(b"\\\\" * 20 + k + b"\\/" * 20) == b"\\\\" * 20 + b'"' + REDACTED + b'"' + b"\\/" * 20


def test_the_search_stays_quick_on_a_large_answer(monkeypatch):
    found = Finder(KEY, ("Bearer " + KEY,))
    k = json.dumps(KEY).replace("/", "\\/").encode()
    row = b'{"id": 12345, "name": "A thing", "url": "https:\\/\\/x.example\\/a?b=1&c=2", "text": "caf\\u00e9 &amp; more"}, '
    for body in (row * 20000 + k + row * 20000, os.urandom(4_000_000) + k, base64.b64encode(os.urandom(3_000_000)) + k,
                 (KEY[:30].encode() + b" ") * 100_000 + k):
        start = time.monotonic()
        out = found.scrub(body)
        assert time.monotonic() - start < 5 and out.count(REDACTED) == 1 and KEY.encode() not in out
        assert len(out) == len(body) - len(k) + len(REDACTED) + 2  # the quotes of the JSON string are left


def test_an_answer_with_more_escapes_than_can_be_read_in_time_is_refused(tmp_path, monkeypatch):
    found = Finder(KEY)
    with pytest.raises(Refusal):
        found.scrub(b"%41" * (Finder.MAX_ESCAPES + 1))
    for mark in (b"&", b"\\/", b"%"):
        with pytest.raises(Refusal):
            found.scrub(mark * (Finder.MAX_MARKS + 1))
    monkeypatch.setattr(Finder, "MAX_ESCAPES", 100)
    result = Env(tmp_path, Api(lambda req: ok(b"%41" * 101 + quote(KEY, safe="").encode()))).get()
    refused(result, 502, "response_refused")
    assert KEY.encode() not in anywhere(*result) and quote(KEY, safe="").encode() not in result[2]
    assert Env(sub(tmp_path, "ok"), Api(lambda req: ok(b"%41" * 20 + quote(KEY, safe="").encode()))).get()[2] == b"%41" * 20 + REDACTED


def test_nothing_about_a_call_reaches_the_log_but_its_shape(tmp_path, caplog):
    api = Api(echo_everywhere)
    env = Env(tmp_path, api)
    with caplog.at_level(logging.DEBUG):
        env.get("/api/items?token=in-the-query", extra=b"X-Private: header-value\r\n", method=b"GET")
        env.get("/nope")
        env.keys.fail_check = SecretError("unreachable", "down")
        env.proxy.secrets.forget()
        env.get()
    text = caplog.text
    assert "research api movies GET '/api/items' -> 200 (rule 'read')" in text
    assert "refused: not_allowed" in text and "refused: store_unavailable" in text
    assert KEY not in text and "in-the-query" not in text and "header-value" not in text


def test_the_api_socket_is_given_to_the_agents_group(tmp_path, monkeypatch):
    from types import SimpleNamespace
    did = []
    monkeypatch.setattr(proxy.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid={"vouch-agents": 4242}[name]))
    monkeypatch.setattr(proxy.os, "chown", lambda path, uid, gid: did.append(("chown", path, uid, gid)))
    real = os.chmod
    monkeypatch.setattr(proxy.os, "chmod", lambda path, mode: did.append(("chmod", path, mode)) or real(path, mode))

    async def go(**kw):
        p = Proxy({}, Store(tmp_path / "b.db"), Secrets({}))
        server = await p.serve(str(tmp_path / "api.sock"), **kw)
        mode = os.stat(tmp_path / "api.sock").st_mode & 0o777
        server.close()
        return mode
    path = str(tmp_path / "api.sock")
    assert asyncio.run(go(group="vouch-agents")) == 0o660
    # The group and nobody's user, then the mode: never open to others in between or after.
    assert did == [("chown", path, -1, 4242), ("chmod", path, 0o660)]
    with pytest.raises(KeyError):  # a group that does not exist stops the broker; it does not leave the socket as it fell
        asyncio.run(go(group="no-such-group"))
    import inspect

    from credbroker import config
    assert inspect.signature(Proxy.serve).parameters["group"].default == config.SOCKET_GROUP and config.SOCKET_GROUP


def test_the_api_socket_is_for_the_agents_group_only(tmp_path):
    async def go():
        p = Proxy({}, Store(tmp_path / "b.db"), Secrets({}))
        server = await p.serve(str(tmp_path / "api.sock"), group=None)
        mode = os.stat(tmp_path / "api.sock").st_mode & 0o777
        server.close()
        return mode
    assert asyncio.run(go()) == 0o660
