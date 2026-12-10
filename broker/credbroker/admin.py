"""The admin web page: where the owner manages API grants.

Served by the broker itself, on this machine only unless the config says
otherwise. One account, a user name and a password, set by root with
`credbroker admin set-password`. There is no port guard on this page: the
password is the control, so wrong passwords are slowed and then locked out, a
session ends by itself, and every change needs the session's own token.

The pages are plain HTML made here, with no script. Every value put into a page
goes through `page()`, which escapes it. No page, answer or log line carries a
secret's value, and none carries the password or what was typed as one.
"""
from __future__ import annotations

import asyncio
import getpass
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import ssl
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

import h11
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError

from . import config, grants
from .grantchanges import Changes
from .store import Store

log = logging.getLogger("credbroker")

MAX_HEAD = 16 * 1024
MAX_FORM = 256 * 1024
REQUEST_TIMEOUT = 15  # for one whole request to arrive
ANSWER_TIMEOUT = 90  # for a page to be made: testing a connection waits on the API and the key store
MAX_CONNECTIONS = 16
SESSION_IDLE = 30 * 60  # a session not used for this long is over
SESSION_LIFE = 12 * 3600  # and none lasts longer than this
MAX_SESSIONS = 8
MIN_PASSWORD = 12
USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
# After a wrong password the next try waits 1, 2, 4, then 8 seconds. The fifth wrong one in a row
# locks sign-in for a quarter of an hour, for the right password too: otherwise the lock would
# only stop people who were not guessing.
MAX_FAILURES = 5
LOCKOUT = 15 * 60

HEADERS = [
    ("Content-Security-Policy", "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    # same-origin, not no-referrer: with no-referrer a browser sends "Origin: null" with this page's own forms.
    ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"), ("Cross-Origin-Opener-Policy", "same-origin"), ("Cross-Origin-Resource-Policy", "same-origin"),
]

CSS = """
body { font: 16px/1.5 system-ui, sans-serif; margin: 0; color: #1c1e21; background: #f6f7f8; }
header { background: #1c1e21; color: #fff; padding: 12px 24px; display: flex; gap: 24px; align-items: center; }
header a { color: #cfd3d8; text-decoration: none; } header a:hover { color: #fff; }
header strong { margin-right: auto; }
main { max-width: 1100px; margin: 24px auto; padding: 0 24px; }
h1 { font-size: 22px; } table { border-collapse: collapse; width: 100%; background: #fff; }
th, td { text-align: left; padding: 8px 12px; border-bottom: 1px solid #e3e5e8; vertical-align: top; }
th { font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: #5b6169; }
form.card { background: #fff; padding: 24px; max-width: 360px; margin: 64px auto; border: 1px solid #e3e5e8; border-radius: 8px; }
label { display: block; margin: 12px 0 4px; font-weight: 600; }
input[type=text], input[type=password] { width: 100%; box-sizing: border-box; padding: 8px; font: inherit; border: 1px solid #b9bec5; border-radius: 4px; }
button { font: inherit; padding: 8px 16px; border: 0; border-radius: 4px; background: #1f5fd1; color: #fff; cursor: pointer; }
button.plain { background: none; color: #cfd3d8; padding: 0; }
.error { background: #fdecea; color: #8a1c12; padding: 8px 12px; border-radius: 4px; }
.note { color: #5b6169; } code { background: #eceef0; padding: 1px 4px; border-radius: 3px; }
.ok { background: #e7f5ea; color: #17602a; padding: 8px 12px; border-radius: 4px; }
fieldset { border: 1px solid #e3e5e8; border-radius: 8px; background: #fff; margin: 16px 0; padding: 8px 24px 20px; }
legend { font-weight: 700; padding: 0 8px; } fieldset label.pick { font-weight: 400; margin: 4px 0; }
textarea, select { width: 100%; box-sizing: border-box; padding: 8px; font: 14px/1.4 ui-monospace, monospace; border: 1px solid #b9bec5; border-radius: 4px; }
input#name { text-transform: lowercase; } select { width: auto; font: inherit; } .rule { border-top: 1px solid #e3e5e8; margin-top: 12px; }
button.quiet { background: #fff; color: #1f5fd1; border: 1px solid #1f5fd1; } button.danger { background: #b3261e; }
button.link { background: none; color: #1f5fd1; padding: 0; text-align: left; }
ul.spec li { border-top: 1px solid #e3e5e8; padding: 8px 0; } ul.spec label { display: inline; margin: 0 12px 0 8px; font-weight: normal; }
ul.spec ul li { border: 0; padding: 2px 0; } details summary { color: #5b6169; cursor: pointer; padding: 4px 0; } .warn { color: #8a5a00; font-size: 13px; }
.actions { display: flex; gap: 12px; flex-wrap: wrap; margin: 16px 0; } ul.plain { list-style: none; padding: 0; }
pre { white-space: pre-wrap; background: #fff; border: 1px solid #e3e5e8; padding: 8px 12px; overflow-x: auto; font-size: 13px; margin: 4px 0; }
td.mono { font: 13px/1.4 ui-monospace, monospace; word-break: break-all; }
/* A phone: nothing is wider than the screen. The bar wraps, and each row of a table becomes a block
   with its column's name over each value. There is no script, so this is all done here. */
@media (max-width: 700px) {
  td, pre, code, p, li, label, legend, h1 { overflow-wrap: anywhere; }
  header { flex-wrap: wrap; gap: 4px 20px; padding: 12px 16px; } header strong { width: 100%; margin: 0; }
  header a, button.plain { padding: 10px 0; } main { margin: 16px auto; padding: 0 16px; }
  table, tbody, tr, td { display: block; } th { display: none; } table { background: none; }
  tr { background: #fff; border: 1px solid #e3e5e8; border-radius: 8px; margin: 12px 0; padding: 4px 0; }
  tr:first-child { display: none; } td { border: 0; padding: 6px 12px; } td:empty { display: none; }
  td[data-label]::before { content: attr(data-label); display: block; font-size: 12px; text-transform: uppercase;
                           letter-spacing: .04em; color: #5b6169; }
  fieldset { padding: 8px 14px 16px; } form.card { margin: 24px auto; padding: 20px; }
  button { min-height: 44px; } button.plain, button.link { min-height: 0; } button.link { padding: 10px 0; }
  input[type=text], input[type=password], textarea, select { font-size: 16px; } select { max-width: 100%; min-height: 44px; }
  ul.spec label { display: inline-block; padding: 8px 0; }
  fieldset label.pick { padding: 8px 0; } .actions button { flex: 1 1 auto; }
}
"""
# A browser keeps the stylesheet for an hour. The address changes with the styles, so a new release is seen at once.
STYLE = "/style.css?v=" + hashlib.sha256(CSS.encode()).hexdigest()[:12]


class Safe(str):
    """HTML that is already escaped. Only `page()` and the constants in this file make one."""


def page(template: str, **values) -> Safe:
    """`template` with each value put in escaped, unless it is itself the result of page()."""
    return Safe(template.format(**{k: v if isinstance(v, Safe) else html.escape(str(v), quote=True) for k, v in values.items()}))


def table(heads, body) -> Safe:
    """A table: `heads` names the columns and `body` is each row's cells. Every cell carries its
    column's name, which is what a narrow screen shows over it (see CSS)."""
    return page("<table><tr>{heads}</tr>{body}</table>", heads=rows(page("<th>{h}</th>", h=h) for h in heads), body=rows(
        page("<tr>{cells}</tr>", cells=rows(page('<td data-label="{h}">{c}</td>', h=h, c=c) if h else page("<td>{c}</td>", c=c)
                                            for h, c in zip(heads, cells, strict=True))) for cells in body))


def rows(items) -> Safe:
    return Safe("".join(i if isinstance(i, Safe) else html.escape(str(i), quote=True) for i in items))


class Form:
    """What a form or a query sent: names may repeat (a tick box for each agent)."""

    def __init__(self, pairs=()):
        self.pairs = [(k, v) for k, v in pairs]

    def one(self, name: str, default: str = "") -> str:
        return next((v for k, v in self.pairs if k == name), default)

    def all(self, name: str) -> list[str]:
        return [v for k, v in self.pairs if k == name]

    def but(self, **changed: str) -> Form:
        return Form([(k, v) for k, v in self.pairs if k not in changed] + list(changed.items()))


# --- the account ---

def set_password(username: str, password: str, path: str | None = None) -> None:
    """Write the account. Only the hash is kept. The file is for root and the broker's group to read."""
    path = path or config.ADMIN_FILE
    if not USERNAME.fullmatch(username):
        raise ValueError("the user name is 1 to 32 of a-z, 0-9, dot, dash and underscore, starting with a letter or a number")
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"the password must be at least {MIN_PASSWORD} characters")
    if password.strip() != password or any(ord(c) < 32 or ord(c) == 127 for c in password):
        raise ValueError("the password cannot start or end with a space, or hold a control character")
    where = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=where, prefix=".admin-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"username": username, "hash": PasswordHasher().hash(password)}, f)
        os.chmod(tmp, 0o640)
        if os.geteuid() == 0:
            os.chown(tmp, 0, os.stat(where).st_gid)  # the directory is root's, with the broker's group
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def read_account(path: str | None = None) -> tuple[str, str] | None:
    """The user name and the hash, or None when no account is set or the file cannot be trusted."""
    path = path or config.ADMIN_FILE
    if not os.path.exists(path):
        return None
    if why := grants.untrusted_file(path, {os.geteuid()}):
        log.error("admin page: %s is not used: %s", path, why)
        return None
    try:
        with open(path) as f:
            d = json.load(f)
        if isinstance(d, dict) and USERNAME.fullmatch(d.get("username", "")) and isinstance(d.get("hash"), str):
            return d["username"], d["hash"]
    except (OSError, ValueError, TypeError):
        pass
    log.error("admin page: %s is not an account file. Run: credbroker admin set-password", path)
    return None


def cli(argv: list[str], stdin=None, ask=getpass.getpass) -> str:
    """`credbroker admin set-password [user name]`. Returns the line to print; raises ValueError."""
    stdin = stdin or sys.stdin
    match argv:
        case ["set-password"]:
            username = "admin"
        case ["set-password", username]:
            pass
        case _:
            raise ValueError("usage: credbroker admin set-password [user name]      (root)")
    if stdin.isatty():
        password = ask("New password for the admin page: ")
        if ask("Again: ") != password:
            raise ValueError("the two did not match. Nothing was changed")
    else:
        password = stdin.readline().rstrip("\n")
    try:
        set_password(username, password)
    except PermissionError:
        raise ValueError(f"cannot write {config.ADMIN_FILE}. Run this as root") from None
    return f"admin page: the password for {username} is set. Anyone signed in to the page has been signed out"


class Throttle:
    """How long the next try at the password must wait."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock, self._failures, self._until = clock, 0, 0.0

    def wait(self) -> float:
        return max(0.0, self._until - self._clock())

    def failed(self) -> bool:
        """Count a wrong password. True when that one locked sign-in."""
        self._failures += 1
        if self._failures >= MAX_FAILURES:
            self._failures, self._until = 0, self._clock() + LOCKOUT
            return True
        self._until = self._clock() + 2 ** (self._failures - 1)
        return False

    def passed(self) -> None:
        self._failures, self._until = 0, 0.0


@dataclass
class Session:
    username: str
    csrf: str
    started: float
    used: float
    account: tuple[str, str] = ("", "")  # the user name and hash it signed in against


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    headers: dict[str, str]
    form: Form
    session: Session | None = None


class Answer:
    def __init__(self, status: int, body: Safe | str, kind: str = "text/html; charset=utf-8", headers: tuple = ()):
        self.status, self.body, self.kind, self.headers = status, body.encode(), kind, list(headers)


def see(where: str, *headers) -> Answer:
    return Answer(303, "", headers=(("Location", where), *headers))


def plain(status: int, text: str) -> Answer:
    return Answer(status, text + "\n", "text/plain; charset=utf-8")


class Admin:
    def __init__(self, store: Store, settings: config.AdminPage, keys=None, agents: tuple[str, ...] = (),
                 clock: Callable[[], float] = time.monotonic, account: Callable[[], tuple[str, str] | None] = read_account,
                 changes: Changes | None = None):
        self.store, self.settings, self._clock, self._account = store, settings, clock, account
        self.secrets, self.agents = keys, tuple(agents)  # `keys` is the stores.Secrets the proxy uses
        # Every change to a grant is made through this: it tells the phone, or asks it first.
        self.changes = changes or Changes(store, forget=keys.forget if keys else None)
        self.throttle = Throttle(clock)
        self._sessions: dict[str, Session] = {}
        self._hasher = PasswordHasher()
        # A hash of nothing anyone knows, checked when the user name is wrong so that it takes as long.
        self._decoy = self._hasher.hash(secrets.token_hex(16))
        self._checking = asyncio.Lock()  # one password check at a time: each takes memory and a tenth of a second
        self._open = 0
        self.secure = bool(settings.tls_cert or settings.origin)
        self.cookie = "__Host-vouch-admin" if self.secure else "vouch-admin"
        host, port = settings.address
        # The page answers only when asked for by its own address. A web page elsewhere that points a
        # name of its own at this machine does not get to read what the admin page says.
        literal = f"[{host}]" if ":" in host else host
        self._hosts = {f"{literal}:{port}", f"localhost:{port}"} if not settings.origin else {urlsplit(settings.origin).netloc}
        self._origins = {f"{'https' if self.secure else 'http'}://{h}" for h in self._hosts}
        from .adminpages import Pages
        self.pages = Pages(self)
        self.routes = {("GET", "/login"): self.login_form, ("POST", "/login"): self.login, ("POST", "/logout"): self.logout,
                       **self.pages.routes}
        self.open_routes = {("GET", "/login"), ("POST", "/login")}

    # --- sessions ---

    def _session(self, headers: dict[str, str]) -> Session | None:
        token = next((v for k, _, v in (c.strip().partition("=") for c in headers.get("cookie", "").split(";")) if k == self.cookie), "")
        s = self._sessions.get(hashlib.sha256(token.encode()).hexdigest()) if token else None
        now = self._clock()
        # A new password, or a new user name, ends every session made with the old one.
        if s and (now - s.used >= SESSION_IDLE or now - s.started >= SESSION_LIFE or self._account() != s.account):
            self._drop(s)
            return None
        if s:
            s.used = now
        return s

    def _drop(self, session: Session) -> None:
        for key in [k for k, v in self._sessions.items() if v is session]:
            del self._sessions[key]

    def _set_cookie(self, value: str, gone: bool = False) -> tuple[str, str]:
        return ("Set-Cookie", f"{self.cookie}={value}; Path=/; HttpOnly; SameSite=Strict" + ("; Secure" if self.secure else "")
                + ("; Max-Age=0" if gone else ""))

    # --- pages ---

    def frame(self, title: str, body: Safe, session: Session | None) -> Safe:
        bar = page('<a href="/">Grants</a><a href="/approvals">Approvals</a><a href="/log">Requests</a><a href="/history">Changes</a>'
                   '<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}">'
                   '<button class="plain">Sign out {user}</button></form>', csrf=session.csrf, user=session.username) if session else Safe("")
        return page('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
                    'initial-scale=1"><title>{title} · Vouch broker</title><link rel="stylesheet" href="{css}"></head><body>'
                    '<header><strong>Vouch broker</strong>{bar}</header><main>{body}</main></body></html>', title=title, bar=bar, body=body, css=STYLE)

    async def login_form(self, req: Request, error: str = "", status: int = 200) -> Answer:
        if req.session:
            return see("/")
        if self._account() is None:
            body = page('<form class="card"><h1>No account yet</h1><p>Set the admin page\'s password on this machine, as root:</p>'
                        '<p><code>credbroker admin set-password</code></p></form>')
            return Answer(200, self.frame("Sign in", body, None))
        # Sent back with the form and in a cookie: a sign-in must come from this page.
        token = secrets.token_urlsafe(24)
        body = page('<form class="card" method="post" action="/login"><h1>Sign in</h1>{error}<input type="hidden" name="csrf" value="{token}">'
                    '<label for="u">User name</label><input type="text" id="u" name="username" autocomplete="username" required autofocus>'
                    '<label for="p">Password</label><input type="password" id="p" name="password" autocomplete="current-password" required>'
                    '<p><button>Sign in</button></p></form>',
                    error=page('<p class="error">{e}</p>', e=error) if error else Safe(""), token=token)
        return Answer(status, self.frame("Sign in", body, None), headers=(self._set_cookie_named("vouch-admin-form", token),))

    def _set_cookie_named(self, name: str, value: str) -> tuple[str, str]:
        return ("Set-Cookie", f"{name}={value}; Path=/login; HttpOnly; SameSite=Strict; Max-Age=900" + ("; Secure" if self.secure else ""))

    async def login(self, req: Request) -> Answer:
        sent = next((v for k, _, v in (c.strip().partition("=") for c in req.headers.get("cookie", "").split(";")) if k == "vouch-admin-form"), "")
        if not sent or not hmac.compare_digest(sent.encode(), req.form.one("csrf").encode()):
            return await self.login_form(req, "That form was out of date. Try again.", 403)
        if (wait := self.throttle.wait()) > 0:
            log.warning("admin page: a sign-in was refused: too soon after a wrong password")
            return await self.login_form(req, f"Too many wrong passwords. Wait {_span(wait)}, then try again.", 429)
        account = self._account()
        username, password = req.form.one("username"), req.form.one("password")
        async with self._checking:
            ok = await asyncio.to_thread(self._right, account, username, password)
        if not ok:
            if self.throttle.failed():
                log.warning("admin page: %d wrong passwords in a row: sign-in is locked for %d minutes", MAX_FAILURES, LOCKOUT // 60)
            else:
                log.warning("admin page: a sign-in failed")
            return await self.login_form(req, "Wrong user name or password.", 401)
        self.throttle.passed()
        now, token = self._clock(), secrets.token_urlsafe(32)
        for key in sorted(self._sessions, key=lambda k: self._sessions[k].used)[:max(0, len(self._sessions) - MAX_SESSIONS + 1)]:
            del self._sessions[key]
        self._sessions[hashlib.sha256(token.encode()).hexdigest()] = Session(account[0], secrets.token_urlsafe(24), now, now, account)
        log.info("admin page: %s signed in", account[0])
        return see("/", self._set_cookie(token))

    def _right(self, account: tuple[str, str] | None, username: str, password: str) -> bool:
        known = account is not None and hmac.compare_digest(account[0].encode(), username.encode())
        try:
            self._hasher.verify(account[1] if known else self._decoy, password)
            return known
        except (Argon2Error, InvalidHashError):
            return False

    async def logout(self, req: Request) -> Answer:
        self._drop(req.session)
        log.info("admin page: %s signed out", req.session.username)
        return see("/login", self._set_cookie("", gone=True))

    # --- HTTP ---

    async def respond(self, method: str, target: str, headers: dict[str, str], body: bytes) -> Answer:
        """One request to one answer. Everything that decides who may do what is here."""
        if headers.get("host", "").lower() not in self._hosts:
            return plain(421, "This is not the address the admin page is served at.")
        path, _, query = target.partition("?")
        if (method, path) == ("GET", "/style.css"):
            return Answer(200, CSS, "text/css; charset=utf-8", headers=(("Cache-Control", "max-age=3600"),))
        handler = self.routes.get((method, path))
        if handler is None:
            return plain(405 if any(p == path for _, p in self.routes) else 404, "Not found.")
        session = self._session(headers)
        try:
            form = Form(parse_qsl(query, keep_blank_values=True, max_num_fields=50))
        except ValueError:
            return plain(400, "Not a query.")
        if method == "POST":
            # A change comes from one of this page's own forms: the browser says where from, and the form
            # carries the session's token. Either one missing or wrong, and nothing is changed.
            if headers.get("origin", "null") not in self._origins or headers.get("sec-fetch-site", "same-origin") != "same-origin":
                return plain(403, "That request did not come from the admin page.")
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
                return plain(415, "Not a form.")
            try:
                form = Form(parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=bool(body), max_num_fields=2000))
            except ValueError:
                return plain(400, "Not a form.")
        if (method, path) not in self.open_routes:
            if session is None:
                return see("/login") if method == "GET" else plain(403, "Sign in first.")
            if method == "POST" and not hmac.compare_digest(session.csrf.encode(), form.one("csrf").encode()):
                log.warning("admin page: a change without the session's token was refused")
                return plain(403, "That form was out of date. Go back, reload the page and try again.")
        return await handler(Request(method, path, headers, form, session))

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._open >= MAX_CONNECTIONS:
            writer.close()
            return
        self._open += 1
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEAD)
        try:
            got = await asyncio.wait_for(self._read(conn, reader), REQUEST_TIMEOUT)
            if got is not None:
                request, body = got
                if isinstance(request, Answer):
                    answer = request
                else:
                    answer = await asyncio.wait_for(self._answer(request, body), ANSWER_TIMEOUT)
                out = [("Content-Type", answer.kind), *[h for h in HEADERS if h[0] not in {k for k, _ in answer.headers}], *answer.headers,
                       ("Content-Length", str(len(answer.body))), ("Connection", "close")]
                writer.write(conn.send(h11.Response(status_code=answer.status, headers=out)))
                writer.write(conn.send(h11.Data(data=answer.body)))
                writer.write(conn.send(h11.EndOfMessage()))
                await asyncio.wait_for(writer.drain(), REQUEST_TIMEOUT)
        except (ConnectionError, TimeoutError, OSError, h11.ProtocolError, ssl.SSLError):
            writer.transport.abort()
        except Exception as e:  # noqa: BLE001 - never a traceback to the browser, and never what went wrong inside
            log.error("admin page: internal error: %s", type(e).__name__)
            writer.transport.abort()
        finally:
            self._open -= 1
            writer.close()

    async def _read(self, conn: h11.Connection, reader: asyncio.StreamReader):
        """A whole request and its body, or an Answer that refuses it, or None if it never arrived."""
        request, body = None, bytearray()
        while True:
            try:
                event = conn.next_event()
            except h11.RemoteProtocolError:
                return plain(400, "Not an HTTP request."), b""
            if event is h11.NEED_DATA:
                data = await reader.read(65536)
                conn.receive_data(data)
            elif isinstance(event, h11.Request):
                request = event
            elif isinstance(event, h11.Data):
                body += event.data
                if len(body) > MAX_FORM:
                    return plain(413, "Too large."), b""
            elif isinstance(event, h11.EndOfMessage):
                return request, bytes(body)
            else:
                return None  # closed before a whole request arrived

    async def _answer(self, request: h11.Request, body: bytes) -> Answer:
        method = request.method.decode("ascii")
        if method not in ("GET", "POST"):  # HEAD too: nothing here needs it, and its answer has no body to get wrong
            return plain(405, "Not found.")
        headers: dict[str, str] = {}
        for k, v in request.headers:
            name = k.decode("ascii")
            if name in headers and name in ("host", "cookie", "origin", "content-type", "sec-fetch-site"):
                return plain(400, "A header was sent twice.")
            headers[name] = v.decode("latin-1")
        return await self.respond(method, request.target.decode("ascii", "replace"), headers, body)

    async def serve(self) -> asyncio.AbstractServer:
        context = None
        if self.settings.tls_cert:
            context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(self.settings.tls_cert, self.settings.tls_key)
        host, port = self.settings.address
        return await asyncio.start_server(self.handle, host, port, ssl=context, limit=MAX_HEAD)


def _span(seconds: float) -> str:
    n, unit = (math.ceil(seconds / 60), "minute") if seconds > 60 else (math.ceil(seconds), "second")
    return f"{n} {unit}{'s' * (n != 1)}"
