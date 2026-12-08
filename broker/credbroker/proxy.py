"""The API proxy: an agent calls an API through the broker and never holds its key.

A second unix socket speaks HTTP/1.1. The host names a grant; the agent chooses
the method, path, query, headers and body, and never where the call goes. The
broker matches the call to a rule, asks for approval, reads the key, makes the
call itself and takes the key back out of the answer.

One request per connection. Nothing here logs or returns a header value or a body.
"""
from __future__ import annotations

import asyncio
import base64
import grp
import html
import http.client
import json
import logging
import os
import re
import socket
import ssl
import struct
import time
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import quote, quote_plus, urlsplit

import h11

from . import config, grants
from .config import Agent
from .grants import Grant, PathError, Rule
from .store import Store
from .stores import SecretError, Secrets

log = logging.getLogger("credbroker")

REDACTED = b"[vouch:redacted]"
MAX_BODY = 10 * 1024 * 1024  # each way. A longer answer cannot be searched for the key, so it is refused
MAX_HEAD = 64 * 1024
MAX_REASON = 200
MIN_SECRET = 8  # a shorter key cannot be told from ordinary text in an answer
READ_TIMEOUT = 30
CONNECT_TIMEOUT = 10
UPSTREAM_TIMEOUT = 120  # the whole call. An answer that has not ended by then is treated as a stream
_PEERCRED = struct.Struct("3i")  # pid, uid, gid

# Never passed on, either way: they describe one connection, not the message.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
       "transfer-encoding", "upgrade"}
# From the agent, also dropped: the broker sets these itself, or they would say who is really calling.
# Range too: an API that echoes the key could otherwise be asked for it a few bytes at a time,
# each piece too short to recognise.
NOT_SENT = HOP | {"host", "authorization", "content-length", "accept-encoding", "expect", "forwarded", "via", "range", "if-range"}
# From the API, also dropped. A session cookie would be a second credential in the agent's hands.
NOT_RETURNED = HOP | {"set-cookie", "set-cookie2", "content-length"}


class Refusal(Exception):
    """The broker's own answer, as opposed to the API's. `code` goes in the Vouch-Error header."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


@dataclass(frozen=True)
class Call:
    """What approval is asked for."""
    agent: str
    grant: Grant
    rule: Rule
    method: str
    path: str
    query: str | None
    reason: str | None
    content_type: str | None
    body: bytes = field(repr=False)


async def deny(call: Call) -> str:
    """Until the broker can ask the phone about API calls, every one is refused."""
    return "deny"


# --- taking the key out of an answer ---

def forms(secret: str, sent: tuple[str, ...] = ()) -> list[bytes]:
    """Every way the key is looked for in an answer: as it is, URL-encoded (once or twice), JSON- or
    HTML-escaped, in hex, in UTF-16, and base64 at each of the three places it can fall inside a
    longer encoded text. An API that changes the key some other way before returning it is not caught. `sent` is what was put on
    the wire for it (the whole header value), looked for the same ways. Longest first."""
    out: set[bytes] = set()
    for text in (secret, *sent):
        raw = text.encode()
        out.add(raw)
        for q in (quote(raw, safe=""), quote(raw), quote_plus(raw), "".join(f"%{b:02X}" for b in raw)):
            out |= {q.encode(), re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), q).encode()}
            out.add(quote(q, safe="").encode())  # encoded twice
        out |= {json.dumps(text)[1:-1].encode(), json.dumps(text, ensure_ascii=False)[1:-1].encode()}
        out |= {html.escape(text).encode(), html.escape(text, quote=False).encode()}
        out |= {raw.hex().encode(), raw.hex().upper().encode(), text.encode("utf-16-le"), text.encode("utf-16-be")}
        for lead in range(3):
            enc = base64.b64encode(b"\0" * lead + raw)
            # Only the characters this text alone decides: the ones at each end also depend on its neighbours.
            core = enc[(0, 2, 3)[lead]:len(enc) - (0, 3, 2)[(lead + len(raw)) % 3]]
            out |= {core, core.translate(bytes.maketrans(b"+/", b"-_"))}
        whole = base64.b64encode(raw)
        out |= {whole, base64.urlsafe_b64encode(raw), whole.rstrip(b"=")}
    return sorted((f for f in out if len(f) >= MIN_SECRET), key=len, reverse=True)


def scrub(data: bytes, found: list[bytes]) -> bytes:
    for f in found:
        data = data.replace(f, REDACTED)
    return data


# --- the call to the API ---

class _Connection(http.client.HTTPConnection):
    """Connects to the addresses the broker looked up and checked, not to whatever the name says a moment later."""

    def __init__(self, host: str, port: int, addresses: list[str], context: ssl.SSLContext | None):
        super().__init__(host, port, timeout=CONNECT_TIMEOUT)
        self._addresses, self._context = addresses, context

    def connect(self) -> None:
        last: OSError = OSError("no address")
        for ip in self._addresses:
            try:
                sock = socket.create_connection((ip, self.port), self.timeout)
                break
            except OSError as e:
                last = e
        else:
            raise last
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host) if self._context else sock


def _inflate(body: bytes, encoding: str) -> bytes:
    """An answer that came compressed although the broker asked for it plain. Bounded, so a small
    answer cannot unpack into a huge one."""
    names = [e.strip().lower() for e in encoding.split(",") if e.strip() and e.strip().lower() != "identity"]
    if not names or not body:
        return body
    if len(names) > 1 or names[0] not in ("gzip", "x-gzip", "deflate"):
        raise Refusal(502, "response_refused", "the API answered in a compressed form the broker cannot read")
    tries = (zlib.MAX_WBITS | 16,) if "gzip" in names[0] else (zlib.MAX_WBITS, -zlib.MAX_WBITS)
    for wbits in tries:
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(body, MAX_BODY + 1)
        except zlib.error:
            continue
        if len(out) > MAX_BODY or d.unconsumed_tail:
            raise Refusal(502, "response_refused", "the API's answer is larger than the broker passes on")
        if not d.eof:
            break
        return out
    raise Refusal(502, "response_refused", "the API's compressed answer could not be read")


def fetch(grant: Grant, addresses: list[str], method: str, target: str, headers: list[tuple[str, str]], body: bytes,
          clock=time.monotonic) -> tuple[int, list[tuple[str, str]], bytes]:
    """One request to the API, on its own connection. Redirects are returned, never followed."""
    u = urlsplit(grant.upstream)
    end = clock() + UPSTREAM_TIMEOUT
    conn = None
    try:
        # With a ca, only that file is trusted. There is no way to turn the check off.
        context = ssl.create_default_context(cafile=grant.ca) if u.scheme == "https" else None
        conn = _Connection(u.hostname, u.port or (443 if context else 80), addresses, context)
        conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        for name, value in headers:
            conn.putheader(name, value)
        conn.endheaders(body or None)
        conn.sock.settimeout(READ_TIMEOUT)
        resp = conn.getresponse()
        if resp.status < 200:
            raise Refusal(502, "response_refused", "the API tried to switch protocols")
        if (resp.getheader("Content-Type") or "").split(";")[0].strip().lower() == "text/event-stream":
            raise Refusal(502, "response_refused", "the API answered with a stream, which the broker does not pass on")
        if (resp.length or 0) > MAX_BODY:
            raise Refusal(502, "response_refused", "the API's answer is larger than the broker passes on")
        declared = resp.length
        got = bytearray()
        while chunk := resp.read1(65536):
            got += chunk
            if len(got) > MAX_BODY:
                raise Refusal(502, "response_refused", "the API's answer is larger than the broker passes on")
            if clock() > end:
                raise Refusal(502, "response_refused", "the API's answer did not end; streams are not passed on")
        if declared is not None and len(got) != declared:
            raise http.client.IncompleteRead(b"")
        return resp.status, resp.getheaders(), _inflate(bytes(got), resp.getheader("Content-Encoding") or "")
    except ssl.SSLCertVerificationError:
        raise Refusal(502, "upstream_unreachable", "the API's certificate was not accepted") from None
    except ValueError:
        # http.client refuses a header or a path with a line break in it. Its message can quote the value.
        raise Refusal(400, "bad_request", "a header or the path has a character that cannot be sent") from None
    except (OSError, http.client.HTTPException) as e:
        raise Refusal(502, "upstream_unreachable", f"the API did not answer properly ({type(e).__name__})") from None
    finally:
        if conn:
            conn.close()


# --- the proxy ---

class Proxy:
    def __init__(self, agents: dict[int, Agent], store: Store, secrets: Secrets,
                 approve: Callable[[Call], Awaitable[str]] = deny, lookup=grants.lookup, fetch=fetch):
        self.agents = agents
        self.store = store
        self.secrets = secrets
        self.approve = approve
        self._lookup = lookup
        self._fetch = fetch

    async def call(self, agent: Agent, name: str, method: str, target: str, headers: list[tuple[str, str]],
                   body: bytes) -> tuple[int, list[tuple[str, str]], bytes, str]:
        """One call for `agent`. Returns status, headers, body and the rule's name, or raises Refusal."""
        grant = self.store.api_grant(name) if grants.NAME.fullmatch(name) else None
        if grant is None or agent.name not in grant.agents:
            raise Refusal(403, "no_grant", "no such API, or you are not on it")
        if not target.startswith("/"):
            raise Refusal(400, "bad_request", "ask for a path, like /api/items. The address of the API is not yours to choose")
        path, _, query = target.partition("?")
        if not re.fullmatch(r"[\x21-\x22\x24-\x7e]*", query):
            raise Refusal(400, "bad_request", "the query has a character that is not allowed")
        method = method.upper()
        try:
            rule = grants.find_rule(grant, method, path)
        except PathError as e:
            raise Refusal(403, "not_allowed", str(e)) from None
        if rule is None:
            raise Refusal(403, "not_allowed", "no rule on this API allows that method and path")
        given = {k.lower(): v for k, v in headers}
        reason = " ".join(given.get("vouch-reason", "").split())[:MAX_REASON] or None

        # A grant that cannot work must not put a prompt on the owner's phone.
        if not self.secrets.known(agent.name, grant.secret):
            try:
                await self.secrets.check(agent.name, grant.secret)
            except SecretError as e:
                log.error("%s: %s: the key cannot be read: %s", agent.name, grant.name, e)
                raise Refusal(502, "store_unavailable", "the key for this API cannot be read right now") from None
        decision = await self.approve(Call(agent.name, grant, rule, method, path, query or None, reason,
                                           given.get("content-type"), body))
        if decision == "timeout":
            raise Refusal(504, "timeout", "nobody answered in time")
        if decision not in ("once", "timed", "always", "standing"):
            raise Refusal(403, "denied", "your owner did not approve this call")
        try:
            secret = await self.secrets.resolve(agent.name, grant.secret)
        except SecretError as e:
            log.error("%s: %s: the key cannot be read: %s", agent.name, grant.name, e)
            raise Refusal(502, "store_unavailable", "the key for this API cannot be read right now") from None
        if len(secret.encode()) < MIN_SECRET or not secret.isprintable() or not secret.isascii():
            log.error("%s: the key is shorter than %d characters or is not plain text, and cannot be kept out of answers",
                      grant.name, MIN_SECRET)
            raise Refusal(502, "store_unavailable", "the key for this API cannot be used safely")

        if grant.basic:
            auth = ("Authorization", "Basic " + base64.b64encode(f"{grant.username}:{secret}".encode()).decode())
        else:
            head, _, text = grant.header.partition(":")
            auth = (head, text.strip().replace("{secret}", secret))
        u = urlsplit(grant.upstream)
        # Names the agent listed under Connection are its own hop-by-hop headers.
        drop = NOT_SENT | {auth[0].lower()} | {t.strip().lower() for t in given.get("connection", "").split(",")}
        out = [(k, v) for k, v in headers
               if k.lower() not in drop and not k.lower().startswith(("vouch-", "x-forwarded-", "proxy-"))]
        out += [("Host", u.netloc), auth, ("Accept-Encoding", "identity"), ("Connection", "close")]
        if body or method in ("POST", "PUT", "PATCH"):
            out.append(("Content-Length", str(len(body))))

        try:
            addresses = await asyncio.to_thread(self._lookup, u.hostname) if not grants._is_ip(u.hostname) else [u.hostname]
        except OSError:
            raise Refusal(502, "upstream_unreachable", "the API's address could not be found") from None
        # Checked when the grant was saved, and again now: a name can be pointed somewhere else since.
        if u.scheme == "http" and not (grant.allow_plain_http and grants._private(u.hostname, lambda host: addresses)):
            log.error("%s: plain http to an address that is not private: refused", grant.name)
            raise Refusal(502, "upstream_unreachable", "this API is set to plain http, which is only allowed to a private address")
        status, got, data = await asyncio.to_thread(self._fetch, grant, addresses, method,
                                                    u.path.rstrip("/") + target, out, body)

        found = forms(secret, (auth[1],))
        listed = {t.strip().lower() for k, v in got if k.lower() == "connection" for t in v.split(",")}
        back = []
        for k, v in got:
            low = k.lower()
            if low in NOT_RETURNED or low in listed or low.startswith("vouch-") or low == "content-encoding":
                continue
            # A folded header arrives with its line break still in it. It is not passed on.
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", k) or re.search(r"[\x00-\x08\x0a-\x1f\x7f]", v):
                continue
            back.append((k, scrub(v.encode("latin-1", "replace"), found).decode("latin-1")))
        return status, back, scrub(data, found), rule.name

    # --- HTTP on the socket ---

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEAD)
        agent, line, head_only = None, "?", False
        try:
            sock = writer.get_extra_info("socket")
            _, uid, _ = _PEERCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEERCRED.size))
            agent = self.agents.get(uid)
            try:
                request, body = await self._read(conn, reader, writer)
                if agent is None:
                    log.warning("api refused: uid %d is not a broker agent", uid)
                    raise Refusal(403, "no_grant", "you are not one of the broker's agents")
                method, target = request.method.decode("ascii"), request.target.decode("ascii", "replace")
                head_only = method == "HEAD"
                headers = [(k.decode("ascii"), v.decode("latin-1")) for k, v in request.headers]
                name = next((v for k, v in headers if k == "host"), "").rsplit(":", 1)[0].lower()
                line = f"{name[:63]} {method[:10]} {target.partition('?')[0][:200]!r}"
                status, back, data, rule = await self.call(agent, name, method, target, headers, body)
                log.info("%s api %s -> %d (rule %r)", agent.name, line, status, rule)
            except (ConnectionError, TimeoutError):
                raise
            except Refusal as r:
                log.info("%s api %s -> refused: %s", agent.name if agent else "?", line, r.code)
                status, data = r.status, json.dumps({"error": r.code, "message": str(r)}).encode()
                back = [("Content-Type", "application/json"), ("Vouch-Error", r.code)]
            except Exception as e:  # noqa: BLE001 - the caller is always answered, and never with what went wrong inside
                log.error("%s api %s: internal error: %s", agent.name if agent else "?", line, type(e).__name__)
                status, data = 500, b'{"error": "internal", "message": "the broker failed"}'
                back = [("Content-Type", "application/json"), ("Vouch-Error", "internal")]
            out = [*back, ("Content-Length", str(len(data))), ("Connection", "close")]
            try:
                wire = conn.send(h11.Response(status_code=status, headers=out))
            except h11.LocalProtocolError:
                conn = h11.Connection(h11.SERVER)
                conn.receive_data(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                conn.next_event()
                data = b'{"error": "response_refused", "message": "the API sent a header the broker will not pass on"}'
                wire = conn.send(h11.Response(status_code=502, headers=[
                    ("Content-Type", "application/json"), ("Vouch-Error", "response_refused"),
                    ("Content-Length", str(len(data))), ("Connection", "close")]))
            writer.write(wire)
            if not head_only:
                writer.write(conn.send(h11.Data(data=data)))
            writer.write(conn.send(h11.EndOfMessage()))
            await writer.drain()
        except (ConnectionError, TimeoutError, h11.ProtocolError, OSError):
            pass
        finally:
            writer.close()

    async def _read(self, conn: h11.Connection, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        request, body, raw = None, bytearray(), bytearray()
        bad = Refusal(400, "bad_request", "that is not an HTTP request the broker accepts")
        while True:
            try:
                event = conn.next_event()
            except h11.RemoteProtocolError:
                raise bad from None
            if event is h11.NEED_DATA:
                if conn.they_are_waiting_for_100_continue:
                    writer.write(conn.send(h11.InformationalResponse(status_code=100, headers=[])))
                data = await asyncio.wait_for(reader.read(65536), READ_TIMEOUT)
                if request is None:
                    raw += data
                conn.receive_data(data)
            elif isinstance(event, h11.Request):
                request = event
                # Stricter than the parser: nothing that two readers could frame or split differently.
                head = bytes(raw).split(b"\r\n\r\n")[0]
                names = [k for k, _ in request.headers]
                if (len(head) > MAX_HEAD or re.search(rb"\r\n[ \t]", head) or b"\n" in head.replace(b"\r\n", b"")
                        or (b"content-length" in names and b"transfer-encoding" in names)):
                    raise bad
            elif isinstance(event, h11.Data):
                body += event.data
                if len(body) > MAX_BODY:
                    raise Refusal(413, "request_too_large", "the body is larger than the broker passes on")
            elif isinstance(event, h11.EndOfMessage):
                return request, bytes(body)
            else:  # the caller closed before a whole request arrived
                raise ConnectionError

    async def serve(self, path: str, group: str | None = config.SOCKET_GROUP) -> asyncio.AbstractServer:
        if os.path.exists(path):
            os.unlink(path)
        server = await asyncio.start_unix_server(self.handle, path=path)
        if group:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
        os.chmod(path, 0o660)
        return server
