"""The API proxy: an agent calls an API through the broker and never holds its key.

A second unix socket speaks HTTP/1.1. The host names a grant; the agent chooses
the method, path, query, headers and body, and never where the call goes. The
broker matches the call to a rule, asks for approval, reads the key, makes the
call itself and takes the key back out of the answer.

One request per connection. The log has the agent, the API's name, the method, the
path, the rule and the status of each call, and never a query, a header value or a
body. What the API answered goes back to the agent with the key taken out.
"""
from __future__ import annotations

import asyncio
import base64
import bisect
import collections
import grp
import html
import html.entities
import http.client
import json
import logging
import os
import re
import socket
import ssl
import struct
import threading
import time
import unicodedata
import zlib
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import h11

from . import config, grants, net
from .approval import _BLANK, _HIDDEN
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
READ_TIMEOUT = 30  # one wait for the API, or for the agent, to send something
CONNECT_TIMEOUT = 10
# The whole call to the API, from the first connection to the last byte of the answer, however slowly
# it trickles in. An answer that has not ended by then is treated as a stream.
UPSTREAM_TIMEOUT = 120
HEAD_TIMEOUT = 30  # for the agent to send its request line and headers, in all
BODY_TIMEOUT = 60  # and then its body
WRITE_TIMEOUT = 30  # for the agent to take the answer
# How much one agent, and all of them, may have open at once. Each connection can hold a body in
# memory and each call to an API holds a thread, so neither is left to the caller.
MAX_CONNECTIONS = 32
MAX_PER_AGENT = 8
MAX_FETCHES = 4  # calls to an API in flight for one agent
MAX_PER_MINUTE = 120  # calls one agent may make that get as far as the key store
WORKERS = 16
_PEERCRED = struct.Struct("3i")  # pid, uid, gid

# Never passed on, either way: they describe one connection, not the message.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
       "transfer-encoding", "upgrade"}
# From the agent, only these are sent on, and whatever its grant adds under `forward`. Everything
# else is dropped: a list of what to drop could never be complete. Some frameworks let a header
# change the method or the path after the rule was matched (X-HTTP-Method-Override, X-Original-URL),
# and Range would let an API that echoes the key be asked for it a few bytes at a time, each piece
# too short to recognise. Cookie is not here, and a grant cannot add it: a session the agent holds
# is a second credential the owner never approved.
SENT = {"accept", "accept-language", "content-type", "user-agent", "if-match", "if-none-match", "if-modified-since",
        "if-unmodified-since", "idempotency-key"}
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
    request_id: str = ""  # the broker's own name for this call, in its request log and on Vouch


async def deny(call: Call) -> str:
    """Until the broker can ask the phone about API calls, every one is refused."""
    return "deny"


def _reason(value: str) -> str | None:
    """The agent's reason as the owner will read it: one line, with nothing that hides or reorders text."""
    try:
        value = value.encode("latin-1").decode("utf-8")
    except UnicodeError:
        pass
    shown = "".join(c for c in value if c.isspace() or not (unicodedata.category(c) in _HIDDEN or c in _BLANK))
    return " ".join(shown.split())[:MAX_REASON] or None


# --- taking the key out of an answer ---

# One character written another way. A backslash in front of punctuation (\/ in PHP's JSON, \" and
# \\ everywhere) is read apart from the rest, because an answer can hold millions of them and these
# can be read without running any Python for each.
_SLASHED = re.compile(rb"\\([!-/:-@\[-`{-~])")
# (A backslash that is itself escaped starts nothing: the level above reads that pair first.)
_ESCAPE = re.compile(rb"%[0-9A-Fa-f]{2}|\\(?<!\\\\)u[0-9A-Fa-f]{4}|\\(?<!\\\\)x[0-9A-Fa-f]{2}"
                     rb"|&#[0-9]{1,7};?|&#[xX][0-9A-Fa-f]{1,6};?|&[A-Za-z][A-Za-z0-9]{1,31};?")
_ENTITY = {name.encode(): ord(text) for name, text in html.entities.html5.items() if len(text) == 1}
# Base64 is often wrapped (MIME breaks a line every 76 characters), and the break may itself be escaped.
_GAP = r"(?:[\r\n \t]|\\[rnt])*"
_B64 = "[A-Za-z0-9+/_-]"
_BEFORE = re.compile((_B64 + _GAP + r"\Z").encode())


def _plain(escape: bytes) -> int:
    """The character an escape stands for, or 0 if it is not one a key can hold."""
    lead, second = escape[0], escape[1]
    if lead == 0x25:  # %
        n = int(escape[1:], 16)
    elif lead == 0x5c:  # backslash
        n = int(escape[2:], 16)
    elif second != 0x23:  # &name;
        n = _ENTITY.get(escape[1:], 0)
    else:  # &#47; or &#x2f;
        digits = escape[2:].rstrip(b";")
        n = int(digits[1:], 16) if digits[:1] in b"xX" else int(digits)
    return n if 0x20 <= n < 0x7f else 0


class _Unslashed:
    """An answer with the backslash taken off each escaped piece of punctuation."""
    STEP = 1 << 20

    def __init__(self, below: bytes):
        self._below, self._at = below, None
        if b"\\" not in below:
            self.data = below
            return
        # A megabyte at a time. One pass over ten would keep every other thread, the event loop
        # among them, waiting until it was done.
        parts, at = [], 0
        while at < len(below):
            cut = min(len(below), at + self.STEP)
            while cut < len(below) and below[cut - 1] == 0x5c:
                cut += 1  # never between a backslash and what it escapes
            parts.append(_SLASHED.sub(rb"\1", below[at:cut]))
            at = cut
        self.data = b"".join(parts)

    def below(self, start: int, end: int) -> tuple[int, int]:
        if self._at is None:  # worked out only if the key turns up at this level or under it
            self._at = [m.start() - i for i, m in enumerate(_SLASHED.finditer(self._below))]
        return self._place(start)[0], self._place(end - 1)[1]

    def _place(self, x: int) -> tuple[int, int]:
        i = bisect.bisect_right(self._at, x) - 1
        if i >= 0 and self._at[i] == x:
            return x + i, x + i + 2
        return x + i + 1, x + i + 2


class _Unescaped:
    """An answer with one level of the other escapes read, and where each place in it was before."""

    def __init__(self, below: bytes, budget: list[int]):
        parts, at, size = [], 0, 0
        self._at, self._start, self._end = [], [], []
        known: dict[bytes, int] = {}
        for m in _ESCAPE.finditer(below):
            start, end = m.span()
            escape = below[start:end]
            n = known.get(escape)
            if n is None:
                n = known[escape] = _plain(escape)
            budget[0] -= 1
            if not n:
                continue
            if budget[0] < 0:
                raise Refusal(502, "response_refused", "the API's answer has more escaped characters than the broker will search")
            size += start - at
            parts += (below[at:start], bytes((n,)))
            self._at.append(size)
            self._start.append(start)
            self._end.append(end)
            size, at = size + 1, end
        parts.append(below[at:])
        self.data = b"".join(parts) if self._at else below

    def below(self, start: int, end: int) -> tuple[int, int]:
        return self._place(start)[0], self._place(end - 1)[1]

    def _place(self, x: int) -> tuple[int, int]:
        i = bisect.bisect_right(self._at, x) - 1
        if i < 0:
            return x, x + 1
        if self._at[i] == x:
            return self._start[i], self._end[i]
        at = self._end[i] + x - self._at[i] - 1
        return at, at + 1


def _levels(data: bytes, budget: list[int]):
    """`data`, then `data` with its escapes read, level by level, each with the way back to `data`."""
    layers: list[_Unslashed | _Unescaped] = []
    if len(data) > Finder.MAX_MARKS and sum(data.count(c) for c in (b"%", b"&", b"\\")) > Finder.MAX_MARKS:
        raise Refusal(502, "response_refused", "the API's answer has more escaped characters than the broker will search")
    yield data, layers
    for _ in range(Finder.DEPTH):
        for read in (_Unslashed, lambda d: _Unescaped(d, budget)):
            layer = read(data)
            if layer.data is not data:
                layers.append(layer)
                data = layer.data
                yield data, layers


class Finder:
    """Finds the key in an answer however the API wrote it: as it is, percent-encoded, JSON- or
    HTML-escaped (in any mix, and escaped twice over), in hex, in UTF-16, and in base64 wherever it
    falls inside a longer encoded text, wrapped or not. `sent` is what was put on the wire for it
    (the whole header value), looked for the same ways. An API that changes the key some other way
    before returning it is not caught. `anycase` is for header names, which do not keep their case."""

    DEPTH = 3  # escapes inside escapes, this many levels down
    # Reading an escape takes time, and the API chooses how many there are. Past these the answer is
    # refused: this many read, or this many of the characters an escape starts with.
    MAX_ESCAPES = 500_000
    MAX_MARKS = 2_000_000

    def __init__(self, secret: str, sent: tuple[str, ...] = (), anycase: bool = False):
        self._anycase = anycase
        needles: set[bytes] = set()
        encoded: list[tuple[int, str]] = []
        for text in dict.fromkeys((secret, *sent)):
            raw = text.encode()
            # The key may itself hold something that reads as an escape. Then an answer read one level
            # down holds the key read one level down, in whichever order its escapes came off.
            reads, todo = {raw}, [raw]
            while todo:
                for read in (_Unslashed(todo[-1]).data, _Unescaped(todo.pop(), [self.MAX_ESCAPES]).data):
                    if read not in reads:
                        reads.add(read)
                        todo.append(read)
            needles |= reads | {r.replace(b" ", b"+") for r in reads}  # a space is a + in a form
            digits = raw.hex()
            encoded += [(len(digits), re.escape(d) + _hex(digits[1:])) for d in {digits[0], digits[0].upper()}]
            encoded += [(len(raw) * 2, re.escape(text.encode(c).decode("latin-1"))) for c in ("utf-16-le", "utf-16-be")]
            for lead in range(3):
                enc = base64.b64encode(b"\0" * lead + raw).decode()
                cut = (0, 3, 2)[(lead + len(raw)) % 3]
                # Only the characters this text alone decides are looked for. The one after them that it
                # shares with its neighbour holds a few bits of it, so that goes too, and any padding.
                # (The one before is taken in spans(), which is what the empty group at the end is for.)
                core = [{"+": "+-", "/": "/_"}.get(c, c) for c in enc[(0, 2, 3)[lead]:len(enc) - cut]]
                rest = "".join(f"{_GAP}[{re.escape(c)}]" for c in core[1:])
                rest += (f"(?:{_GAP}{_B64})?" if cut else "") + f"(?:{_GAP}=){{0,2}}" + ("()" if lead else "")
                encoded += [(len(core), re.escape(first) + rest) for first in core[0]]
        if anycase:
            needles = {n.lower() for n in needles}
        self._needles = sorted((n for n in needles if len(n) >= MIN_SECRET), key=len, reverse=True)
        # Every branch starts with one fixed byte, which lets the search skip through megabytes
        # without trying each branch at each place.
        encoded.sort(key=lambda e: -e[0])
        self._encoded = re.compile("|".join(e for _, e in encoded).encode("latin-1"), re.IGNORECASE if anycase else 0)

    def spans(self, data: bytes) -> list[tuple[int, int]]:
        """Where the key is, as (start, end) in `data`, in order and not overlapping."""
        found: list[tuple[int, int]] = []
        for level, layers in _levels(data, [self.MAX_ESCAPES]):
            hay = level.lower() if self._anycase else level
            here: list[tuple[int, int]] = []
            for needle in self._needles:
                at = hay.find(needle)
                while at >= 0:
                    here.append((at, at + len(needle)))
                    at = hay.find(needle, at + 1)
            for m in self._encoded.finditer(hay):
                start = m.start()
                if m.lastindex:
                    # Base64 that began mid-group: the character before holds a few bits of the key's first byte.
                    before = _BEFORE.search(hay, max(0, start - 80), start)
                    start = before.start() if before else start
                here.append((start, m.end()))
            for layer in reversed(layers):
                here = [layer.below(*span) for span in here]
            found += here
        merged: list[tuple[int, int]] = []
        for start, end in sorted(found):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        return merged

    def scrub(self, data: bytes) -> bytes:
        spans = self.spans(data)
        if not spans:
            return data
        out, at = [], 0
        for start, end in spans:
            out += [data[at:start], REDACTED]
            at = end
        return b"".join([*out, data[at:]])


def _hex(digits: str) -> str:
    return "".join(f"[{d}{d.upper()}]" if d.isalpha() else d for d in digits.lower())


# --- the call to the API ---

class _Connection(http.client.HTTPConnection):
    """Connects to the addresses the broker looked up and checked, not to whatever the name says a moment later."""

    def __init__(self, host: str, port: int, addresses: list[str], context: ssl.SSLContext | None, end: float):
        super().__init__(host, port, timeout=CONNECT_TIMEOUT)
        self._addresses, self._context, self._end = addresses, context, end
        self._raw: socket.socket | None = None
        self.late = False

    def connect(self) -> None:
        last: OSError = OSError("no address")
        for ip in self._addresses:
            left = self._end - time.monotonic()
            if left <= 0 or self.late:
                raise TimeoutError
            try:
                sock = socket.create_connection((ip, self.port), min(CONNECT_TIMEOUT, left))
                break
            except OSError as e:
                last = e
        else:
            raise last
        sock.settimeout(READ_TIMEOUT)
        if self._context:
            # The handshake is a step of its own so that cut() can end it: it needs the socket first.
            sock = self._context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
        self._raw = sock
        if self.late:
            sock.close()
            raise TimeoutError
        if self._context:
            sock.do_handshake()
        self.sock = sock

    def cut(self) -> None:
        """Run from another thread when the call has had its time. Whatever this connection is waiting
        on, a handshake, a header a byte at a time, a body, ends now."""
        self.late = True
        if self._raw:
            try:
                socket.socket.shutdown(self._raw, socket.SHUT_RDWR)  # the connection under TLS, not a TLS goodbye
            except OSError:
                pass


def _inflate(body: bytes, encoding: str) -> bytes:
    """An answer that came compressed although the broker asked for it plain. Bounded, so a small
    answer cannot unpack into a huge one."""
    names = [e.strip().lower() for e in encoding.split(",") if e.strip() and e.strip().lower() != "identity"]
    if not names:
        # Compressed all the same, and not said so: it could not be searched, and the caller could unpack it.
        if body[:2] == b"\x1f\x8b":
            raise Refusal(502, "response_refused", "the API's answer is compressed and does not say so")
        return body
    if not body:
        return body
    if len(names) > 1 or names[0] not in ("gzip", "x-gzip", "deflate"):
        raise Refusal(502, "response_refused", "the API answered in a compressed form the broker cannot read")
    tries = (zlib.MAX_WBITS | 16,) if "gzip" in names[0] else (zlib.MAX_WBITS, -zlib.MAX_WBITS)
    for wbits in tries:
        out, left = bytearray(), body
        try:
            # A gzip answer may be several members end to end. A reader unpacks them all, so the broker does.
            while left:
                d = zlib.decompressobj(wbits)
                out += d.decompress(left, MAX_BODY + 1 - len(out))
                if len(out) > MAX_BODY or d.unconsumed_tail:
                    raise Refusal(502, "response_refused", "the API's answer is larger than the broker passes on")
                if not d.eof or (d.unused_data and wbits != zlib.MAX_WBITS | 16):
                    raise zlib.error
                left = d.unused_data
        except zlib.error:
            continue
        return bytes(out)
    raise Refusal(502, "response_refused", "the API's compressed answer could not be read")


def fetch(grant: Grant, addresses: list[str], method: str, target: str, headers: list[tuple[str, str]], body: bytes,
          clock=time.monotonic) -> tuple[int, list[tuple[str, str]], bytes]:
    """One request to the API, on its own connection. Redirects are returned, never followed."""
    u = urlsplit(grant.upstream)
    end = clock() + UPSTREAM_TIMEOUT
    conn = watch = resp = None
    if u.scheme not in ("http", "https"):
        raise Refusal(502, "upstream_unreachable", "this API's address is not http or https")
    # Looked at again at each call: the file is read at each call, and whoever could swap it would
    # choose which server the key is sent to.
    if u.scheme == "https" and grant.ca and (why := grants.untrusted_file(grant.ca, {os.geteuid()})):
        log.error("%s: the ca file cannot be trusted: %s", grant.name, why)
        raise Refusal(502, "upstream_unreachable", "this API's ca file cannot be trusted")
    try:
        # With a ca, only that file is trusted. There is no way to turn the check off.
        context = ssl.create_default_context(cafile=grant.ca) if u.scheme == "https" else None
        conn = _Connection(u.hostname, u.port or (443 if context else 80), addresses, context, time.monotonic() + UPSTREAM_TIMEOUT)
        # Each wait on the API has its own limit, but an API that sends a byte now and then would
        # never reach it. This ends the call at its time whatever it is waiting on.
        watch = threading.Timer(UPSTREAM_TIMEOUT, conn.cut)
        watch.daemon = True
        watch.start()
        conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        for name, value in headers:
            conn.putheader(name, value)
        conn.endheaders(body or None)
        resp = conn.getresponse()
        # A header line the parser could not read ends the headers early for it, and the rest, a
        # Content-Encoding among them, would go unseen.
        if resp.msg.defects or resp.msg.get_payload():
            raise Refusal(502, "response_refused", "the API's answer has a header the broker cannot read")
        if resp.status < 200:
            raise Refusal(502, "response_refused", "the API tried to switch protocols")
        if resp.status == 206:
            # The broker never asks for part of an answer. A piece of the key would be too short to recognise.
            raise Refusal(502, "response_refused", "the API answered with part of an answer, which the broker does not pass on")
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
            if clock() > end or conn.late:
                raise Refusal(502, "response_refused", "the API's answer did not end; streams are not passed on")
        if conn.late:
            raise TimeoutError
        if declared is not None and len(got) != declared:
            raise http.client.IncompleteRead(b"")
        return resp.status, resp.getheaders(), _inflate(bytes(got), resp.getheader("Content-Encoding") or "")
    except ssl.SSLCertVerificationError:
        raise Refusal(502, "upstream_unreachable", "the API's certificate was not accepted") from None
    except ValueError:
        # http.client refuses a header or a path with a line break in it. Its message can quote the value.
        raise Refusal(400, "bad_request", "a header or the path has a character that cannot be sent") from None
    except (OSError, http.client.HTTPException) as e:
        if conn and conn.late and resp:
            raise Refusal(502, "response_refused", "the API's answer did not end; streams are not passed on") from None
        if conn and conn.late:
            raise Refusal(502, "upstream_unreachable", "the API did not answer in time") from None
        raise Refusal(502, "upstream_unreachable", f"the API did not answer properly ({type(e).__name__})") from None
    finally:
        if watch:
            watch.cancel()
        if conn:
            conn.close()


# --- the proxy ---

@dataclass(frozen=True)
class _Matched:
    """A request that a rule covers, before its body has been read."""
    name: str
    grant: Grant
    rule: Rule
    method: str
    target: str
    path: str
    query: str | None
    reason: str | None
    content_type: str | None


def _answer(status: int, code: str, message: str) -> bytes:
    """A refusal written out whole, for a caller whose request is not going to be read."""
    body = json.dumps({"error": code, "message": message}).encode()
    reason = {403: "Forbidden", 429: "Too Many Requests"}[status]
    return (f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nVouch-Error: {code}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body


class Proxy:
    # Calls to APIs, the lookups before them and the search of their answers run here, apart from the
    # threads the rest of the broker waits on (its browser, the web-login poll). Shared by every Proxy.
    _pool: ThreadPoolExecutor | None = None

    def __init__(self, agents: dict[int, Agent], store: Store, secrets: Secrets,
                 approve: Callable[[Call], Awaitable[str]] = deny, lookup=grants.lookup, fetch=fetch, clock=time.monotonic,
                 finished: Callable[[Call, int | None, str | None], None] | None = None):
        self.agents = agents
        self.store = store
        self.secrets = secrets
        self.approve = approve
        self._finished = finished or (lambda call, status, code: None)  # told what became of each call that was allowed
        self._lookup = lookup
        self._fetch = fetch
        self._clock = clock
        self._unguarded: set[int] = set()  # API ports last seen without the port guard, to say so once
        self._recent: dict[str, collections.deque[float]] = {}  # when each agent's last calls were made
        self._open: dict[int, int] = {}  # connections, by unix user
        self._fetching: dict[str, asyncio.Semaphore] = {}

    def _in_pool(self, fn, *args):
        if Proxy._pool is None:
            Proxy._pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="credbroker-api")
        return asyncio.get_running_loop().run_in_executor(Proxy._pool, fn, *args)

    def match(self, agent: Agent, name: str, method: str, target: str, headers: list[tuple[str, str]]) -> _Matched:
        """The grant and the rule for a request, from its first line and headers alone, or Refusal.
        Nothing here waits, reads a key or asks anyone, so it is done before the body is read."""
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
        names = [k.lower() for k, _ in headers]
        # Some servers read an underscore in a header's name as a hyphen. X_Api_Key would be a second key header to them.
        if any("_" in k for k in names):
            raise Refusal(400, "bad_request", "a header name has an underscore, which the broker does not send on")
        # What the owner is shown must be what the API gets: two of these could be read either way.
        if names.count("content-type") > 1 or names.count("vouch-reason") > 1:
            raise Refusal(400, "bad_request", "Content-Type and Vouch-Reason may each be sent once")
        given = {k.lower(): v for k, v in headers}
        return _Matched(name, grant, rule, method, target, path, query or None, _reason(given.get("vouch-reason", "")),
                        given.get("content-type"))

    async def call(self, agent: Agent, m: _Matched, headers: list[tuple[str, str]],
                   body: bytes) -> tuple[int, list[tuple[str, bytes]], bytes, str]:
        """One matched call for `agent`. Returns status, headers, body and the rule's name, or raises Refusal."""
        grant, rule, method, path = m.grant, m.rule, m.method, m.path

        # Before the key store is asked anything: a count of this agent's calls in the last minute.
        now = self._clock()
        recent = self._recent.setdefault(agent.name, collections.deque())
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= MAX_PER_MINUTE:
            raise Refusal(429, "busy", "too many calls in a minute. Wait, then ask again")
        recent.append(now)

        # A grant that cannot work must not put a prompt on the owner's phone. (Secrets remembers the
        # answer for a while: calls that are refused anyway must not each cost a read of the store.)
        try:
            if not self.secrets.known(agent.name, grant.secret):
                await self.secrets.check(agent.name, grant.secret)
        except SecretError as e:
            # The code only. The text is a store's, and a store from another package could put anything in it.
            log.error("%s: %s: the key cannot be read: %s", agent.name, grant.name, e.code)
            raise Refusal(502, "store_unavailable", "the key for this API cannot be read right now") from None
        asked = Call(agent.name, grant, rule, method, path, m.query, m.reason, m.content_type, body, os.urandom(8).hex())
        decision = await self.approve(asked)
        if decision == "timeout":
            raise Refusal(504, "timeout", "nobody answered in time")
        if decision not in ("once", "timed", "always", "standing"):
            raise Refusal(403, "denied", "your owner did not approve this call")
        try:
            status, back, data = await self._allowed(agent, m, headers, body)
        except Refusal as r:
            self._finished(asked, None, r.code)
            raise
        except asyncio.CancelledError:
            self._finished(asked, None, "cancelled")
            raise
        self._finished(asked, status, None)
        return status, back, data, rule.name

    async def _allowed(self, agent: Agent, m: _Matched, headers: list[tuple[str, str]],
                       body: bytes) -> tuple[int, list[tuple[str, bytes]], bytes]:
        """The call itself, once it is approved."""
        grant, rule, method, path, name = m.grant, m.rule, m.method, m.path, m.name
        try:
            secret = await self.secrets.resolve(agent.name, grant.secret)
        except SecretError as e:
            log.error("%s: %s: the key cannot be read: %s", agent.name, grant.name, e.code)
            raise Refusal(502, "store_unavailable", "the key for this API cannot be read right now") from None
        # A space at either end too: an API would trim it, and what it echoed would not be what was sent.
        if len(secret.encode()) < MIN_SECRET or not secret.isprintable() or not secret.isascii() or secret != secret.strip():
            log.error("%s: the key is shorter than %d characters, is not plain text, or starts or ends with a space, "
                      "and cannot be kept out of answers", grant.name, MIN_SECRET)
            raise Refusal(502, "store_unavailable", "the key for this API cannot be used safely")

        # The owner may have changed the grant while the phone or the key store was being waited on.
        # What was approved is this rule as it stood, so the call goes only if it still stands.
        fresh = self.store.api_grant(name)
        try:
            again = grants.find_rule(fresh, method, path) if fresh and agent.name in fresh.agents else None
        except PathError:
            again = None
        if again is None or again.name != rule.name or grants.rule_hash(fresh, again) != grants.rule_hash(grant, rule):
            log.warning("%s: %s: the grant changed while the call waited: refused", agent.name, grant.name)
            self.secrets.forget(grant.secret)  # removed or changed: its key is not kept for a grant that may be gone
            raise Refusal(403, "not_allowed", "this API's grant changed while the call was waiting. Ask again")
        grant, rule = fresh, again

        if grant.basic:
            auth = ("Authorization", "Basic " + base64.b64encode(f"{grant.username}:{secret}".encode()).decode())
        else:
            head, _, text = grant.header.partition(":")
            auth = (head, text.strip().replace("{secret}", secret))
        u = urlsplit(grant.upstream)
        # Names the agent listed under Connection, in any Connection header, are its own hop-by-hop headers.
        listed = {t.strip().lower() for k, v in headers if k.lower() == "connection" for t in v.split(",")}
        send = (SENT | {h.lower() for h in grant.forward}) - listed - {auth[0].lower()}
        out = [(k, v) for k, v in headers if k.lower() in send]
        out += [("Host", u.netloc), auth, ("Accept-Encoding", "identity"), ("Connection", "close")]
        if body or method in ("POST", "PUT", "PATCH"):
            out.append(("Content-Length", str(len(body))))

        try:
            addresses = ([u.hostname] if grants._is_ip(u.hostname)
                         else await asyncio.wait_for(self._in_pool(self._lookup, u.hostname), CONNECT_TIMEOUT))
        except (OSError, TimeoutError):
            raise Refusal(502, "upstream_unreachable", "the API's address could not be found") from None
        # Checked when the grant was saved, and again now: a name can be pointed somewhere else since.
        if u.scheme == "http" and not (grant.allow_plain_http and grants._private(u.hostname, lambda host: addresses)):
            log.error("%s: plain http to an address that is not private: refused", grant.name)
            raise Refusal(502, "upstream_unreachable", "this API is set to plain http, which is only allowed to a private address")
        def work() -> tuple[int, list[tuple[str, bytes]], bytes]:
            # The target goes on as the agent wrote it, not rebuilt from the segments the rule was matched
            # on. That is safe only while grants.segments() refuses everything an API could read another way.
            status, got, data = self._fetch(grant, addresses, method, u.path.rstrip("/") + m.target, out, body)
            # The search runs here too, not on the event loop: an answer can be megabytes.
            found, in_name = Finder(secret, (auth[1],)), Finder(secret, (auth[1],), anycase=True)
            listed = {t.strip().lower() for k, v in got if k.lower() == "connection" for t in v.split(",")}
            back = []
            for k, v in got:
                low = k.lower()
                if low in NOT_RETURNED or low in listed or low.startswith("vouch-") or low == "content-encoding":
                    continue
                # A folded header arrives with its line break still in it. It is not passed on.
                if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", k) or re.search(r"[\x00-\x08\x0a-\x1f\x7f]", v):
                    continue
                if in_name.spans(k.encode()):
                    continue  # the key as a header's name. Names do not keep their case, so it is looked for in any
                back.append((k, found.scrub(v.encode("latin-1", "replace"))))
            return status, back, found.scrub(data)
        # One agent cannot take every thread: its calls beyond a few wait their turn.
        async with self._fetching.setdefault(agent.name, asyncio.Semaphore(MAX_FETCHES)):
            return await self._in_pool(work)

    # --- HTTP on the socket ---

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        _, uid, _ = _PEERCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEERCRED.size))
        agent = self.agents.get(uid)
        # Who is calling is known before a byte is read, so nothing is read for a stranger, or for an
        # agent that already has its share of connections open.
        if agent is None:
            log.warning("api refused: uid %d is not a broker agent", uid)
            return await self._turn_away(reader, writer, _answer(403, "no_grant", "you are not one of the broker's agents"))
        await self._serve(agent, reader, writer)

    async def handle_port(self, agent: Agent, guarded: Callable[[], bool], peer_uid: Callable[[socket.socket], int | None],
                          reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """A connection to an agent's TCP port. A port cannot say who is calling, so the port is the
        identity, and that holds only while nobody else can connect to it. Two things are checked
        before a byte is read, and a connection that fails either is dropped with no answer: the
        port guard says it restricts this port to this agent, and the kernel says this connection's
        other end is a socket of that agent's unix user."""
        sock = writer.get_extra_info("socket")
        port = sock.getsockname()[1]
        if not guarded():
            if port not in self._unguarded:
                self._unguarded.add(port)
                log.error("%s: API port %d is not served: the port guard does not restrict it to this agent (%s). "
                          "Run: sudo browser/setup %s:<browser port>:%d", agent.name, port, config.GUARD_STATE, agent.name, port)
            return writer.transport.abort()
        if port in self._unguarded:
            self._unguarded.discard(port)
            log.info("%s: API port %d is restricted by the port guard again, and served", agent.name, port)
        uid = await asyncio.get_running_loop().run_in_executor(None, peer_uid, sock)
        if uid != agent.uid:
            log.error("%s: a connection to API port %d from %s was dropped", agent.name, port,
                      "a user that could not be told" if uid is None else f"uid {uid}")
            return writer.transport.abort()
        await self._serve(agent, reader, writer, by_path=True)

    async def _serve(self, agent: Agent, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, by_path: bool = False) -> None:
        uid = agent.uid
        if sum(self._open.values()) >= MAX_CONNECTIONS or self._open.get(uid, 0) >= MAX_PER_AGENT:
            log.warning("%s api refused: too many connections open", agent.name)
            return await self._turn_away(reader, writer, _answer(429, "busy", "too many calls at once. Finish some, then ask again"))
        self._open[uid] = self._open.get(uid, 0) + 1
        try:
            await self._one(agent, reader, writer, by_path)
        except (ConnectionError, TimeoutError, h11.ProtocolError, OSError):
            writer.transport.abort()  # gone, or not reading: nothing more is kept for it
        finally:
            self._open[uid] -= 1
            if not self._open[uid]:
                del self._open[uid]
            writer.close()

    async def _turn_away(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, answer: bytes) -> None:
        try:
            writer.write(answer)
            await asyncio.wait_for(writer.drain(), 5)
            await self._discard(reader)
        except (ConnectionError, TimeoutError, OSError):
            pass
        finally:
            writer.close()

    @staticmethod
    async def _discard(reader: asyncio.StreamReader) -> None:
        """Closing on a request that is still arriving can lose the caller the answer it was just sent.
        What it sends in the next moment is taken and dropped, for a second at most."""
        end, left = time.monotonic() + 1, MAX_BODY
        try:
            while left > 0 and time.monotonic() < end:
                data = await asyncio.wait_for(reader.read(65536), 0.2)
                if not data:
                    return
                left -= len(data)
        except TimeoutError:
            pass

    async def _one(self, agent: Agent, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, by_path: bool = False) -> None:
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEAD)
        line, head_only, unread = "?", False, False
        try:
            request = await self._head(conn, reader)
            method, target = request.method.decode("ascii"), request.target.decode("ascii", "replace")
            head_only = method == "HEAD"
            headers = [(k.decode("ascii"), v.decode("latin-1")) for k, v in request.headers]
            name = next((v for k, v in headers if k == "host"), "").rsplit(":", 1)[0].lower()
            if by_path:
                name, target = self._from_port(writer, name, target, headers)
            # The name goes in the log only if it could be a grant's: anything else is the caller's own text.
            line = f"{name if grants.NAME.fullmatch(name) else '?'} {method[:10]} {target.partition('?')[0][:200]!r}"
            # The grant and the rule first: a request no rule allows does not get its body read.
            unread = any(k == "transfer-encoding" or k == "content-length" and v.strip() != "0" for k, v in headers)
            matched = self.match(agent, name, method, target, headers)
            body = await self._body(conn, reader, writer)
            unread = False
            status, back, data, rule = await self._while_there(reader, self.call(agent, matched, headers, body))
            log.info("%s api %s -> %d (rule %r)", agent.name, line, status, rule)
        except (ConnectionError, TimeoutError):
            raise
        except Refusal as r:
            log.info("%s api %s -> refused: %s", agent.name, line, r.code)
            status, data = r.status, json.dumps({"error": r.code, "message": str(r)}).encode()
            back = [("Content-Type", "application/json"), ("Vouch-Error", r.code)]
        except Exception as e:  # noqa: BLE001 - the caller is always answered, and never with what went wrong inside
            log.error("%s api %s: internal error: %s", agent.name, line, type(e).__name__)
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
        # An agent that asks and never reads would otherwise keep the answer in memory for good.
        await asyncio.wait_for(writer.drain(), WRITE_TIMEOUT)
        if unread:  # refused with its body still on the way
            await self._discard(reader)

    @staticmethod
    def _from_port(writer: asyncio.StreamWriter, host: str, target: str, headers: list[tuple[str, str]]) -> tuple[str, str]:
        """On a TCP port the API's name is the first part of the path: /radarr/api/v3/movie is
        /api/v3/movie on radarr. Unlike the socket, a web page can reach a port on this machine through
        the agent's own browser, which is the agent's user. So a request a browser made for a page
        is refused, and so is one for any name but this machine's: a name someone else points here
        would let their page read the answers."""
        port = writer.get_extra_info("socket").getsockname()[1]
        asked = next((v for k, v in headers if k == "host"), "").lower()
        if asked not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise Refusal(400, "bad_request", f"call this port as http://127.0.0.1:{port}/<api>/<path>")
        if any(k in ("origin", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest") for k, _ in headers):
            raise Refusal(403, "not_allowed", "this port does not take requests from a web page")
        if not target.startswith("/"):
            raise Refusal(400, "bad_request", "ask for a path that starts with the API's name, like /radarr/api/items")
        name, slash, rest = target[1:].partition("/")
        if not slash:  # /radarr or /radarr?page=2: the API's own top
            name, mark, query = name.partition("?")
            rest = mark + query
        return name, "/" + rest

    async def _while_there(self, reader: asyncio.StreamReader, call):
        """`call`, given up if the agent hangs up first: nobody is left to hand the answer to, and a
        prompt it left on the owner's phone is withdrawn (when the approver handles being cancelled)."""
        task, gone = asyncio.ensure_future(call), asyncio.ensure_future(reader.read(1))
        try:
            await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done() and gone.result() == b"":
                task.cancel()
                await asyncio.wait({task})
                raise ConnectionError
            return await task
        finally:
            gone.cancel()
            if not task.done():
                task.cancel()

    async def _head(self, conn: h11.Connection, reader: asyncio.StreamReader) -> h11.Request:
        raw, end = bytearray(), time.monotonic() + HEAD_TIMEOUT
        bad = Refusal(400, "bad_request", "that is not an HTTP request the broker accepts")
        while True:
            try:
                event = conn.next_event()
            except h11.RemoteProtocolError:
                raise bad from None
            if event is h11.NEED_DATA:
                # One limit for the whole of it: a byte every few seconds must not keep the connection for good.
                data = await asyncio.wait_for(reader.read(65536), max(0.001, min(READ_TIMEOUT, end - time.monotonic())))
                raw += data
                conn.receive_data(data)
            elif isinstance(event, h11.Request):
                # Stricter than the parser: nothing that two readers could frame or split differently.
                head = bytes(raw).split(b"\r\n\r\n")[0]
                names = [k for k, _ in event.headers]
                if (len(head) > MAX_HEAD or re.search(rb"\r\n[ \t]", head) or b"\n" in head.replace(b"\r\n", b"")
                        or (b"content-length" in names and b"transfer-encoding" in names)):
                    raise bad
                if any(k == b"content-length" and int(v) > MAX_BODY for k, v in event.headers):
                    raise Refusal(413, "request_too_large", "the body is larger than the broker passes on")
                return event
            else:  # the caller closed before a whole request arrived
                raise ConnectionError

    async def _body(self, conn: h11.Connection, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
        body, pieces, end = bytearray(), 0, time.monotonic() + BODY_TIMEOUT
        while True:
            try:
                event = conn.next_event()
            except h11.RemoteProtocolError:
                raise Refusal(400, "bad_request", "that is not an HTTP request the broker accepts") from None
            if event is h11.NEED_DATA:
                if conn.they_are_waiting_for_100_continue:
                    writer.write(conn.send(h11.InformationalResponse(status_code=100, headers=[])))
                conn.receive_data(await asyncio.wait_for(reader.read(65536), max(0.001, min(READ_TIMEOUT, end - time.monotonic()))))
            elif isinstance(event, h11.Data):
                body += event.data
                pieces += 1
                if len(body) > MAX_BODY:
                    raise Refusal(413, "request_too_large", "the body is larger than the broker passes on")
                # Each chunk costs time to take apart whatever its size. A body cut into tiny ones is not read.
                if pieces > 1024 + len(body) // 512:
                    raise Refusal(400, "bad_request", "the body is cut into too many small chunks")
                if not pieces % 64:
                    await asyncio.sleep(0)  # the rest of the broker runs on this loop too
            elif isinstance(event, h11.EndOfMessage):
                return bytes(body)
            else:
                raise ConnectionError

    async def serve_port(self, agent: Agent, port: int, guarded: Callable[[], bool],
                         peer_uid: Callable[[socket.socket], int | None] = net.peer_uid) -> asyncio.AbstractServer:
        """The same interface for one agent on 127.0.0.1:<port>, and on no other address. The port is
        taken whether or not the guard covers it yet, so that nobody else can take it; what arrives
        while it is not covered is dropped unanswered."""
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await self.handle_port(agent, guarded, peer_uid, reader, writer)
        return await asyncio.start_server(handle, "127.0.0.1", port)

    async def serve(self, path: str, group: str | None = config.SOCKET_GROUP) -> asyncio.AbstractServer:
        if os.path.exists(path):
            os.unlink(path)
        server = await asyncio.start_unix_server(self.handle, path=path)
        if group:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
        os.chmod(path, 0o660)
        return server
