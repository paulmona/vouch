"""Reading an API's own description (OpenAPI 3.x or Swagger 2.0) to offer its calls as a grant's rules.

A spec is text someone else wrote. It is read for five things and nothing else:
the path prefix, and each operation's method, path, tags and summary. No `$ref`
that leaves the document is followed, nothing in it is fetched, and nothing in
it decides anything: it only fills in rule rows the owner could have typed,
which are then checked and saved like any others (grants.check).

The owner ticks whole groups (a tag, or a first part of the path), reads and
writes apart. A group's calls are written as `GET /api/v3/movie/**` where that
takes in no operation the spec lists outside what was ticked. It does take in
whatever the API serves under that path and the spec does not mention.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import ssl
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import grants, net
from .approval import _BLANK, _HIDDEN
from .grants import MAX_MATCHES, MAX_RULES, METHODS, GrantError, PathError, _fits, _pattern, segments
from .proxy import _Connection

MAX_BYTES = 20 * 2**20   # GitHub's is about 12 MB
MAX_OPERATIONS = 5000
MAX_TEXT = 120           # of a summary or a group's name, as shown
READS = ("GET", "HEAD")
FETCH_TIMEOUT = 20       # for one address, start to finish
FIND_TIMEOUT = 30        # for looking in all the usual places
MAX_REDIRECTS = 3
# Where an API usually serves its own description, tried in this order under the grant's address.
USUAL = ("/openapi.json", "/swagger.json", "/swagger/v1/swagger.json", "/v3/api-docs", "/v2/api-docs", "/api-docs",
         "/docs/openapi.json", "/api/openapi.json", "/api/swagger.json", "/api/docs/openapi.json", "/.well-known/openapi.json")
# A hint and no more: words that suggest an operation returns or changes a credential.
SENSITIVE = re.compile(r"(?i)(?<![a-z])(config|settings?|keys?|apikeys?|tokens?|passwords?|secrets?|credentials?|users?|auth\w*|"
                       r"oauth\w*|login|sessions?|webhooks?|notifications?|backups?|admin\w*)(?![a-z])")


class SpecError(ValueError):
    """Why a document cannot be used. Safe to show."""


@dataclass(frozen=True)
class Operation:
    method: str
    path: str        # as the spec has it, with the prefix: /api/v3/movie/{id}
    call: str        # as a rule has it: "GET /api/v3/movie/*"
    tags: tuple[str, ...]
    summary: str
    sensitive: bool

    @property
    def read(self) -> bool:
        return self.method in READS


@dataclass(frozen=True)
class Spec:
    title: str
    kind: str                      # "OpenAPI 3.0.1" | "Swagger 2.0"
    prefix: str                    # "" or "/api/v3"
    operations: tuple[Operation, ...]
    skipped: tuple[str, ...]       # "GET /a b: ..." for what a rule cannot express, shortened


def _text(value, most: int = MAX_TEXT) -> str:
    """One line of visible text, or "": a spec's words go on a page and, as a rule's name, to the phone."""
    if not isinstance(value, str):
        return ""
    value = " ".join("".join(" " if unicodedata.category(c) in _HIDDEN or c in _BLANK else c for c in value).split())
    return value if len(value) <= most else value[:most - 1].rstrip() + "…"


def load(data: bytes | str) -> dict:
    """The document as a dict. JSON only."""
    if len(data) > MAX_BYTES:
        raise SpecError(f"the document is larger than {MAX_BYTES // 2**20} MB")
    try:
        doc = json.loads(data)
    except RecursionError:
        raise SpecError("the document is nested too deeply") from None
    except (ValueError, UnicodeDecodeError):
        raise SpecError("the document is not JSON. A YAML spec needs converting to JSON first") from None
    if not isinstance(doc, dict):
        raise SpecError("the document is not an OpenAPI or Swagger description")
    return doc


def _prefix(doc: dict) -> str:
    if "swagger" in doc:
        raw = doc.get("basePath")
    else:
        servers = doc.get("servers")
        first = servers[0] if isinstance(servers, list) and servers and isinstance(servers[0], dict) else {}
        raw = first.get("url")
        if isinstance(raw, str) and "{" not in raw:
            try:
                raw = urlsplit(raw).path
            except ValueError:
                raw = ""
        else:
            raw = ""   # a server address with variables in it says nothing fixed about the path
    if not isinstance(raw, str) or not raw.startswith("/"):
        return ""
    return raw.rstrip("/")


def _call(method: str, path: str) -> str:
    """The rule line for one operation, or GrantError. A part with a parameter in it is `*`, whole."""
    parts = ["*" if "{" in p or "}" in p else p for p in path.split("/")]
    call = f"{method} {'/'.join(parts)}"
    _pattern(call)
    return call


def read(doc: dict) -> Spec:
    version = doc.get("openapi") if "openapi" in doc else doc.get("swagger")
    if not isinstance(version, str) or not (("openapi" in doc and version.startswith("3.")) or ("swagger" in doc and version == "2.0")):
        raise SpecError("the document is not OpenAPI 3 or Swagger 2.0: it has no `openapi` or `swagger` version this page reads")
    kind = f"{'OpenAPI' if 'openapi' in doc else 'Swagger'} {_text(version, 12)}"
    paths = doc.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise SpecError("the document lists no paths")
    prefix = _prefix(doc)
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    found: dict[str, Operation] = {}
    skipped: list[str] = []
    for path, item in paths.items():
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(item, dict):
            continue   # an extension (x-...), or a $ref to another file: not followed
        for name, op in item.items():
            method = name.upper() if isinstance(name, str) else ""
            if method not in METHODS or not isinstance(op, dict):
                continue
            if len(found) >= MAX_OPERATIONS:
                raise SpecError(f"the document has more than {MAX_OPERATIONS} operations")
            whole = prefix + path
            try:
                call = _call(method, whole)
            except GrantError:
                skipped.append(_text(f"{method} {whole}", 100))
                continue
            tags = tuple(t for t in (_text(t, 40) for t in op.get("tags", ()) if isinstance(op.get("tags"), list)) if t)
            summary = _text(op.get("summary")) or _text(op.get("operationId")) or _text(op.get("description"))
            hint = bool(SENSITIVE.search(" ".join((whole.replace("/", " ").replace("_", " ").replace("-", " "), *tags, summary))))
            found.setdefault(call, Operation(method, _text(whole, 200), call, tags, summary, hint))
    if not found:
        raise SpecError("the document has no operation this page can offer")
    ops = sorted(found.values(), key=lambda o: (o.path, METHODS.index(o.method)))
    return Spec(_text(info.get("title")) or "API", kind, prefix, tuple(ops), tuple(skipped[:50]))


def groups(spec: Spec, by: str = "tag") -> dict[str, list[Operation]]:
    """The parents the operations are shown under, by name. By tag: an operation's first tag. By path,
    and for an operation with no tag: the start of its path, taken as deep as it must be for no
    one group to hold most of the API (so /api/v3/movie, not /api)."""
    def fixed(op: Operation) -> list[str]:
        parts = op.path.split("/")[1:]
        return parts[:next((i for i, p in enumerate(parts) if "{" in p or "}" in p), len(parts))]

    def split(ops: list[Operation], depth: int) -> dict[str, list[Operation]]:
        out: dict[str, list[Operation]] = {}
        for op in ops:
            out.setdefault("/" + "/".join(fixed(op)[:depth]), []).append(op)
        done: dict[str, list[Operation]] = {}
        for name, mine in out.items():
            deeper = split(mine, depth + 1) if len(mine) > max(1, len(spec.operations) // 2) and depth < 8 else {}
            done.update(deeper if len(deeper) > 1 else {name: mine})
        return done

    by_path = {o.call: name for name, mine in split(list(spec.operations), 1).items() for o in mine}
    out: dict[str, list[Operation]] = {}
    for op in spec.operations:
        out.setdefault(op.tags[0] if by == "tag" and op.tags else by_path[op.call], []).append(op)
    return dict(sorted(out.items(), key=lambda kv: kv[0].lower()))


def _root(op: Operation) -> str:
    """The path up to its first parameter: /api/v3/movie for /api/v3/movie/{id}/files."""
    parts = op.path.split("/")
    cut = next((i for i, p in enumerate(parts) if "{" in p or "}" in p), len(parts))
    return "/".join(parts[:cut])


def _calls(mine: list[Operation], spec: Spec, allowed: set[str]) -> list[str]:
    """The fewest rule lines that allow `mine`. Everything under a path is allowed with one `/**`
    line when that takes in no operation of the spec outside `allowed`, and when the path has a
    fixed part of its own after the prefix (never `GET /**`). Otherwise each call is written out."""
    out: set[str] = set()
    floor = spec.prefix.count("/") + 1
    for method in METHODS:
        ops = [o for o in mine if o.method == method]
        roots = {_root(o) for o in ops}
        for root in sorted(roots):
            if any(root.startswith(r + "/") for r in roots):
                continue  # under a shorter one, which speaks for it
            under = [o for o in ops if o.path == root or o.path.startswith(root + "/")]
            taken = {o.call for o in spec.operations if o.method == method and (o.path == root or o.path.startswith(root + "/"))}
            wide = f"{method} {root}/**"
            if len(under) > 1 and root.count("/") >= floor and taken <= allowed and _fits_rule(wide):
                out.add(wide)
            else:
                out |= {o.call for o in under}
    return sorted(out)


def _fits_rule(line: str) -> bool:
    try:
        _pattern(line)
    except GrantError:
        return False
    return True


def rules_for(spec: Spec, chosen: set[tuple[str, str]], by: str = "tag", read_longest: str = "always") -> list[dict]:
    """Rules for the chosen (group, "read" | "write") pairs: one rule for a group's reads and one
    for its writes, each asked about every time unless the owner changes that. Raises SpecError
    if that is more than a grant holds, or nothing was chosen."""
    picked = {(g, kind): [o for o in ops if o.read == (kind == "read")]
              for g, ops in groups(spec, by).items() for kind in ("read", "write") if (g, kind) in chosen}
    picked = {k: v for k, v in picked.items() if v}
    if not picked:
        raise SpecError("nothing was ticked")
    allowed = {o.call for ops in picked.values() for o in ops}
    out: list[dict] = []
    for (group, kind), ops in picked.items():
        calls = _calls(ops, spec, allowed)
        chunks = [calls[i:i + MAX_MATCHES] for i in range(0, len(calls), MAX_MATCHES)]
        for n, chunk in enumerate(chunks, 1):
            name = f"{group}: {kind}" + (f" {n}" if len(chunks) > 1 else "")
            out.append({"name": _text(name, 64), "match": chunk, "longest": read_longest if kind == "read" else "once"})
    if len(out) > MAX_RULES:
        raise SpecError(f"that is {len(out)} rules, and a grant holds {MAX_RULES}. Untick some, or make a second grant for part of the API")
    names = [r["name"] for r in out]
    if len(set(names)) != len(names):
        raise SpecError("two groups would make rules of the same name. Group the other way, or name the rules by hand")
    return out


def covered(spec: Spec, matches: Iterable[str]) -> set[str]:
    """The calls of the spec's operations that these rule lines allow, taking any value for a path parameter."""
    patterns = []
    for line in matches:
        try:
            patterns.append(_pattern(line))
        except GrantError:
            continue
    out = set()
    for op in spec.operations:
        try:
            path = segments("/".join("0" if "{" in p or "}" in p else p for p in op.path.split("/")))
        except PathError:
            continue
        if any(method == op.method and _fits(parts, path) for method, parts in patterns):
            out.add(op.call)
    return out


# --- fetching one ---
#
# The broker asks an address someone typed. So: only when a signed-in owner asks, never with a
# key, a cookie or any header of the grant's, never to another host than the one typed, and only
# what parses as a spec is ever shown. A page that could be made to show any answer would be a
# way to read whatever the broker's machine can reach.

def _address(url: str, resolve: Callable[[str], Iterable[str]]) -> tuple[str, str, int, str, list[str]]:
    """(scheme, host, port, path and query, addresses) of an address that may be fetched, or SpecError."""
    if not isinstance(url, str) or not re.fullmatch(r"[\x21-\x7e]{1,2000}", url):
        raise SpecError("the address must be plain ASCII with no spaces")
    try:
        u = urlsplit(url)
        host, port = u.hostname, u.port
    except ValueError:
        raise SpecError("that is not an address") from None
    if u.scheme not in ("http", "https") or not host:
        raise SpecError("the address must start with https://")
    if u.username is not None or u.password is not None:
        raise SpecError("the address must not hold a user name or password")
    try:
        addresses = [host] if net.is_ip(host) else sorted(resolve(host))
    except OSError:
        addresses = []
    if not addresses:
        raise SpecError(f"no address was found for {host}")
    for a in addresses:
        ip = ipaddress.ip_address(a)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
            raise SpecError("that address is not one the broker will ask")  # 169.254.169.254 is a cloud's metadata service
    if u.scheme == "http" and not net.private(host, lambda _: addresses):
        raise SpecError("plain http:// is only fetched from a private or loopback address")
    return u.scheme, host, port or (443 if u.scheme == "https" else 80), (u.path or "/") + (f"?{u.query}" if u.query else ""), addresses


def fetch(url: str, resolve: Callable[[str], Iterable[str]] = net.lookup, ca: str | None = None, timeout: float = FETCH_TIMEOUT) -> bytes:
    """The bytes at an address, for load(). Sends nothing but the request itself. SpecError says why not."""
    end = time.monotonic() + timeout
    first = None
    for _ in range(MAX_REDIRECTS + 1):
        scheme, host, port, target, addresses = _address(url, resolve)
        if first is None:
            first = (scheme, host, port)
        elif (scheme, host, port) != first:
            raise SpecError("the address sends the broker on to another host, which it does not follow. Give the final address")
        context = None
        if scheme == "https":
            if ca and (why := grants.untrusted_file(ca, {os.geteuid()})):
                raise SpecError(f"the ca file cannot be trusted: {why}")
            try:
                context = ssl.create_default_context(cafile=ca)
            except (OSError, ssl.SSLError):
                raise SpecError("the ca file is not a certificate file that can be read") from None
        conn = _Connection(host, port, addresses, context, end)
        timer = threading.Timer(max(0.0, end - time.monotonic()), conn.cut)
        timer.daemon = True
        timer.start()
        try:
            conn.request("GET", target, headers={"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": "credbroker"})
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
                where = r.getheader("Location")
                url = where if "://" in where else f"{scheme}://{urlsplit(url).netloc}{where if where.startswith('/') else '/' + where}"
                continue
            if r.status != 200:
                raise SpecError(f"the address answered {r.status}" + (", so it may need a key: this page never sends one" if r.status in (401, 403) else ""))
            body = r.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise SpecError(f"the answer is larger than {MAX_BYTES // 2**20} MB")
            return body
        except SpecError:
            raise
        except ssl.SSLCertVerificationError as e:
            raise SpecError(f"the certificate was not accepted: {e.verify_message}") from None
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise SpecError("the address took too long to answer" if conn.late or isinstance(e, TimeoutError)
                            else f"the address could not be read ({type(e).__name__})") from None
        finally:
            timer.cancel()
            conn.close()
    raise SpecError("the address redirects too many times")


def find(upstream: str, resolve: Callable[[str], Iterable[str]] = net.lookup, ca: str | None = None,
         timeout: float = FIND_TIMEOUT) -> tuple[str, Spec] | None:
    """Look for a spec in the usual places under a grant's address, then at the top of its host.
    The first that reads as one, with where it was found. None when there is none."""
    u = urlsplit(upstream)
    bases = list(dict.fromkeys([upstream.rstrip("/"), f"{u.scheme}://{u.netloc}"]))
    end = time.monotonic() + timeout
    for base in bases:
        for place in USUAL:
            left = end - time.monotonic()
            if left <= 0:
                return None
            try:
                return base + place, read(load(fetch(base + place, resolve, ca, min(left, 5))))
            except SpecError:
                continue
    return None
