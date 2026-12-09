"""Grants: which API an agent may call, and which methods and paths.

A grant is kept in the broker's database (store.py) and written by hand as TOML:

    [apis.movies]
    description = "Movies"
    upstream    = "https://movies.example.com:7878"
    secret      = "vault://kv/apis/movies#key"
    header      = "X-Api-Key: {secret}"
    agents      = ["research"]

    [[apis.movies.rules]]
    name    = "read"
    match   = ["GET /api/v3/**"]
    longest = "always"

This module checks a grant, matches a call against its rules, and reads and
writes that TOML. It never holds a key, only the reference to one.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tomllib
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes, urlsplit

from .approval import _BLANK, _HIDDEN
from .net import PRIVATE, lookup  # noqa: F401 - used through this module
from .net import is_ip as _is_ip  # noqa: F401
from .net import private as _private
from .stores import SecretError, scheme_of

METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
LONGEST = ("once", "timed", "always")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
AGENT = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# A header the broker sets itself, one that changes how the request is framed or which part of the
# answer comes back, or one the agent may send: none can carry the key, and none can be added to
# what an agent may send. The proxy (proxy.py) builds its own lists from these.
RESERVED_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "upgrade", "te", "trailer",
                    "keep-alive", "expect", "cookie", "accept-encoding", "content-encoding", "content-type",
                    "range", "if-range", "content-range", "request-range", "forwarded", "via"}
RESERVED_PREFIXES = ("vouch-", "proxy-", "x-forwarded-")
HEADER_NAME = re.compile(r"[!#$%&'*+.^`|~0-9A-Za-z-]+")  # a token, without the underscore some servers read as a hyphen
HEADER = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*([\x20-\x7e]*)")
# One path segment of a pattern, as it is compared: no escapes, so nothing can be written two ways.
# No semicolon: see segments().
SEGMENT = re.compile(r"[A-Za-z0-9._~!$&'()+,=:@-]+")
MAX_FORWARD = 20
MAX_RULES = MAX_MATCHES = MAX_AGENTS = 20
MAX_PATH = 2048
MAX_SEGMENTS = 64


class GrantError(ValueError):
    """What is wrong with a grant, in words for whoever wrote it."""


class PathError(ValueError):
    """A request path the broker will not match or send on."""


@dataclass(frozen=True)
class Rule:
    name: str
    match: tuple[str, ...]  # "METHOD /pattern", the method in capitals
    longest: str = "always"


@dataclass(frozen=True)
class Grant:
    name: str
    upstream: str
    secret: str
    agents: tuple[str, ...]
    rules: tuple[Rule, ...]
    description: str | None = None
    ca: str | None = None
    header: str | None = None  # "Name: text with {secret}"
    basic: bool = False
    username: str | None = None
    allow_plain_http: bool = False
    forward: tuple[str, ...] = ()  # header names an agent may send, beyond the few every grant allows

    def as_dict(self) -> dict:
        """The TOML shape, with fields that are unset left out."""
        d: dict = {}
        if self.description:
            d["description"] = self.description
        d["upstream"] = self.upstream
        if self.ca:
            d["ca"] = self.ca
        d["secret"] = self.secret
        if self.basic:
            d["basic"], d["username"] = True, self.username
        else:
            d["header"] = self.header
        d["agents"] = list(self.agents)
        if self.forward:
            d["forward"] = list(self.forward)
        if self.allow_plain_http:
            d["allow_plain_http"] = True
        d["rules"] = [{"name": r.name, "match": list(r.match), "longest": r.longest} for r in self.rules]
        return d


# --- paths ---

def segments(path: str) -> tuple[bytes, ...]:
    """A request path as the segments it is matched on, each decoded once.

    Refused: anything that could mean one path here and another at the API. That
    is `.` and `..`, an encoded slash or backslash, an escape that decodes to
    another escape, an empty segment in the middle, and control characters. Also a
    segment with a semicolon (Tomcat, Jetty and Spring drop `;...` and only then
    look for `..`, so `..;` is `..` to them) and one that ends in a dot or a space
    (which Windows and some frameworks drop, so `7.` is `7` to them).
    A trailing slash is kept, as a last empty segment.

    The path is sent to the API as the agent wrote it, not rebuilt from these
    segments. That is safe only while everything refused here stays refused.
    """
    if not isinstance(path, str) or not path.startswith("/"):
        raise PathError("the path must start with /")
    if len(path) > MAX_PATH:
        raise PathError("the path is too long")
    if not re.fullmatch(r"[\x21-\x7e]+", path) or "?" in path or "#" in path or "\\" in path:
        raise PathError("the path has a character that is not allowed")
    out = []
    parts = path[1:].split("/")
    if len(parts) > MAX_SEGMENTS:
        raise PathError("the path has too many parts")
    for i, raw in enumerate(parts):
        if re.search(r"%(?![0-9A-Fa-f]{2})", raw):
            raise PathError("the path has a bad % escape")
        seg = unquote_to_bytes(raw)
        if seg in (b".", b".."):
            raise PathError("the path has a . or .. segment")
        if any(c < 0x20 or c == 0x7f or c in b"/\\%" for c in seg):
            raise PathError("the path has an encoded slash, an encoded % or a control character")
        if b";" in seg or seg.endswith((b".", b" ")):
            raise PathError("the path has a part with a semicolon, or one that ends in a dot or a space")
        if not seg and i != len(parts) - 1:
            raise PathError("the path has an empty segment")
        out.append(seg)
    return tuple(out)


def _pattern(text: str) -> tuple[str, tuple[str, ...]]:
    """`METHOD /pattern` as (METHOD, segments). `*` is one segment, `**` any number."""
    method, _, path = text.strip().partition(" ")
    method, path = method.upper(), path.strip()
    if method not in METHODS:
        raise GrantError(f"{text!r}: starts with a method, one of {', '.join(METHODS)}")
    if not path.startswith("/") or len(text) > 200:
        raise GrantError(f"{text!r}: is a method, a space and a path that starts with /")
    parts = tuple(path[1:].split("/"))
    for i, p in enumerate(parts):
        if p in ("*", "**") or SEGMENT.fullmatch(p) and not p.endswith("."):
            continue
        if p == "" and i == len(parts) - 1:
            continue  # a trailing slash, or the path / itself
        raise GrantError(f"{text!r}: each part of the path is plain text, * (one part) or ** (any number). "
                         "No % escapes, no semicolon, no dot at the end, and * only on its own")
    return method, parts


def _fits(pattern: tuple[str, ...], path: tuple[bytes, ...]) -> bool:
    """One pass over the path, keeping every place in the pattern it could be at. Trying each way
    a ** could be spent, one after another, takes time that doubles with each ** in the pattern."""
    def spread(at: set[int]) -> set[int]:
        for i in sorted(at):  # a ** may stand for nothing
            while i < len(pattern) and pattern[i] == "**":
                i += 1
                at.add(i)
        return at
    at = spread({0})
    for seg in path:
        after = set()
        for i in at:
            if i == len(pattern):
                continue
            head = pattern[i]
            if head == "**":
                after.add(i)
            elif seg != b"" if head == "*" else head.encode() == seg:
                after.add(i + 1)
        if not after:
            return False
        at = spread(after)
    return len(pattern) in at


def find_rule(grant: Grant, method: str, path: str) -> Rule | None:
    """The first rule that covers this call, or None. Raises PathError for a path that is refused outright.

    Matching is exact: case matters, and `/a` is not `/a/`. An API that is looser than that (one that
    serves `/Admin` or `/admin/` as `/admin`) will serve under a broad rule what a narrower rule placed
    before it was meant to single out. A narrow rule in front of a broad one protects a path only at
    an API that is as strict as this."""
    segs = segments(path)
    method = method.upper() if isinstance(method, str) else ""
    for rule in grant.rules:
        for m in rule.match:
            want, pattern = _pattern(m)
            if want == method and _fits(pattern, segs):
                return rule
    return None


def rule_hash(grant: Grant, rule: Rule) -> str:
    """Changes when what an approval of this rule would allow changes: the paths, how long the
    phone may allow, where the call goes and how it is checked, which key it carries and in which
    header, and what else the agent may send. A standing or timed approval is stored with it and
    ends when it no longer matches."""
    parts = ["vouch-rule-v2", grant.name, grant.upstream, grant.secret, grant.ca or "", grant.header or "",
             grant.username or "", "plain" if grant.allow_plain_http else "", ",".join(sorted(h.lower() for h in grant.forward)),
             rule.name, rule.longest, *sorted(rule.match)]
    return hashlib.sha256("".join(f"{len(p.encode())}:{p}\n" for p in parts).encode()).hexdigest()


# --- checking ---

def _line(value, what: str, most: int) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > most:
        raise GrantError(f"{what} must be text, at most {most} characters, with no space at either end")
    if any(unicodedata.category(c) in _HIDDEN or c in _BLANK for c in value):
        raise GrantError(f"{what} has a control or invisible character")
    return value


def _upstream(value, allow_plain_http: bool, resolve) -> str:
    _line(value, "upstream", 500)
    try:
        u = urlsplit(value)
        host, port = u.hostname, u.port
    except ValueError:
        raise GrantError("upstream is not an address") from None
    if u.scheme not in ("http", "https") or not host:
        raise GrantError("upstream must be an https:// address")
    if u.username is not None or u.password is not None:
        raise GrantError("upstream must not hold a user name or password")
    if u.query or u.fragment or "?" in value or "#" in value:
        raise GrantError("upstream must not have a query or fragment: a key in the address is not supported")
    if u.path not in ("", "/"):
        try:
            segs = segments(u.path)
        except PathError as e:
            raise GrantError(f"upstream: {e}") from None
        if segs[-1] == b"":
            raise GrantError("upstream must not end with /")
    if not re.fullmatch(r"[\x21-\x7e]+", value):
        raise GrantError("upstream must be plain ASCII: write an international name in its xn-- form")
    if u.scheme == "http":
        if not allow_plain_http:
            raise GrantError("upstream must be https://. Plain http:// needs allow_plain_http = true, "
                             "and then the key crosses the network unencrypted")
        if not _private(host, resolve):
            raise GrantError("plain http:// is only allowed to a private or loopback address, even with allow_plain_http")
    del port  # read above so a bad port is refused here
    return value.rstrip("/") if u.path == "/" else value


def untrusted_file(path: str, owners: set[int]) -> str | None:
    """Why a ca file cannot be trusted, or None. Whoever can write it, or rename something over it,
    chooses which API the key is sent to: so the file, and every directory on the way to it, must
    belong to one of `owners` and be writable by nobody else. `owners` always includes root."""
    owners = owners | {0}
    if not path.startswith("/") or os.path.realpath(path) != os.path.normpath(path):
        return "it must be a full path with no symbolic link in it"
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return "it is not a file"
        if st.st_uid not in owners or st.st_mode & 0o022:
            return "it must belong to root or the broker's user and be writable by nobody else"
        at, child = os.path.dirname(path), st
        while True:
            st = os.stat(at)
            # A sticky directory (like /tmp) is safe to pass through when what we enter next is ours:
            # nobody else can rename or remove it.
            sticky = st.st_mode & stat.S_ISVTX and st.st_uid == 0 and child.st_uid in owners
            if st.st_uid not in owners or (st.st_mode & 0o022 and not sticky):
                return f"the directory {at} must belong to root or the broker's user and be writable by nobody else"
            if at == "/":
                return None
            at, child = os.path.dirname(at), st
    except OSError as e:
        return f"it cannot be read ({type(e).__name__})"


def _auth(d: dict) -> tuple[str | None, bool, str | None]:
    header, basic, username = d.get("header"), d.get("basic", False), d.get("username")
    if type(basic) is not bool:
        raise GrantError("basic must be true or false")
    if basic:
        if header is not None:
            raise GrantError("set header or basic, not both")
        _line(username, "username", 100)
        if ":" in username:
            raise GrantError("username must not have a colon")
        return None, True, username
    if username is not None:
        raise GrantError("username goes with basic = true")
    if header is None:
        raise GrantError('say how the key is sent: header = "Name: {secret}", or basic = true with a username')
    _line(header, "header", 300)
    m = HEADER.fullmatch(header)
    if not m or m.group(2).count("{secret}") != 1 or "{secret}" in m.group(1):
        raise GrantError('header must be "Name: text" with {secret} once in the text, like "Authorization: Bearer {secret}"')
    if reserved(m.group(1)):
        raise GrantError(f"header: {m.group(1)} cannot carry the key")
    return header, False, None


def reserved(name: str) -> bool:
    low = name.lower()
    return low in RESERVED_HEADERS or low.startswith(RESERVED_PREFIXES) or not HEADER_NAME.fullmatch(name)


def _forward(value, header: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if (not isinstance(value, list) or len(value) > MAX_FORWARD or not all(isinstance(h, str) for h in value)
            or len({h.lower() for h in value}) != len(value)):
        raise GrantError(f"forward must be a list of at most {MAX_FORWARD} different header names")
    carries = (header.partition(":")[0] if header else "authorization").lower()
    for h in value:
        if reserved(h) or h.lower() in ("authorization", carries):
            raise GrantError(f"forward: {h!r} is not a header an agent may send. The broker sets it, it carries the key, "
                             "or it changes how the request is read")
    return tuple(value)


FIELDS = {"description", "upstream", "ca", "secret", "header", "basic", "username", "agents", "forward", "allow_plain_http",
          "rules"}


def check(name: str, d: dict, resolve: Callable[[str], Iterable[str]] = lookup) -> Grant:
    """A grant from its TOML table, or GrantError saying what to fix. `resolve` looks up a host's addresses."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise GrantError("a grant's name is lower-case letters, digits, - and _, at most 63, starting with a letter or digit")
    if not isinstance(d, dict):
        raise GrantError("a grant must be a table")
    if extra := set(d) - FIELDS:
        raise GrantError(f"unknown field(s) {sorted(extra)}")
    for need in ("upstream", "secret", "agents", "rules"):
        if need not in d:
            raise GrantError(f"{need} is missing")
    plain = d.get("allow_plain_http", False)
    if type(plain) is not bool:
        raise GrantError("allow_plain_http must be true or false")
    description = _line(d["description"], "description", 120) if d.get("description") is not None else None
    upstream = _upstream(d["upstream"], plain, resolve)
    ca = d.get("ca")
    if ca is not None and not _line(ca, "ca", 500).startswith("/"):
        raise GrantError("ca must be the full path of a certificate file")
    secret = _line(d["secret"], "secret", 300)
    try:
        scheme_of(secret)
    except SecretError as e:
        raise GrantError(f"secret: {e}") from None
    header, basic, username = _auth(d)
    forward = _forward(d.get("forward"), header)
    agents = d["agents"]
    if (not isinstance(agents, list) or not agents or len(agents) > MAX_AGENTS or len(set(map(str, agents))) != len(agents)
            or not all(isinstance(a, str) and AGENT.fullmatch(a) for a in agents)):
        raise GrantError(f"agents must be a list of one to {MAX_AGENTS} different unix user names")
    rules = d["rules"]
    if not isinstance(rules, list) or not rules or len(rules) > MAX_RULES:
        raise GrantError(f"a grant needs one to {MAX_RULES} rules")
    out = []
    for r in rules:
        if not isinstance(r, dict) or set(r) - {"name", "match", "longest"} or "name" not in r or "match" not in r:
            raise GrantError("each rule has a name, a match list and, if you like, longest")
        rname = _line(r["name"], "a rule's name", 64)
        where = f"rule {rname!r}"
        if rname in {x.name for x in out}:
            raise GrantError(f"two rules are named {rname!r}")
        longest = r.get("longest", "always")
        if longest not in LONGEST:
            raise GrantError(f"{where}: longest is one of {', '.join(LONGEST)}")
        match = r["match"]
        if not isinstance(match, list) or not match or len(match) > MAX_MATCHES or not all(isinstance(m, str) for m in match):
            raise GrantError(f"{where}: match is a list of one to {MAX_MATCHES} lines like \"GET /api/**\"")
        clean = []
        for m in match:
            try:
                method, parts = _pattern(_line(m, "a match line", 200))
            except GrantError as e:
                raise GrantError(f"{where}: {e}") from None
            clean.append(f"{method} /{'/'.join(parts)}")
        out.append(Rule(rname, tuple(clean), longest))
    return Grant(name=name, upstream=upstream, secret=secret, agents=tuple(agents), rules=tuple(out), description=description,
                 ca=ca, header=header, basic=basic, username=username, allow_plain_http=plain, forward=forward)


# --- TOML ---

def parse(text: str, resolve: Callable[[str], Iterable[str]] = lookup) -> list[Grant]:
    """Every grant in a TOML document, checked."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise GrantError(f"not valid TOML: {e}") from None
    if set(doc) != {"apis"} or not isinstance(doc["apis"], dict) or not doc["apis"]:
        raise GrantError("the file must hold [apis.<name>] tables and nothing else")
    out = []
    for name, table in doc["apis"].items():
        try:
            out.append(check(name, table, resolve))
        except GrantError as e:
            raise GrantError(f"apis.{name}: {e}") from None
    return out


def _value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return "[" + ", ".join(_value(x) for x in v) + "]"
    return json.dumps(v, ensure_ascii=False)  # a JSON string is a TOML basic string


def dump(grants: Iterable[Grant]) -> str:
    """The TOML that `parse` reads back to the same grants."""
    blocks = []
    for g in grants:
        d = g.as_dict()
        rules = d.pop("rules")
        lines = [f"[apis.{g.name}]", *(f"{k} = {_value(v)}" for k, v in d.items())]
        for r in rules:
            lines += ["", f"[[apis.{g.name}.rules]]", *(f"{k} = {_value(v)}" for k, v in r.items())]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n" if blocks else ""
