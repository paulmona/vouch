"""The API proxy, against an API that tries to get the key back to the caller."""
import asyncio
import base64
import gzip
import html
import json
import logging
import os
import socket
import ssl
import subprocess
import threading
import zlib
from urllib.parse import quote

import pytest

from credbroker import grants, proxy
from credbroker.config import Agent
from credbroker.proxy import REDACTED, Proxy, forms, scrub
from credbroker.store import Store
from credbroker.stores import SecretError, Secrets

ME = os.getuid()
# Has the characters that change under URL, JSON and base64 encoding.
KEY = 'the value "no answer" may hold/+&= 42'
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
            for part in (out if isinstance(out, list) else [out]):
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

    def send(self, raw: bytes) -> tuple[int, dict, bytes]:
        async def go():
            server = await self.proxy.serve(str(self.tmp / "api.sock"), group=None)
            try:
                r, w = await asyncio.open_unix_connection(str(self.tmp / "api.sock"))
                w.write(raw)
                await w.drain()
                data = await asyncio.wait_for(r.read(-1), 20)
                w.close()
            finally:
                server.close()
            return data
        data = asyncio.run(go())
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {}
        for l in lines[1:]:
            k, _, v = l.partition(":")
            headers.setdefault(k.lower(), []).append(v.strip())
        return (int(lines[0].split()[1]) if lines[0] else 0), headers, body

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
    assert got == {"accept": "application/json", "cookie": "a=b", "host": f"127.0.0.1:{api.port}", "x-api-key": KEY,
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
    yield "json in json", json.dumps({"k": value})[1:-1].encode()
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

    # An answer that never ends, whatever it calls itself.
    ticks = iter(range(0, 10_000, 50))
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUT", 120)

    def endless(req):
        return [b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n"] + [b"tick " + k + b"\n"] * 200
    env = Env(sub(tmp_path, "e"), Api(endless), fetch=lambda *a: proxy.fetch(*a, clock=lambda: next(ticks)))
    result = env.get()
    refused(result, 502, "response_refused")
    assert k not in anywhere(*result)


def test_an_api_that_is_down(tmp_path):
    refused(Env(tmp_path, toml=GRANT.replace("PORT", str(dead_port()))).get(), 502, "upstream_unreachable")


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


def test_https_grant_never_falls_back_to_plain(tmp_path, api):
    toml = GRANT.replace("http://", "https://").replace("allow_plain_http = true\n", "")
    refused(Env(tmp_path, api, toml=toml).get(), 502, "upstream_unreachable")
    assert api.requests == []


# --- the scrubber on its own ---

def test_forms_are_longest_first_and_never_shorter_than_a_key_may_be():
    found = forms(KEY, ("Bearer " + KEY,))
    assert found == sorted(found, key=len, reverse=True) and all(len(f) >= proxy.MIN_SECRET for f in found)
    assert KEY.encode() in found and base64.b64encode(KEY.encode()) in found
    assert scrub(b"x" + KEY.encode() + b"y" + KEY.encode(), found) == b"x" + REDACTED + b"y" + REDACTED
    assert scrub(b"nothing here", found) == b"nothing here"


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


def test_the_api_socket_is_for_the_agents_group_only(tmp_path):
    async def go():
        p = Proxy({}, Store(tmp_path / "b.db"), Secrets({}))
        server = await p.serve(str(tmp_path / "api.sock"), group=None)
        mode = os.stat(tmp_path / "api.sock").st_mode & 0o777
        server.close()
        return mode
    assert asyncio.run(go()) == 0o660
