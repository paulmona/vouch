"""The admin web page: its account, signing in, and that nothing changes without the session's own token."""
import asyncio
import hashlib
import html
import io
import json
import logging
import os
import re
import socket
import ssl
from types import SimpleNamespace as NS
from urllib.parse import urlencode

import argon2
import pytest
from test_proxy import GRANT, KEY, ME, Env, api, certs, tls_api  # noqa: F401 - api and certs are fixtures

from credbroker import admin, adminpages, config, grants
from credbroker.admin import LOCKOUT, MAX_SESSIONS, SESSION_IDLE, SESSION_LIFE, Admin, Throttle
from credbroker.config import AdminPage, Agent
from credbroker.grants import Grant, Rule
from credbroker.store import Store
from credbroker.stores import Context, Entry, OnePasswordStore, SecretError, Secrets, VaultStore

PASSWORD = "correct horse battery"
ORIGIN = "http://127.0.0.1:8377"


@pytest.fixture(autouse=True)
def quick_hashes(monkeypatch):
    """Argon2 at its real cost takes a quarter of a second a time. The cost is in the hash, so a cheap one checks the same way."""
    monkeypatch.setattr(admin, "PasswordHasher", lambda: argon2.PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))


class FakeKeys:
    def __init__(self):
        self.checks, self.reads, self.forgot, self.fail, self.entries, self.browsed = [], 0, [], {}, [], []

    def shape(self, ref):
        # The real rule, which asks no store for anything. test:// is the proxy tests' store: any reference will do.
        Secrets({"op": OnePasswordStore, "vault": VaultStore, "test": object()}).shape(ref)

    async def check(self, agent, ref):
        self.checks.append((agent, ref))
        if agent in self.fail:
            raise self.fail[agent]

    async def resolve(self, agent, ref):
        self.reads += 1
        return KEY

    async def browse(self, agent, at):
        self.browsed.append((agent, at))
        if isinstance(self.entries, Exception):
            raise self.entries
        return self.entries

    def forget(self, ref=None):
        self.forgot.append(ref)


class Site:
    """An admin page with one account, and a browser's worth of cookies."""

    def __init__(self, tmp_path, store=None, settings=None, keys=None, account=True, agents=("assistant", "research"), changes=None):
        self.now = [1000.0]
        self.file = str(tmp_path / "admin.json")
        if account:
            admin.set_password("paul", PASSWORD, self.file)
        self.store = store or Store(tmp_path / "admin.db")
        self.keys = keys or FakeKeys()
        self.admin = Admin(self.store, settings or AdminPage(), self.keys, agents, clock=lambda: self.now[0],
                           account=lambda: admin.read_account(self.file), changes=changes)
        self.cookies: dict[str, str] = {}
        self.origin = ORIGIN if not (settings and settings.origin) else settings.origin
        self.csrf = ""

    def call(self, method, target, form=None, cookies=None, **headers):
        head = {"host": self.origin.split("//")[1], **{k.replace("_", "-"): v for k, v in headers.items() if v is not None}}
        jar = self.cookies if cookies is None else cookies
        if jar:
            head["cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        body = b""
        if method == "POST":
            head.setdefault("origin", self.origin)
            head.setdefault("content-type", "application/x-www-form-urlencoded")
            body = urlencode(form or [], doseq=True).encode() if not isinstance(form, bytes) else form
        head = {k: v for k, v in head.items() if v != "(none)"}
        a = self.run(self.admin.respond(method, target, head, body))
        for name, value in a.headers:
            if name == "Set-Cookie" and cookies is None:
                k, _, v = value.split(";")[0].partition("=")
                self.cookies.pop(k, None) if "Max-Age=0" in value else self.cookies.__setitem__(k, v)
        a.text = a.body.decode()
        a.where = dict(a.headers).get("Location")
        return a

    run = staticmethod(asyncio.run)  # a test that needs work to go on between requests keeps one loop instead

    def get(self, target, **kw):
        return self.call("GET", target, **kw)

    def post(self, target, form=None, **kw):
        """As one of the page's own forms would send it: with the session's token."""
        form = list(form.items()) if isinstance(form, dict) else list(form or [])
        return self.call("POST", target, [("csrf", self.csrf), *form], **kw)

    def sign_in(self, username="paul", password=PASSWORD):
        page = self.get("/login")
        token = re.search(r'name="csrf" value="([^"]+)"', page.text)
        a = self.call("POST", "/login", {"csrf": token.group(1) if token else "", "username": username, "password": password})
        if a.status == 303:
            self.csrf = re.search(r'name="csrf" value="([^"]+)"', self.get("/").text).group(1)
        return a


@pytest.fixture
def site(tmp_path):
    s = Site(tmp_path)
    assert s.sign_in().status == 303
    return s


FORM = {"name": "movies", "description": "Radarr (movies)", "upstream": "https://radarr.example.com", "secret": "op://Research/Radarr/api key",
        "auth": "bearer", "rules": "read", "agent": "research"}
MOVIES = Grant(name="movies", upstream="https://radarr.example.com", secret="op://Research/Radarr/api key", agents=("research",),
               rules=(Rule("read", ("GET /**", "HEAD /**"), "always"),), description="Radarr (movies)", header="Authorization: Bearer {secret}")


# --- the account ---

def test_only_a_hash_of_the_password_is_kept(tmp_path, monkeypatch):
    monkeypatch.undo()  # the real cost, once
    path = tmp_path / "admin.json"
    admin.set_password("paul", PASSWORD, str(path))
    kept = json.loads(path.read_text())
    assert set(kept) == {"username", "hash"} and kept["username"] == "paul" and kept["hash"].startswith("$argon2id$")
    assert PASSWORD not in path.read_text() and os.stat(path).st_mode & 0o777 == 0o640
    assert admin.read_account(str(path)) == ("paul", kept["hash"])
    assert sorted(os.listdir(tmp_path)) == ["admin.json"]  # nothing half-written is left beside it


@pytest.mark.parametrize("username,password,why", [
    ("paul", "short", "at least 12"), ("paul", " " + PASSWORD, "space"), ("paul", PASSWORD + "\n", "space"), ("paul", "has a\ttab in it", "control"),
    ("Paul", PASSWORD, "user name"), ("", PASSWORD, "user name"), ("a b", PASSWORD, "user name"), ("x" * 33, PASSWORD, "user name"),
    ("../x", PASSWORD, "user name"),
])
def test_a_weak_password_or_an_odd_user_name_is_refused(tmp_path, username, password, why):
    with pytest.raises(ValueError, match=why):
        admin.set_password(username, password, str(tmp_path / "admin.json"))
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("spoil", ["writable", "garbage", "no hash", "odd name", "a list"])
def test_an_account_file_that_cannot_be_trusted_is_no_account(tmp_path, spoil, caplog):
    path = tmp_path / "admin.json"
    admin.set_password("paul", PASSWORD, str(path))
    if spoil == "writable":
        os.chmod(path, 0o666)  # noqa: S103 - the point: anyone could have put their own password in it
    else:
        path.write_text({"garbage": "{", "no hash": '{"username": "paul"}', "odd name": '{"username": "<b>", "hash": "x"}',
                         "a list": "[1]"}[spoil])
    assert admin.read_account(str(path)) is None and "admin page" in caplog.text
    s = Site(tmp_path, account=False)
    assert "credbroker admin set-password" in s.get("/login").text and s.sign_in().status != 303


def test_set_password_from_the_command_line(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_FILE", str(tmp_path / "admin.json"))
    said = admin.cli(["set-password"], stdin=io.StringIO(PASSWORD + "\n"))
    assert "admin" in said and "signed out" in said and PASSWORD not in said and admin.read_account()[0] == "admin"
    tty = NS(isatty=lambda: True)
    typed = iter([PASSWORD, PASSWORD, PASSWORD, "something else entirely"])
    assert "paul" in admin.cli(["set-password", "paul"], stdin=tty, ask=lambda prompt: next(typed))
    before = (tmp_path / "admin.json").read_text()
    with pytest.raises(ValueError, match="did not match"):
        admin.cli(["set-password", "paul"], stdin=tty, ask=lambda prompt: next(typed))
    assert (tmp_path / "admin.json").read_text() == before
    for argv in ([], ["set-password", "a", "b"], ["show"], ["set-password", "--password", PASSWORD]):
        with pytest.raises(ValueError, match="usage"):
            admin.cli(argv, stdin=io.StringIO(PASSWORD))
    with pytest.raises(ValueError, match="at least"):
        admin.cli(["set-password"], stdin=io.StringIO("short\n"))


def test_set_password_says_to_run_as_root_when_it_cannot_write(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_FILE", str(tmp_path / "admin.json"))
    monkeypatch.setattr(admin.tempfile, "mkstemp", lambda **kw: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(ValueError, match="as root"):
        admin.cli(["set-password"], stdin=io.StringIO(PASSWORD))


# --- signing in ---

def test_nothing_is_shown_before_signing_in(tmp_path):
    s = Site(tmp_path)
    gets = [p for m, p in s.admin.routes if m == "GET" and p != "/login"]
    assert len(gets) >= 6
    for path in gets:
        a = s.get(path)
        assert (a.status, a.where, a.text) == (303, "/login", ""), path
    for path in [p for m, p in s.admin.routes if m == "POST" and p != "/login"]:
        assert s.call("POST", path, {"csrf": ""}).status == 403, path


def test_the_right_password_signs_in(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    s = Site(tmp_path)
    a = s.sign_in()
    assert (a.status, a.where) == (303, "/")
    (cookie,) = [v for k, v in a.headers if k == "Set-Cookie"]
    assert cookie.startswith("vouch-admin=") and "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
    assert "Secure" not in cookie  # plain http on this machine: a Secure cookie would never come back
    home = s.get("/")
    assert home.status == 200 and "Sign out paul" in home.text
    assert "paul signed in" in caplog.text and PASSWORD not in caplog.text and s.cookies["vouch-admin"] not in caplog.text
    assert s.get("/login").where == "/"  # already in


@pytest.mark.parametrize("username,password", [("paul", "not the password"), ("root", PASSWORD), ("", ""), ("paul", ""), ("PAUL", PASSWORD),
                                               ("paul", PASSWORD + " "), ("paul", PASSWORD[:-1])])
def test_a_wrong_password_and_a_wrong_user_name_look_the_same(tmp_path, username, password, caplog):
    s = Site(tmp_path)
    a = s.sign_in(username, password)
    assert a.status == 401 and "Wrong user name or password." in a.text and "vouch-admin" not in s.cookies
    assert s.get("/").where == "/login"
    assert not password or password not in a.text + caplog.text  # what was typed is neither shown again nor logged
    assert "a sign-in failed" in caplog.text


def test_the_user_name_is_checked_against_a_hash_too(tmp_path):
    """A wrong user name costs a password check like a right one, or the time taken would say which names exist."""
    s = Site(tmp_path)
    checked = []
    real = s.admin._hasher.verify
    s.admin._hasher = NS(verify=lambda h, p: checked.append(h) or real(h, p))
    s.sign_in("nobody", PASSWORD)
    s.now[0] += 5
    s.sign_in("paul", "wrong wrong wrong")
    assert len(checked) == 2 and checked[0] == s.admin._decoy and checked[1] == admin.read_account(s.file)[1]


def test_sign_in_must_come_from_the_sign_in_form(tmp_path):
    s = Site(tmp_path)
    good = {"username": "paul", "password": PASSWORD}
    assert s.call("POST", "/login", {**good, "csrf": "made-up"}).status == 403          # no cookie to match
    s.get("/login")
    assert s.call("POST", "/login", {**good, "csrf": "made-up"}).status == 403          # a cookie, and another token
    assert s.call("POST", "/login", good).status == 403                                  # no token
    assert s.call("POST", "/login", {**good, "csrf": ""}, cookies={"vouch-admin-form": ""}).status == 403
    token = s.cookies["vouch-admin-form"]
    assert s.call("POST", "/login", {**good, "csrf": token}, origin="http://evil.example").status == 403
    assert "vouch-admin" not in s.cookies
    assert s.call("POST", "/login", {**good, "csrf": token}).status == 303


def test_waits_after_wrong_passwords_then_a_lockout():
    now = [0.0]
    t = Throttle(lambda: now[0])
    waits = []
    for _ in range(4):
        assert t.failed() is False
        waits.append(t.wait())
        now[0] += t.wait()
    assert waits == [1, 2, 4, 8] and t.wait() == 0
    assert t.failed() is True and t.wait() == LOCKOUT == 900
    now[0] += LOCKOUT - 1
    assert t.wait() == 1
    now[0] += 1
    assert t.wait() == 0 and t.failed() is False and t.wait() == 1  # the count starts again
    t.passed()
    assert t.wait() == 0


def test_repeated_wrong_passwords_are_slowed_then_locked_out(tmp_path, caplog):
    s = Site(tmp_path)
    assert s.sign_in("paul", "wrong one here").status == 401
    # Straight away, even the right password is turned back, and it is not checked: a guess costs the wait.
    checked = []
    real = s.admin._hasher.verify
    s.admin._hasher = NS(verify=lambda h, p: checked.append(p) or real(h, p))
    a = s.sign_in()
    assert a.status == 429 and "Wait 1 second," in a.text and checked == [] and "vouch-admin" not in s.cookies
    s.now[0] += 1
    for wait in (2, 4, 8):
        assert s.sign_in("paul", "wrong one here").status == 401
        assert s.sign_in().status == 429
        s.now[0] += wait
    assert s.sign_in("paul", "wrong one here").status == 401  # the fifth in a row
    assert "locked for 15 minutes" in caplog.text
    a = s.sign_in()
    assert a.status == 429 and "Wait 15 minutes" in a.text
    s.now[0] += LOCKOUT - 1
    a = s.sign_in()
    assert a.status == 429 and "Wait 1 second," in a.text and "vouch-admin" not in s.cookies
    assert len(checked) == 4  # only the four wrong ones since the count began were ever checked
    s.now[0] += 1
    assert s.sign_in().status == 303


def test_signing_in_clears_the_count(tmp_path):
    s = Site(tmp_path)
    for _ in range(3):
        s.sign_in("paul", "wrong one here")
        s.now[0] += 10
    assert s.sign_in().status == 303
    s.cookies.clear()
    for _ in range(4):  # four more wrong ones do not make five
        assert s.sign_in("paul", "wrong one here").status == 401
        s.now[0] += 10
    assert s.sign_in().status == 303


# --- sessions ---

def test_a_session_ends_when_it_is_not_used(site):
    site.now[0] += SESSION_IDLE - 1
    assert site.get("/").status == 200  # and using it keeps it
    site.now[0] += SESSION_IDLE - 1
    assert site.get("/").status == 200
    site.now[0] += SESSION_IDLE
    assert site.get("/").where == "/login" and site.admin._sessions == {}
    assert site.post("/grants/save", FORM).status == 403 and site.store.api_grants() == []


def test_no_session_outlasts_its_life_however_busy(site):
    for _ in range(SESSION_LIFE // 600 - 1):
        site.now[0] += 600
        assert site.get("/").status == 200
    site.now[0] += 600
    assert site.get("/").where == "/login"


def test_signing_out_ends_the_session(site, caplog):
    caplog.set_level(logging.INFO)
    old = dict(site.cookies)
    a = site.post("/logout")
    assert (a.status, a.where) == (303, "/login") and "vouch-admin" not in site.cookies and "paul signed out" in caplog.text
    assert site.get("/", cookies=old).where == "/login"  # the cookie itself is dead, not just dropped by this browser
    assert site.post("/grants/save", FORM, cookies=old).status == 403


def test_a_new_password_signs_everyone_out(site):
    admin.set_password("paul", "another password entirely", site.file)
    assert site.get("/").where == "/login" and site.admin._sessions == {}
    assert site.post("/grants/save", FORM).status == 403 and site.store.api_grants() == []
    assert site.sign_in().status == 401
    site.now[0] += 5
    assert site.sign_in(password="another password entirely").status == 303
    os.unlink(site.file)  # and so does taking the account away
    assert site.get("/").where == "/login"


def test_only_a_hash_of_the_session_is_kept_and_a_made_up_cookie_is_nothing(site):
    token = site.cookies["vouch-admin"]
    assert token not in repr(site.admin._sessions) and len(token) >= 40
    for made_up in ("", "x", token[:-1], token + "x", next(iter(site.admin._sessions))):
        assert site.get("/", cookies={"vouch-admin": made_up}).where == "/login"


def test_old_sessions_make_room(tmp_path):
    s = Site(tmp_path)
    jars = []
    for _ in range(MAX_SESSIONS + 2):
        s.cookies = {}
        s.now[0] += 1
        assert s.sign_in().status == 303
        jars.append(dict(s.cookies))
    assert len(s.admin._sessions) == MAX_SESSIONS
    assert [s.get("/", cookies=j).status for j in jars] == [303, 303] + [200] * MAX_SESSIONS


@pytest.mark.parametrize("settings", [AdminPage(listen="127.0.0.1:8377", origin="https://vouch-admin.example"),
                                      AdminPage(listen="192.168.0.48:8443", tls_cert="/c.pem", tls_key="/c.key")])
def test_over_tls_the_cookie_is_secure_and_tied_to_the_host(tmp_path, settings):
    s = Site(tmp_path, settings=settings)
    s.origin = settings.origin or "https://192.168.0.48:8443"
    a = s.sign_in()
    (cookie,) = [v for k, v in a.headers if k == "Set-Cookie"]
    assert a.status == 303 and cookie.startswith("__Host-vouch-admin=") and "; Secure" in cookie and "HttpOnly" in cookie
    assert "Domain" not in cookie and "Path=/;" in cookie
    assert s.get("/").status == 200


# --- only its own forms change anything ---

def test_a_change_without_the_sessions_token_is_refused(site, caplog):
    """The story's own words: a change request without a valid CSRF token is refused. Every route that changes something."""
    site.store.save_api_grant(MOVIES, "test")
    site.store.allow_api("research", "movies", "read", grants.rule_hash(MOVIES, MOVIES.rules[0]), "always", None, "r1")
    other = Site(config.Path(site.file).parent, account=False)
    other.admin, other.cookies = site.admin, {}
    assert other.sign_in().status == 303  # a second session: its token is good for it, and for nobody else
    posts = {p for m, p in site.admin.routes if m == "POST"} - {"/login"}
    assert posts == {"/logout", "/grants/form", "/grants/save", "/grants/test", "/grants/remove", "/grants/spec", "/secrets", "/approvals/revoke"}
    forms = {"/grants/remove": {"name": "movies", "sure": "yes"}, "/approvals/revoke": {"kind": "api", "agent": "research", "api": "movies",
                                                                                         "rule": "read"},
             "/grants/save": {**FORM, "name": "other"}}
    before = (site.store.api_grants(), site.store.api_approvals(), site.store.api_grant_changes())
    for path in sorted(posts):
        form = forms.get(path, FORM)
        for token in (None, "", "x", site.csrf[:-1], site.csrf + "x", other.csrf):
            a = site.call("POST", path, {**form, **({"csrf": token} if token is not None else {})})
            assert a.status == 403 and "out of date" in a.text, (path, token)
    assert (site.store.api_grants(), site.store.api_approvals(), site.store.api_grant_changes()) == before
    assert site.keys.checks == [] and site.keys.browsed == [] and site.get("/").status == 200  # and the session was not ended by it
    assert "without the session's token" in caplog.text
    assert site.post("/grants/remove", forms["/grants/remove"]).status == 303  # with it, the same request goes


@pytest.mark.parametrize("headers", [
    {"origin": "http://evil.example"}, {"origin": "null"}, {"origin": "(none)"}, {"origin": "https://127.0.0.1:8377"},
    {"origin": "http://127.0.0.1:9999"}, {"origin": "http://127.0.0.1"}, {"origin": "http://127.0.0.1:8377.evil.example"},
    {"sec_fetch_site": "cross-site"}, {"sec_fetch_site": "same-site"}, {"sec_fetch_site": "none"},
])
def test_a_form_posted_from_anywhere_else_is_refused_even_with_the_token(site, headers):
    """Another page on this machine is the same "site" to a browser, so SameSite does not stop it. Where the form came from does."""
    a = site.post("/grants/save", FORM, **headers)
    assert a.status == 403 and "did not come from the admin page" in a.text and site.store.api_grants() == []


def test_a_change_is_never_made_by_a_link(site):
    site.store.save_api_grant(MOVIES, "test")
    for target in ("/grants/remove?name=movies&sure=yes&csrf=" + site.csrf, "/grants/save?" + urlencode({**FORM, "name": "x", "csrf": site.csrf}),
                   "/logout", "/approvals/revoke"):
        assert site.get(target).status == 405
    assert [g.name for g in site.store.api_grants()] == ["movies"] and site.get("/").status == 200


@pytest.mark.parametrize("kind,body", [("application/json", b'{"csrf": "x"}'), ("text/plain", b"csrf=x"), ("multipart/form-data; boundary=x", b"--x--"),
                                       ("(none)", b"csrf=x")])
def test_only_a_plain_form_is_read(site, kind, body):
    assert site.call("POST", "/grants/save", body, content_type=kind).status == 415


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8377", "127.0.0.1", "127.0.0.1:80", "", "(none)", "localhost", "[::1]:8377",
                                  "127.0.0.1:8377.evil.example", "192.168.0.48:8377"])
def test_the_page_answers_only_at_its_own_address(site, host):
    """A name someone else points at this machine must not be answered: their page could then read this one."""
    for method, path in [("GET", "/"), ("GET", "/login"), ("GET", "/style.css"), ("POST", "/grants/save"), ("GET", "/nowhere")]:
        a = site.call(method, path, {"csrf": site.csrf}, host=host)
        assert a.status == 421 and "API grants" not in a.text, (method, path)


def test_its_own_addresses(site, tmp_path):
    assert site.get("/", host="localhost:8377").status == 200 and site.get("/", host="LOCALHOST:8377").status == 200
    assert site.post("/grants/form", FORM, host="localhost:8377", origin="http://localhost:8377").status == 200
    behind = Site(tmp_path / "..", settings=AdminPage(origin="https://vouch-admin.example"))
    assert behind.get("/login").status == 200
    assert behind.get("/login", host="127.0.0.1:8377").status == 421  # behind a proxy, only the proxy's name
    v6 = Admin(site.store, AdminPage(listen="[::1]:8377"))
    assert v6._hosts == {"[::1]:8377", "localhost:8377"} and v6._origins == {"http://[::1]:8377", "http://localhost:8377"}


def test_every_page_carries_the_headers_that_fence_it_in(site):
    async def one(target, cookie):
        """Through the socket code, which is where the headers are put on."""
        server = await site.admin.serve()
        try:
            return await fetch(server, f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:8377\r\nCookie: vouch-admin={cookie}\r\n\r\n".encode())
        finally:
            server.close()
    site.admin.settings = AdminPage(listen=f"127.0.0.1:{free_port()}")
    for target in ("/", "/login", "/nowhere", "/style.css"):
        status, headers, body = asyncio.run(one(target, site.cookies["vouch-admin"]))
        csp = headers["content-security-policy"]
        assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "form-action 'self'" in csp and "script" not in csp
        assert headers["x-content-type-options"] == "nosniff" and headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "same-origin" and headers["connection"] == "close"
        assert headers["cache-control"] == ("max-age=3600" if target == "/style.css" else "no-store"), target
    assert b"<script" not in body and status == 200


# --- over a real socket ---

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def fetch(server, raw: bytes, tls=None, wait=10):
    host, port = server.sockets[0].getsockname()[:2]
    r, w = await asyncio.open_connection(host, port, ssl=tls)
    w.write(raw)
    await w.drain()
    data = await asyncio.wait_for(r.read(-1), wait)
    w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    return int(lines[0].split()[1]) if lines[0] else 0, {k.lower(): v for k, _, v in (line.partition(": ") for line in lines[1:])}, body


def served(tmp_path, raws, settings=None, **kw):
    port = free_port()
    s = Site(tmp_path, settings=settings(port) if settings else AdminPage(listen=f"127.0.0.1:{port}"))

    async def go():
        server = await s.admin.serve()
        try:
            return [await fetch(server, raw.replace(b"PORT", str(port).encode()), **kw) for raw in raws]
        finally:
            server.close()
    return asyncio.run(go())


def test_requests_that_are_not_what_a_browser_sends(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "MAX_FORM", 2000)
    big = b"a=" + b"x" * 3000
    got = served(tmp_path, [
        b"GET /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n",
        b"HEAD /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n",
        b"DELETE /grants/remove HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n",
        b"GET /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\nHost: evil.example\r\n\r\n",
        b"GET /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\nCookie: a=1\r\nCookie: b=2\r\n\r\n",
        b"POST /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\nOrigin: http://evil.example\r\nOrigin: http://127.0.0.1:PORT\r\nContent-Length: 0\r\n\r\n",
        b"POST /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\nContent-Length: %d\r\n\r\n" % len(big) + big,
        b"not http at all\r\n\r\n",
        b"GET /" + b"a" * 20000 + b" HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n",
    ], wait=5)
    assert [g[0] for g in got] == [200, 405, 405, 400, 400, 400, 413, 400, 404]


def test_a_request_that_never_finishes_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "REQUEST_TIMEOUT", 0.3)
    (got,) = served(tmp_path, [b"POST /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\nContent-Length: 50\r\n\r\nusername="], wait=5)
    assert got[0] == 0 and got[2] == b""


def test_a_page_that_breaks_says_nothing_of_why(tmp_path, caplog):
    port = free_port()
    s = Site(tmp_path, settings=AdminPage(listen=f"127.0.0.1:{port}"))

    async def broken(req):
        raise RuntimeError(f"the key is {KEY}")
    s.admin.routes["GET", "/login"] = broken

    async def go():
        server = await s.admin.serve()
        try:
            return await fetch(server, f"GET /login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        finally:
            server.close()
    status, _, body = asyncio.run(go())
    assert status == 0 and body == b"" and "internal error: RuntimeError" in caplog.text and KEY not in caplog.text


def test_served_over_tls_with_its_own_certificate(tmp_path, certs):
    trust = ssl.create_default_context(cafile=str(certs / "good.pem"))
    (got,) = served(tmp_path, [b"GET /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n"], tls=trust,
                    settings=lambda port: AdminPage(listen=f"127.0.0.1:{port}", tls_cert=str(certs / "good.pem"), tls_key=str(certs / "good.key")))
    assert got[0] == 200 and b"Sign in" in got[2]
    with pytest.raises((ConnectionError, asyncio.IncompleteReadError, TimeoutError, AssertionError, IndexError, ValueError)):
        # plain http to the TLS port gets nothing readable
        (plain,) = served(tmp_path / "..", [b"GET /login HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n"], wait=2,
                          settings=lambda port: AdminPage(listen=f"127.0.0.1:{port}", tls_cert=str(certs / "good.pem"), tls_key=str(certs / "good.key")))
        assert plain[0] == 200


def test_too_many_connections_at_once_are_turned_away(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "MAX_CONNECTIONS", 2)
    port = free_port()
    s = Site(tmp_path, settings=AdminPage(listen=f"127.0.0.1:{port}"))

    async def go():
        server = await s.admin.serve()
        try:
            held = [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
            for _, w in held:
                w.write(b"GET /login HTTP/1.1\r\n")  # open, and saying nothing more
                await w.drain()
            await asyncio.sleep(0.1)
            try:
                third = await fetch(server, f"GET /login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode(), wait=3)
            except ConnectionError:
                third = (0, {}, b"")
            for _, w in held:
                w.close()
            await asyncio.sleep(0.1)
            after = await fetch(server, f"GET /login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode(), wait=3)
            return third, after
        finally:
            server.close()
    third, after = asyncio.run(go())
    assert third[0] == 0 and after[0] == 200


# --- the settings ---

def load(tmp_path, text):
    (tmp_path / "config.toml").write_text(text)
    return config.load(tmp_path / "config.toml").admin


def test_the_page_is_on_this_machine_only_unless_the_config_says(tmp_path):
    assert load(tmp_path, "") == AdminPage(enabled=True, listen="127.0.0.1:8377") and AdminPage().address == ("127.0.0.1", 8377)
    assert load(tmp_path, "[admin]\nenabled = false\n").enabled is False
    assert load(tmp_path, '[admin]\nlisten = "[::1]:9000"\n').address == ("::1", 9000)
    lan = load(tmp_path, '[admin]\nlisten = "192.168.0.48:8443"\ntls_cert = "/etc/credbroker/admin.pem"\ntls_key = "/etc/credbroker/admin.key"\n')
    assert lan.address == ("192.168.0.48", 8443) and lan.tls_cert
    assert load(tmp_path, '[admin]\norigin = "https://vouch-admin.example"\n').origin == "https://vouch-admin.example"


@pytest.mark.parametrize("table,why", [
    ('listen = "192.168.0.48:8377"', "needs admin.tls_cert"), ('listen = "0.0.0.0:8377"', "needs admin.tls_cert"),
    ('listen = "[::]:8377"', "needs admin.tls_cert"), ('listen = "10.0.0.5:8377"\ntls_cert = "/c.pem"', "go together"),
    ('tls_key = "/c.key"', "go together"), ('listen = "localhost:8377"', "IP address and a port"), ('listen = "127.0.0.1"', "IP address and a port"),
    ('listen = "127.0.0.1:0"', "between 1 and 65535"), ('listen = "127.0.0.1:70000"', "between 1 and 65535"),
    ('listen = "127.0.0.1:http"', "IP address and a port"), ("listen = 8377", "text in quotes"), ('enabled = "false"', "true or false"),
    ('origin = "http://vouch-admin.example"', "https address"), ('origin = "https://vouch-admin.example/admin"', "https address"),
    ('origin = "https://user@vouch-admin.example"', "https address"), ('origin = "vouch-admin.example"', "https address"),
    ('password = "hunter2hunter2"', "unknown field"), ('tls = true', "unknown field"),
])
def test_a_setting_that_would_put_the_password_on_the_network_in_the_clear_is_refused(tmp_path, table, why):
    with pytest.raises(ValueError, match=why):
        load(tmp_path, f"[admin]\n{table}\n")


def test_the_example_config_documents_the_page():
    text = (config.Path(__file__).parent.parent / "config.example.toml").read_text()
    assert "[admin]" in text and "set-password" in text and "tls_cert" in text


# --- grants ---

def test_a_grant_is_added_from_the_form(site, caplog):
    caplog.set_level(logging.INFO)
    a = site.post("/grants/save", FORM)
    assert (a.status, a.where) == (303, "/grants/edit?name=movies&done=saved")
    assert site.store.api_grants() == [MOVIES]
    (change,) = site.store.api_grant_changes()
    assert (change["actor"], change["change"], change["before"], change["after"]) == ("paul (admin page)", "added", None, MOVIES.as_dict())
    assert change["ts"] and "paul added the grant movies" in caplog.text
    shown = site.get(a.where)
    assert "Saved." in shown.text and 'value="https://radarr.example.com"' in shown.text and 'name="name" value="movies" readonly' in shown.text
    assert "Radarr (movies)" in site.get("/").text


RULES = [("rule_name_0", "list"), ("rule_longest_0", "timed"), ("rule_match_0", "GET /api/v3/movie\r\n  get /api/v3/movie/*  \r\n\r\n"),
         ("rule_name_1", ""), ("rule_match_1", ""), ("rule_name_3", "add"), ("rule_match_3", "POST /api/v3/movie")]


@pytest.mark.parametrize("change,expect", [
    ({"auth": "api-key"}, {"header": "X-Api-Key: {secret}"}),
    ({"auth": "basic", "username": "svc"}, {"header": None, "basic": True, "username": "svc"}),
    ({"auth": "custom", "header": "X-Token: tok {secret}"}, {"header": "X-Token: tok {secret}"}),
    ({"auth": "bearer", "header": "X-Ignored: {secret}", "username": "ignored"}, {}),
    ({"rules": "readwrite"}, {"rules": (MOVIES.rules[0], Rule("write", ("POST /**", "PUT /**", "PATCH /**", "DELETE /**"), "once"))}),
    ({"rules": "custom", **dict(RULES)}, {"rules": (Rule("list", ("GET /api/v3/movie", "GET /api/v3/movie/*"), "timed"),
                                                   Rule("add", ("POST /api/v3/movie",), "once"))}),
    ({"rules": "read", **dict(RULES)}, {}),  # the preset wins over rows left filled in
    ({"description": "  "}, {"description": None}),
    ({"upstream": " https://radarr.example.com/ "}, {}),
    ({"forward": "X-Request-Id, X-Trace ,"}, {"forward": ("X-Request-Id", "X-Trace")}),
    ({"upstream": "http://127.0.0.1:7878", "allow_plain_http": "1"}, {"upstream": "http://127.0.0.1:7878", "allow_plain_http": True}),
    ({"ca": "/etc/credbroker/radarr-ca.pem"}, {"ca": "/etc/credbroker/radarr-ca.pem"}),
    ({"secret": "vault://hive/apis/radarr#api_key"}, {"secret": "vault://hive/apis/radarr#api_key"}),
])
def test_what_the_form_makes(site, change, expect):
    import dataclasses
    assert site.post("/grants/save", {**FORM, **change}).status == 303
    assert site.store.api_grant("movies") == dataclasses.replace(MOVIES, **expect)


def test_more_than_one_agent(site):
    form = [(k, v) for k, v in FORM.items() if k != "agent"] + [("agent", "research"), ("agent", "assistant")]
    assert site.post("/grants/save", form).status == 303
    assert site.store.api_grant("movies").agents == ("research", "assistant")


GRANTS = [MOVIES,
          Grant(name="a", upstream="http://10.0.0.5:8080/base", secret="vault://kv/a#k", agents=("research", "assistant"), basic=True, username="svc",
                allow_plain_http=True, forward=("X-One", "X-Two"), ca="/etc/ca.pem",
                rules=(Rule("read", ("GET /**", "HEAD /**"), "always"), Rule("write", ("POST /**", "PUT /**", "PATCH /**", "DELETE /**"), "once"))),
          Grant(name="b-2", upstream="https://api.example.com", secret="op://V/I/f", agents=("other",), header="X-Api-Key: {secret}",
                rules=(Rule("read", ("GET /**", "HEAD /**"), "timed"),)),
          Grant(name="c", upstream="https://api.example.com", secret="op://V/I/f", agents=("research",), header="X-T: a {secret} b",
                description='<b>"quoted" & odd</b>', rules=tuple(Rule(f"r{i}", (f"GET /a/{i}/*", "DELETE /b/**"), lg)
                                                                  for i, lg in enumerate(("once", "timed", "always") * 4)))]


@pytest.mark.parametrize("g", GRANTS, ids=[g.name for g in GRANTS])
def test_a_saved_grant_is_shown_as_the_form_that_makes_it_again(site, g):
    """Opening a grant and pressing Save changes nothing: not the rules, not their order, not what an approval is tied to."""
    site.store.save_api_grant(g, "test")
    assert adminpages.grant_of(adminpages.form_of(g), lambda host: ["10.0.0.5"]) == g
    shown = site.get(f"/grants/edit?name={g.name}").text
    fields = re.findall(r'<input type="(?:text|hidden)"[^>]* name="([^"]+)" value="([^"]*)"', shown)
    fields += [(n, v) for n, v in re.findall(r'<input type="(?:radio|checkbox)" name="([^"]+)" value="([^"]*)" checked>', shown)]
    fields += [(n, re.search(r'<option value="([^"]*)" selected>', body).group(1)) for n, body in
               re.findall(r'<select id="rl\d+" name="([^"]+)">(.*?)</select>', shown)]
    fields += re.findall(r'<textarea[^>]* name="([^"]+)"[^>]*>([^<]*)</textarea>', shown)
    sent = [(n, html.unescape(v)) for n, v in fields if n not in ("csrf", "sure") and not (n == "name" and v != g.name)]
    assert site.post("/grants/save", sent).status == 303
    assert site.store.api_grant(g.name) == g and len(site.store.api_grant_changes()) == 1  # nothing was changed, so nothing was recorded


@pytest.mark.parametrize("change,why", [
    ({"name": "!!!"}, "name"), ({"name": ""}, "name"), ({"upstream": "http://radarr.example.com"}, "https"),
    ({"upstream": "https://user:pw@radarr.example.com"}, "user name or password"), ({"upstream": "https://radarr.example.com/?apikey=x"}, "query"),
    ({"secret": "sk-live-not-a-reference"}, "secret"), ({"secret": ""}, "secret"), ({"auth": ""}, "how the key is sent"),
    # A reference no store could ever read: the page took one of these (op:// with no field) and every call was then refused.
    ({"secret": "op://Research/Radarr"}, "a 1Password reference is op://&lt;vault&gt;/&lt;item&gt;/&lt;field&gt;"),
    ({"secret": "op://Research/Radarr/api key/more"}, "a 1Password reference is"), ({"secret": "op://Research//field"}, "a 1Password reference is"),
    ({"secret": "vault://hive/apis/radarr"}, "a Vault reference is vault://&lt;mount&gt;/&lt;path&gt;#&lt;field&gt;"),
    ({"secret": "bitwarden://vault/item"}, "no secret store is installed for bitwarden://"),
    ({"auth": "token"}, "how the key is sent"), ({"auth": "custom", "header": "X-Token"}, "header"),
    ({"auth": "custom", "header": "Host: {secret}"}, "cannot carry the key"), ({"auth": "basic", "username": ""}, "username"),
    ({"rules": ""}, "what the agents may call"), ({"rules": "custom"}, "rules"), ({"rules": "custom", "rule_name_0": "x"}, "match"),
    ({"rules": "custom", "rule_name_0": "x", "rule_match_0": "FETCH /a"}, "method"), ({"rules": "custom", "rule_match_0": "GET /a"}, "name"),
    ({"rules": "custom", "rule_name_0": "x", "rule_match_0": "GET /a", "rule_longest_0": "forever"}, "longest"),
    ({"agent": "Not A User"}, "agents"), ({"forward": "Authorization"}, "forward"), ({"ca": "relative.pem"}, "ca"),
    ({"upstream": "http://8.8.8.8", "allow_plain_http": "1"}, "private"),
])
def test_a_grant_that_does_not_pass_is_not_saved_and_the_form_keeps_what_was_typed(site, change, why):
    a = site.post("/grants/save", {**FORM, **change})
    assert a.status == 400 and "Not saved:" in a.text and why in a.text, a.text[:300]
    assert site.store.api_grants() == [] and site.store.api_grant_changes() == []
    assert 'value="Radarr (movies)"' in a.text and "API grants" not in a.text


def test_no_agent_ticked(site):
    a = site.post("/grants/save", {k: v for k, v in FORM.items() if k != "agent"})
    assert a.status == 400 and "tick at least one agent" in a.text


def test_adding_does_not_replace_and_a_name_does_not_change(site):
    site.post("/grants/save", FORM)
    a = site.post("/grants/save", {**FORM, "upstream": "https://elsewhere.example"})
    assert a.status == 400 and "already a grant named movies" in a.text
    a = site.post("/grants/save", {**FORM, "was": "movies", "name": "films"})
    assert a.status == 400 and "cannot be changed" in a.text
    a = site.post("/grants/save", {**FORM, "was": "gone", "name": "gone"})  # edited in another tab after it was removed: a new grant
    assert a.status == 303
    assert sorted(g.name for g in site.store.api_grants()) == ["gone", "movies"] and site.store.api_grant("movies") == MOVIES


def test_an_edit_is_recorded_with_before_and_after_and_ends_the_approvals_it_changes(site):
    site.post("/grants/save", FORM)
    site.store.allow_api("research", "movies", "read", grants.rule_hash(MOVIES, MOVIES.rules[0]), "always", None, "r1")
    assert site.post("/grants/save", {**FORM, "was": "movies", "description": "Radarr"}).status == 303
    assert len(site.store.api_approvals()) == 1 and site.keys.forgot == []  # the description is not what was approved
    assert site.post("/grants/save", {**FORM, "was": "movies", "secret": "op://Research/Radarr/other"}).status == 303
    assert site.store.api_approvals() == [] and site.keys.forgot == ["op://Research/Radarr/api key"]
    added, described, rekeyed = site.store.api_grant_changes()
    assert [c["change"] for c in (added, described, rekeyed)] == ["added", "changed", "changed"]
    assert rekeyed["actor"] == "paul (admin page)" and rekeyed["before"]["secret"].endswith("api key") and rekeyed["after"]["secret"].endswith("other")
    assert rekeyed["before"] == described["after"]
    page = site.get("/history").text
    assert page.count("paul (admin page)") == 3 and "op://Research/Radarr/other" in page and page.index("other") < page.index("added")


def test_removing_a_grant_takes_a_tick(site, caplog):
    caplog.set_level(logging.INFO)
    site.post("/grants/save", FORM)
    site.store.allow_api("research", "movies", "read", grants.rule_hash(MOVIES, MOVIES.rules[0]), "always", None, "r1")
    for form in ({"name": "movies"}, {"name": "movies", "sure": "no"}, {"name": "movies", "sure": ""}):
        assert site.post("/grants/remove", form).status == 400
    assert site.store.api_grant("movies") == MOVIES
    assert site.post("/grants/remove", {"name": "nothing", "sure": "yes"}).status == 404
    a = site.post("/grants/remove", {"name": "movies", "sure": "yes"})
    assert (a.status, a.where) == (303, "/?done=removed") and site.store.api_grants() == [] and site.store.api_approvals() == []
    last = site.store.api_grant_changes()[-1]
    assert (last["actor"], last["change"], last["after"]) == ("paul (admin page)", "removed", None) and last["before"] == MOVIES.as_dict()
    assert site.keys.forgot == ["op://Research/Radarr/api key"] and "paul removed the grant movies" in caplog.text
    assert "Removed." in site.get(a.where).text and site.get("/grants/edit?name=movies").status == 404


def test_a_grant_added_in_the_page_is_usable_by_the_agent_with_no_restart(tmp_path, api):
    """The story's own words. The proxy is already running on its store when the grant is made."""
    env = Env(tmp_path, api, toml=GRANT)
    assert env.get(host="films")[0] == 403
    site = Site(tmp_path, store=Store(tmp_path / "b.db"))  # the page's own connection to the same database
    site.sign_in()
    a = site.post("/grants/save", {"name": "films", "upstream": f"http://127.0.0.1:{api.port}", "allow_plain_http": "1", "secret": "test://films",
                                   "auth": "api-key", "rules": "read", "agent": "research"})
    assert a.status == 303
    status, _, body = env.get("/anything/at/all", host="films")
    assert status == 200 and len(api.requests) == 1 and b"x-api-key: " + KEY.encode() in api.requests[0].lower().replace(KEY.lower().encode(), KEY.encode())
    assert env.get("/anything", host="films", method=b"DELETE")[0] == 403  # read only is read only
    assert site.post("/grants/remove", {"name": "films", "sure": "yes"}).status == 303
    assert env.get("/anything", host="films")[0] == 403 and len(api.requests) == 1


HOSTILE = '<script>alert(1)</script>"\'><img src=x onerror=alert(2)>&amp;{secret}{0}'


def test_nothing_put_into_a_page_is_read_as_html(site):
    """A description, a rule's name, a reason an agent wrote, a 1Password item's title: all of it is text."""
    g = Grant(name="x", upstream="https://api.example.com", secret="op://V/I/f", agents=("research",), header="X-T: {secret}",
              description=HOSTILE[:120], rules=(Rule(HOSTILE[:60], ("GET /**",), "always"),))
    site.store.save_api_grant(g, HOSTILE)
    site.store.allow_api("research", "x", HOSTILE[:60], grants.rule_hash(g, g.rules[0]), "always", None, "r1")
    site.store.grant("research", "login-1", HOSTILE)
    site.store.start_api_request("ab12", "research", "api.example.com", HOSTILE, "x", HOSTILE[:60], "GET", "/" + HOSTILE)
    rid = site.store.start_request("research", HOSTILE, HOSTILE)
    site.store.update_request(rid, login_title=HOSTILE, result=HOSTILE)
    site.keys.entries = [Entry(HOSTILE, "op://" + HOSTILE), Entry(HOSTILE, "op://a/b/" + HOSTILE, True, HOSTILE)]
    pages = [site.get(p).text for p in ("/", "/grants/edit?name=x", "/approvals", "/log", "/history")]
    pages.append(site.post("/secrets", {**FORM, "description": HOSTILE, "at": "op://", "pick_as": HOSTILE}).text)
    pages.append(site.post("/grants/form", {**FORM, "description": HOSTILE, "rule_match_0": "</textarea>" + HOSTILE, "picked": HOSTILE,
                                            "mode": "advanced"}).text)
    pages.append(site.post("/grants/save", {**FORM, "name": HOSTILE, "header": HOSTILE, "agent": HOSTILE}).text)
    pages.append(site.post("/grants/test", {**FORM, "upstream": HOSTILE}).text)
    for text in pages:
        assert "<script" not in text and "<img" not in text
        assert html.escape(HOSTILE[:40]) in text or html.escape(HOSTILE[:40], quote=True) in text
        assert not re.search(r'value="[^"]*"[^<>]*\'>', text)  # no attribute was closed early
    assert sum("&lt;script&gt;" in t for t in pages) == len(pages)
    assert 'spellcheck="false">&lt;/textarea&gt;&lt;script&gt;' in pages[6]  # typed into a rule's box, and still in it


def test_page_escapes_everything_it_is_given():
    assert admin.page("<b>{x}</b>", x='<i a="1" b=\'2\'>&') == "<b>&lt;i a=&quot;1&quot; b=&#x27;2&#x27;&gt;&amp;</b>"
    inner = admin.page("<i>{x}</i>", x="<")
    assert admin.page("<b>{x}</b>", x=inner) == "<b><i>&lt;</i></b>"  # what page() made is not escaped twice
    assert admin.rows([inner, "<raw>"]) == "<i>&lt;</i>&lt;raw&gt;"   # and a plain string slipped into rows() still is


# --- the key picker ---

def test_the_picker_keeps_what_was_typed_and_hands_back_the_reference(site):
    site.keys.entries = [Entry("Research", "op://Research"), Entry("Shared", "op://v2")]
    typed = [*{**FORM, "secret": "", "rules": "custom", "pick_as": "research", "forward": "X-One"}.items(), *RULES, ("agent", "assistant")]
    a = site.post("/secrets", [*typed, ("at", "op://")])
    assert a.status == 200 and site.keys.browsed == [("research", "op://")] and "Looking in <code>op://</code> as research" in a.text
    for k, v in typed:
        assert f'<input type="hidden" name="{k}" value="{html.escape(v, quote=True)}">' in a.text, k
    assert '<button class="link" name="at" value="op://Research">Research</button>' in a.text
    assert 'name="at" value="op://"' not in a.text.split("<ul")[0]  # where it was looking is not carried as if typed
    site.keys.entries = [Entry("api key", "op://Research/Radarr/api key", True, "Concealed")]
    a = site.post("/secrets", [*typed, ("at", "op://Research/Radarr")])
    assert site.keys.browsed[-1] == ("research", "op://Research/Radarr")
    assert '<button class="link" formaction="/grants/form" name="picked" value="op://Research/Radarr/api key">api key</button>' in a.text
    assert "Concealed" in a.text
    back = site.post("/grants/form", [*typed, ("picked", "op://Research/Radarr/api key")])
    assert back.status == 200 and 'name="secret" value="op://Research/Radarr/api key"' in back.text
    assert 'value="Radarr (movies)"' in back.text and 'name="agent" value="assistant" checked' in back.text
    assert 'name="rules" value="custom" checked' in back.text and "GET /api/v3/movie" in back.text and 'value="X-One"' in back.text
    assert site.store.api_grants() == []  # nothing is saved by looking


def test_the_picker_says_why_a_store_cannot_be_listed(site):
    site.keys.entries = SecretError("denied", "research has no 1Password service account")
    a = site.post("/secrets", {**FORM, "at": "op://", "pick_as": "research"})
    assert a.status == 200 and '<p class="error">research has no 1Password service account</p>' in a.text and "Back to the grant" in a.text
    site.keys.entries = []
    assert "Nothing here." in site.post("/secrets", {**FORM, "at": "op://Empty", "pick_as": "research"}).text


def test_vault_is_looked_in_from_a_folder_that_is_typed(site):
    a = site.post("/secrets", {**FORM, "at": "vault://"})
    assert a.status == 200 and site.keys.browsed == [] and 'name="folder"' in a.text  # no mount yet: nothing to ask Vault
    site.keys.entries = [Entry("apis/", "vault://hive/apis/"), Entry("radarr", "vault://hive/radarr")]
    a = site.post("/secrets", {**FORM, "at": "vault://", "folder": " /hive/ "})
    assert site.keys.browsed[-1][1] == "vault://hive/" and 'name="at" value="vault://hive/apis/"' in a.text


def test_the_picker_shows_names_from_1password_and_never_a_value(tmp_path):
    """Through the real 1Password store: an item is read whole to learn its field names, and only the names come out."""
    from test_stores import FakeOp, op_vaults
    client = FakeOp(op_vaults())

    async def connect(token):
        return client
    keys = Secrets({"op": OnePasswordStore(Context(tokens={"research": "tok-r"}), connect, lambda: 0.0)})
    site = Site(tmp_path, keys=keys)
    site.sign_in()
    pages = [site.post("/secrets", {**FORM, "at": at, "pick_as": "research"}).text for at in ("op://", "op://Agents", "op://Agents/Movies")]
    assert 'value="op://Agents">Agents<' in pages[0]
    assert 'value="op://Agents/Movies">Movies<' in pages[1] and "Gone" not in pages[1]  # an archived item is not offered
    assert 'value="op://Agents/i2">Twin<' in pages[1] and 'value="op://Agents/i3">Twin<' in pages[1]  # two of a name: by id
    assert 'value="op://Agents/Movies/api key">api key<' in pages[2] and "notes" not in pages[2]  # a field with no value is no key
    assert 'value="op://Agents/Movies/f3">dup<' in pages[2] and 'value="op://Agents/Movies/f4">dup<' in pages[2]
    for text in pages:
        assert KEY not in text and html.escape(KEY) not in text and KEY[:12] not in text and "tok-r" not in text
    denied = site.post("/secrets", {**FORM, "at": "op://", "pick_as": "assistant"}).text
    assert "assistant has no 1Password service account" in denied


def test_the_picker_shows_names_from_vault_and_never_a_value(tmp_path):
    asked = []

    def read(addr, path, creds):
        asked.append(("read", path))
        return {"api_key": KEY, "count": 3, "empty": "", "odd name": "x", "user": "svc"}

    def names(addr, path, creds):
        asked.append(("list", path))
        return ["radarr", "more/", "odd name", "../up"]
    keys = Secrets({"vault": VaultStore(Context(env={"VAULT_ADDR": "https://vault.example"}), read, names)})
    site = Site(tmp_path, keys=keys)
    site.sign_in()
    folder = site.post("/secrets", {**FORM, "at": "vault://", "folder": "hive/apis"}).text
    assert asked == [("list", "hive/metadata/apis")]
    assert 'value="vault://hive/apis/radarr">radarr<' in folder and 'value="vault://hive/apis/more/">more/<' in folder
    assert "odd name" not in folder and "../up" not in folder  # a name a reference cannot hold is not offered
    leaf = site.post("/secrets", {**FORM, "at": "vault://hive/apis/radarr"}).text
    assert asked[-1] == ("read", "hive/data/apis/radarr")
    assert 'name="picked" value="vault://hive/apis/radarr#api_key">api_key<' in leaf and "#user" in leaf
    assert "#count" not in leaf and "#empty" not in leaf and "odd name" not in leaf
    assert KEY not in leaf and html.escape(KEY) not in leaf and KEY[:12] not in leaf and ">svc<" not in leaf
    for bad in ("vault://hive/../secret/", "vault://", "vault:///x", "vault://hive/a b/"):
        text = site.post("/secrets", {**FORM, "at": bad, "folder": ""}).text
        assert bad == "vault://" or "give a mount and a folder" in text
    assert len(asked) == 2


# --- test connection ---

def test_the_connection_test_sends_nothing_and_reads_no_key(tmp_path, api):
    site = Site(tmp_path)
    site.sign_in()
    form = {**FORM, "upstream": f"http://127.0.0.1:{api.port}", "allow_plain_http": "1", "agent": "research"}
    a = site.post("/grants/test", [*form.items(), ("agent", "assistant")])
    assert a.status == 200 and f"Connected to 127.0.0.1 port {api.port}" in a.text and "unencrypted" in a.text
    assert "The key can be read for research." in a.text and "The key can be read for assistant." in a.text
    assert site.keys.checks == [("research", FORM["secret"]), ("assistant", FORM["secret"])] and site.keys.reads == 0
    assert api.requests == []  # connected, and said nothing
    assert site.store.api_grants() == [] and "nothing is saved until you press Save" in a.text
    assert 'value="Radarr (movies)"' in a.text  # still the form, as typed


def test_the_connection_test_says_what_is_wrong(tmp_path):
    from test_proxy import dead_port
    site = Site(tmp_path)
    site.sign_in()
    site.keys.fail = {"research": SecretError("not_found", "1Password: no item named 'Radarr' that this agent's account can read")}
    a = site.post("/grants/test", {**FORM, "upstream": f"http://127.0.0.1:{dead_port()}", "allow_plain_http": "1"})
    assert '<li class="error">Could not connect to port' in a.text and "ConnectionRefusedError" in a.text
    assert "<li class=\"error\">The key cannot be read for research: 1Password: no item named &#x27;Radarr&#x27;" in a.text
    a = site.post("/grants/test", {**FORM, "upstream": "https://no-such-host.invalid"})
    assert "No address was found for no-such-host.invalid." in a.text
    a = site.post("/grants/test", {**FORM, "upstream": "ftp://x"})
    assert a.status == 400 and "Not tested:" in a.text and site.keys.checks == [("research", FORM["secret"])] * 2


@pytest.mark.parametrize("server,ca,host,ok,says", [
    ("good", "good", "127.0.0.1", True, "The certificate is valid for 127.0.0.1"),
    ("good", "good", "localhost", True, "The certificate is valid for localhost"),
    ("good", None, "127.0.0.1", False, "The certificate was not accepted"),
    ("good", "other", "127.0.0.1", False, "The certificate was not accepted"),
    ("other", "other", "127.0.0.1", False, "The certificate was not accepted"),
])
def test_the_connection_test_checks_the_certificate_as_a_call_would(tmp_path, certs, server, ca, host, ok, says):
    api = tls_api(certs, server)
    try:
        site = Site(tmp_path)
        site.sign_in()
        form = {**FORM, "upstream": f"https://{host}:{api.port}", **({"ca": str(certs / f"{ca}.pem")} if ca else {})}
        a = site.post("/grants/test", form)
        assert says in a.text and (f'<li class="{"ok" if ok else "error"}">' + ("Connected" if ok else "The certificate")) in a.text
        assert api.requests == []
    finally:
        api.close()


def test_a_ca_file_someone_else_could_write_fails_the_test(tmp_path, certs, api):
    ca = tmp_path / "ca.pem"
    ca.write_bytes((certs / "good.pem").read_bytes())
    os.chmod(ca, 0o666)  # noqa: S103 - the point of the test
    g = adminpages.grant_of(adminpages.Form({**FORM, "upstream": "https://127.0.0.1:1", "ca": str(ca)}.items()))
    assert adminpages.test_connection(g, ["127.0.0.1"]) == (False, "The ca file cannot be trusted: it must belong to root or the broker's user "
                                                                   "and be writable by nobody else.")
    os.chmod(ca, 0o644)
    ca.write_text("not a certificate")
    assert adminpages.test_connection(g, ["127.0.0.1"])[1] == "The ca file is not a certificate file that can be read."


# --- approvals and the log ---

def test_approvals_are_listed_and_revoked_under_the_accounts_name(site, caplog):
    caplog.set_level(logging.INFO)
    site.store.save_api_grant(MOVIES, "test")
    site.store.allow_api("research", "movies", "read", grants.rule_hash(MOVIES, MOVIES.rules[0]), "timed", "2099-01-01T00:00:00+00:00", "r1")
    site.store.grant("research", "login-1", "Example Bank")
    site.store.grant("assistant", "login-2", "Example Mail")
    page = site.get("/approvals").text
    assert "movies" in page and "until 20" in page and "Example Bank" in page and "Example Mail" in page and page.count("Revoke") == 3
    a = site.post("/approvals/revoke", {"kind": "api", "agent": "research", "api": "movies", "rule": "read"})
    assert (a.status, a.where) == (303, "/approvals?done=revoked") and site.store.api_approvals() == []
    ended = site.store._q("SELECT ended_by, ended_at FROM api_approvals")[0]
    assert ended["ended_by"] == "paul (admin page)" and ended["ended_at"]
    assert site.post("/approvals/revoke", {"kind": "login", "agent": "research", "login": "login-1"}).status == 303
    assert [x["login_title"] for x in site.store.approvals()] == ["Example Mail"]
    assert site.store._q("SELECT revoked_by FROM standing_approvals WHERE login_id = 'login-1'")[0]["revoked_by"] == "paul (admin page)"
    page = site.get(a.where).text
    assert "Revoked." in page and "Example Bank" not in page and "Example Mail" in page and page.count("Revoke</button>") == 1
    for form in ({"kind": "api", "agent": "research", "api": "movies", "rule": "read"}, {"kind": "login", "agent": "research", "login": "login-1"},
                 {"kind": "login", "agent": "research", "login": "login-2"}):
        assert site.post("/approvals/revoke", form).status == 404  # already ended, or another agent's
    assert site.post("/approvals/revoke", {"kind": "everything"}).status == 400
    assert "paul revoked an approval of research" in caplog.text


def test_nothing_on_the_page_grants_an_approval(site):
    site.store.save_api_grant(MOVIES, "test")
    for path in [p for m, p in site.admin.routes if m == "POST"]:
        site.post(path, {**FORM, "kind": "api", "agent": "research", "api": "movies", "rule": "read", "grant": "always", "allow": "1"})
    assert site.store.api_approvals() == [] and site.store.approvals() == []


def test_the_request_log_shows_calls_and_sign_ins(site):
    site.store.start_api_request("ab12", "research", "radarr.example.com", "weekly report", "movies", "read", "GET", "/api/v3/movie")
    site.store.update_request("ab12", decision="once", status=200, result="ok")
    rid = site.store.start_request("assistant", "bank.example", "pay the bill")
    site.store.update_request(rid, login_title="Example Bank", decision="deny")
    page = site.get("/log").text
    assert "movies / read" in page and "GET /api/v3/movie" in page and "weekly report" in page and "ok 200" in page
    assert "Sign in to bank.example" in page and "Example Bank" in page and "deny" in page
    assert page.index("bank.example") < page.index("movies / read")  # newest first
    for i in range(250):
        site.store.start_request("research", f"site{i}.example", "")
    page = site.get("/log").text
    assert page.count("<tr>") == 201 and "site249.example" in page and "site49.example" not in page


def test_no_page_and_no_log_line_shows_a_key_or_the_password(tmp_path, api, caplog):
    """The story's own words, after a day's work: a grant made, tested, a call made with the real key, the lot looked at."""
    caplog.set_level(logging.DEBUG)
    env = Env(tmp_path, api, toml=GRANT)
    site = Site(tmp_path, store=Store(tmp_path / "b.db"), keys=env.proxy.secrets)
    site.sign_in("paul", "a wrong password, typed")
    site.now[0] += 5
    site.sign_in()
    form = {"name": "films", "upstream": f"http://127.0.0.1:{api.port}", "allow_plain_http": "1", "secret": "test://films", "auth": "api-key",
            "rules": "readwrite", "agent": "research"}
    seen = [site.post("/grants/test", form), site.post("/grants/save", form)]
    assert env.get("/api/items", host="films")[0] == 200 and env.keys.reads == 1  # the key was read, for the call
    seen += [site.post("/secrets", {**form, "at": "test://", "pick_as": "research"})]
    seen += [site.get(p) for p in ("/", "/grants/edit?name=films", "/grants/edit?name=movies", "/approvals", "/log", "/history", "/grants/new")]
    seen += [site.post("/grants/save", {**form, "was": "films", "description": "Films"}), site.post("/logout")]
    everything = "\n".join(a.text + repr(a.headers) for a in seen) + caplog.text
    for secret in (KEY, html.escape(KEY), KEY[:10], PASSWORD, "a wrong password, typed", admin.read_account(site.file)[1]):
        assert secret not in everything
    assert "/api/items" in everything and "films" in everything  # it did look at pages with something on them
    db = (tmp_path / "b.db").read_bytes()
    assert KEY.encode() not in db and PASSWORD.encode() not in db


# --- the broker starts it ---

def test_the_broker_serves_the_page_with_its_own_store_and_key_stores(tmp_path, monkeypatch, caplog):
    import grp

    from test_proxy import FakeStore

    from credbroker import server
    caplog.set_level(logging.INFO)
    port = free_port()
    keys = FakeStore()
    cfg = config.Config({ME: Agent(name="research", uid=ME)}, admin=AdminPage(listen=f"127.0.0.1:{port}"))
    monkeypatch.setattr(server.config, "load", lambda: cfg)
    monkeypatch.setattr("credbroker.bootstrap.load_secrets", lambda: {})
    monkeypatch.setattr(server.stores, "load", lambda ctx: {"test": keys})
    for name in ("DB_PATH", "SOCKET_PATH", "API_SOCKET_PATH", "VOUCH_SOCKET", "ADMIN_FILE"):
        monkeypatch.setattr(server.config, name, str(tmp_path / name.lower()))
    monkeypatch.setattr(server.grp, "getgrnam", lambda name: grp.getgrgid(os.getgid()))
    built = []
    real = server.Admin
    monkeypatch.setattr(server, "Admin", lambda *a, **kw: built.append(real(*a, **kw)) or built[-1])

    async def go(expect):
        task = asyncio.create_task(server.run())
        while not (tmp_path / "api_socket_path").exists() and not task.done():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(f"GET /login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
            data = await asyncio.wait_for(r.read(-1), 10)
            w.close()
        except OSError:
            data = b""
        assert task.done() is False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return data
    page = asyncio.run(go(True))
    assert b"200" in page.split(b"\r\n")[0] and b"No account yet" in page and b"credbroker admin set-password" in page
    assert "nobody can sign in" in caplog.text
    (a,) = built
    assert a.agents == ("research",) and a.secrets._stores == {"test": keys} and a.settings is cfg.admin
    assert str(a.store._db.execute("PRAGMA database_list").fetchone()[2]) == str(tmp_path / "db_path")
    with pytest.raises(OSError):  # and it is closed with the broker
        socket.create_connection(("127.0.0.1", port), 1).close()

    # Turned off, nothing listens. With its port taken, the broker still starts.
    cfg = config.Config(cfg.agents, admin=AdminPage(enabled=False, listen=f"127.0.0.1:{port}"))
    (tmp_path / "api_socket_path").unlink(missing_ok=True)
    assert asyncio.run(go(False)) == b"" and len(built) == 1
    cfg = config.Config(cfg.agents, admin=AdminPage(listen=f"127.0.0.1:{port}"))
    with socket.socket() as taken:
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        taken.bind(("127.0.0.1", port))
        taken.listen()
        (tmp_path / "api_socket_path").unlink(missing_ok=True)
        caplog.clear()
        asyncio.run(go(False))
        assert "the admin page did not start" in caplog.text


def test_the_command_line_has_the_admin_command(monkeypatch, tmp_path, capsys):
    from credbroker import client
    monkeypatch.setattr(config, "ADMIN_FILE", str(tmp_path / "admin.json"))
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    monkeypatch.setattr("sys.argv", ["credbroker", "admin", "set-password", "paul"])
    client.main()
    assert "the password for paul is set" in capsys.readouterr().out and admin.read_account()[0] == "paul"
    monkeypatch.setattr("sys.argv", ["credbroker", "admin"])
    with pytest.raises(SystemExit) as e:
        client.main()
    assert str(e.value).startswith("usage: credbroker admin set-password")
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    monkeypatch.setattr("sys.argv", ["credbroker", "admin", "set-password"])
    with pytest.raises(SystemExit) as e:
        client.main()
    assert str(e.value) == "credbroker admin: the password must be at least 12 characters"
    assert "admin set-password" in client.USAGE


def test_a_reference_is_checked_for_its_shape_without_asking_a_store(site):
    """Saving reads no key: the shape is all that is checked, and Test connection is what reads."""
    assert site.post("/grants/save", FORM).status == 303 and site.keys.checks == [] and site.keys.reads == 0
    keys = Secrets({"op": OnePasswordStore(Context(tokens={}), None, lambda: 0.0)})
    keys.shape("op://Research/Radarr/api key")
    for bad, code in (("op://Research/Radarr", "bad_ref"), ("vault://kv/a#k", "no_store"), ("nothing", "bad_ref")):
        with pytest.raises(SecretError) as e:
            keys.shape(bad)
        assert e.value.code == code


# --- a phone ---

def test_a_table_names_its_column_in_every_cell():
    """On a narrow screen a row is shown as a block, and the stylesheet puts the column's name over each value."""
    t = admin.table(("Agent", "A <b>", ""), [("research", admin.page("<i>{x}</i>", x="a&b"), "x"), ("<script>", "", "")])
    assert t == ('<table><tr><th>Agent</th><th>A &lt;b&gt;</th><th></th></tr>'
                 '<tr><td data-label="Agent">research</td><td data-label="A &lt;b&gt;"><i>a&amp;b</i></td><td>x</td></tr>'
                 '<tr><td data-label="Agent">&lt;script&gt;</td><td data-label="A &lt;b&gt;"></td><td></td></tr></table>')
    with pytest.raises(ValueError):
        admin.table(("one",), [("a", "b")])  # a row that does not fit its columns is a mistake, not a page


def test_every_page_is_laid_out_for_a_phone(site):
    css = admin.CSS
    narrow = css[css.index("@media (max-width: 700px)"):]
    for rule in ("header { flex-wrap: wrap;", "table, tbody, tr, td { display: block; }", "td[data-label]::before { content: attr(data-label);",
                 "button { min-height: 44px; }", "font-size: 16px;"):
        assert rule in narrow and rule not in css[:css.index("@media")], rule  # and a wide screen is as it was
    site.sign_in()
    site.store.save_api_grant(MOVIES, "test")
    site.store.allow_api("research", "movies", MOVIES.rules[0].name, grants.rule_hash(MOVIES, MOVIES.rules[0]), "always", None, "r1")
    site.store.grant("research", "login1", "Example")
    site.store.start_api_request("r1", "research", "radarr.example.com", "why", "movies", "read", "GET", "/api")
    for path, tables in (("/", 1), ("/approvals", 2), ("/log", 1), ("/history", 1)):
        text = site.get(path).text
        assert 'name="viewport" content="width=device-width, initial-scale=1"' in text and text.count("<table>") == tables, path
        cells = re.findall(r"<td( data-label=\"[^\"]+\")?>", text)
        # Every cell says which column it is in. Only the Revoke button, whose column has no name, does not.
        assert cells and cells.count("") == text.count('<button class="danger">Revoke</button>') == (2 if path == "/approvals" else 0), path
    assert "<script" not in site.get("/").text and "script-src" not in dict(admin.HEADERS)["Content-Security-Policy"]  # still no script


# --- rules from the API's own description ---

SPEC = {"openapi": "3.0.1", "info": {"title": "Films <b>&"}, "servers": [{"url": "/api/v3"}], "paths": {
    "/movie": {"get": {"tags": ["Movie"], "summary": "List <script>alert(1)</script>"}, "post": {"tags": ["Movie"]}},
    "/movie/{id}": {"get": {"tags": ["Movie"]}}, "/movie/lookup": {"get": {"tags": ['Look"up']}},
    "/config/host": {"get": {"tags": ["Host"], "summary": "Settings"}}, "/calendar": {"get": {"tags": ["Calendar"]}},
    "/system/status": {"get": {"tags": ["System"]}}, "/queue": {"get": {"tags": ["Queue"]}}}}


@pytest.fixture
def films():
    from test_openapi import Server
    s = Server({"/api/v3/openapi.json": (200, {}, json.dumps(SPEC).encode()), "/docs/films.json": (200, {}, json.dumps(SPEC).encode()),
                "/swagger.json": (200, {}, json.dumps(SPEC).encode()), "/page": (200, {}, b"<html>the admin page of something else</html>")})
    yield s
    s.close()


def test_a_grants_rules_are_ticked_from_the_apis_description(site, films, caplog):
    form = {**FORM, "upstream": films.url + "/api/v3", "allow_plain_http": "1", "rules": "read", "spec_url": films.url + "/docs/films.json?x=1"}
    with caplog.at_level(logging.INFO, logger="credbroker"):
        a = site.post("/grants/spec", {**form, "spec_do": "url"})
    assert a.status == 200 and "Loaded the description of Films &lt;b&gt;&amp;." in a.text
    assert f"paul loaded an API description from {films.url}/docs/films.json" in caplog.text and "x=1" not in caplog.text
    # The key, and everything else of the grant's, stayed here: the address was sent a bare request.
    assert [set(h) for _, h in films.seen] == [{"host", "accept", "accept-encoding", "user-agent"}]
    # A spec's words are text on the page, whatever they hold.
    assert "<script>alert" not in a.text and "List &lt;script&gt;alert(1)&lt;/script&gt;" in a.text and 'value="r:Look&quot;up"' in a.text
    assert "may show or change credentials" in a.text and a.text.count('name="spec_pick"') == 7 and 'name="spec_pick" value="w:Movie"' in a.text
    token = re.search(r'name="spec" value="([^"]+)"', a.text).group(1)
    assert site.store.api_grants() == []  # loading saves nothing

    ticked = [*form.items(), ("spec", token), ("spec_pick", "r:Movie"), ("spec_pick", "w:Movie"), ("spec_pick", "r:Calendar"), ("spec_do", "rules")]
    b = site.post("/grants/spec", ticked)
    assert b.status == 200 and "3 rules made from the ticks" in b.text and site.store.api_grants() == []
    made = admin.Form([(k, html.unescape(v)) for k, v in re.findall(r'<input type="text" id="rn\d+" name="(rule_name_\d+)" value="([^"]*)"', b.text)])
    assert [v for _, v in made.pairs] == ["Calendar: read", "Movie: read", "Movie: write", "", ""]
    assert ">GET /api/v3/movie\nGET /api/v3/movie/*</textarea>" in b.text and ">POST /api/v3/movie</textarea>" in b.text
    assert 'name="rules" value="custom" checked' in b.text and 'value="r:Movie" checked' in b.text and 'value="r:Host" checked' not in b.text
    # What a * takes in from another group is said, not left to be found out.
    assert "also allow 1 calls" in b.text and "<code>GET /api/v3/movie/lookup</code>" in b.text

    rules = [("rule_name_0", "Calendar: read"), ("rule_longest_0", "always"), ("rule_match_0", "GET /api/v3/calendar"),
             ("rule_name_1", "Movie: write"), ("rule_longest_1", "once"), ("rule_match_1", "POST /api/v3/movie")]
    saved = site.post("/grants/save", [*{**form, "rules": "custom"}.items(), ("spec", token), *rules])
    assert saved.status == 303
    g = site.store.api_grant("movies")
    assert [(r.name, r.match, r.longest) for r in g.rules] == [("Calendar: read", ("GET /api/v3/calendar",), "always"),
                                                              ("Movie: write", ("POST /api/v3/movie",), "once")]


def test_the_description_is_looked_for_on_the_api_itself(site, films):
    form = {**FORM, "upstream": films.url + "/api/v3", "allow_plain_http": "1"}
    a = site.post("/grants/spec", {**form, "spec_do": "api"})
    assert a.status == 200 and f"from <code>{films.url}/api/v3/openapi.json</code>" in a.text
    assert all(set(h) == {"host", "accept", "accept-encoding", "user-agent"} for _, h in films.seen)
    # Held to what a grant's address is held to: plain http only when the owner has said so.
    b = site.post("/grants/spec", {**form, "allow_plain_http": "", "spec_do": "api"})
    assert b.status == 400 and "Not loaded: upstream must be https://" in b.text
    c = site.post("/grants/spec", {**form, "upstream": films.url + "/nothing/here/at/all", "spec_do": "api"})
    assert c.status == 200 and f"from <code>{films.url}/swagger.json</code>" in c.text  # at the top of the host
    films.close()
    d = site.post("/grants/spec", {**form, "spec_do": "api"})
    assert d.status == 400 and "no description was found in the usual places" in d.text and 'name="spec_pick"' not in d.text


def test_an_address_that_is_not_a_description_shows_nothing_of_itself(site, films):
    """The page cannot be made a way to read what the broker's machine can reach."""
    for url, why in ((films.url + "/page", "the document is not JSON"), (films.url + "/missing", "the address answered 404"),
                     ("http://93.184.216.34/x", "plain http:// is only fetched from a private"),
                     ("http://169.254.169.254/latest/meta-data", "that address is not one the broker will ask"),
                     ("file:///etc/passwd", "the address must start with https://"), ("", "give the address")):
        a = site.post("/grants/spec", {**FORM, "spec_url": url, "spec_do": "url"})
        assert a.status == 400 and f"Not loaded: {why}" in a.text, (url, a.text[:600])
        assert "admin page of something else" not in a.text and 'name="spec"' not in a.text
    assert site.store.api_grants() == []


def test_ticks_need_a_description_that_is_still_held_and_something_ticked(site, films):
    form = {**FORM, "spec_url": films.url + "/docs/films.json"}
    a = site.post("/grants/spec", {**form, "spec": "never-issued", "spec_pick": "r:Movie", "spec_do": "rules"})
    assert a.status == 400 and "The description is no longer held. Load it again." in a.text and 'id="spec_url"' in a.text
    tokens = [re.search(r'name="spec" value="([^"]+)"', site.post("/grants/spec", {**form, "spec_do": "url"}).text).group(1)
              for _ in range(adminpages.MAX_SPECS + 1)]
    assert len(set(tokens)) == len(tokens) and len(site.admin.pages.specs) == adminpages.MAX_SPECS and tokens[0] not in site.admin.pages.specs
    held = {**form, "spec": tokens[-1]}
    none = site.post("/grants/spec", {**held, "spec_do": "rules", "rule_name_0": "mine", "rule_match_0": "GET /mine"})
    assert none.status == 400 and "No rules were made: nothing was ticked." in none.text and 'value="mine"' in none.text  # the rows are kept
    by_path = site.post("/grants/spec", {**held, "spec_pick": "r:Movie", "spec_do": "path"})
    assert by_path.status == 200 and 'value="r:/api/v3/movie"' in by_path.text and "checked> read" not in by_path.text
    made = site.post("/grants/spec", {**held, "spec_by": "path", "spec_pick": "r:/api/v3/movie", "spec_do": "rules"})
    assert ">GET /api/v3/movie/**</textarea>" in made.text and "also allow" not in made.text
    away = site.post("/grants/spec", {**held, "spec_do": "drop", "rule_name_0": "mine", "rule_match_0": "GET /mine"})
    assert away.status == 200 and 'id="spec_url"' in away.text and 'name="spec_pick"' not in away.text and 'value="mine"' in away.text


def test_a_page_asks_for_the_stylesheet_by_an_address_that_changes_with_it(site, monkeypatch):
    """The stylesheet is kept for an hour. A phone that had the last release's would show the new page in the old layout."""
    link = re.search(r'<link rel="stylesheet" href="([^"]+)">', site.get("/").text).group(1)
    assert re.fullmatch(r"/style\.css\?v=[0-9a-f]{12}", link) and link == admin.STYLE and link in site.get("/login", cookies={}).text
    a = site.get(link)
    assert a.status == 200 and a.text == admin.CSS and dict(a.headers)["Cache-Control"] == "max-age=3600"
    assert admin.STYLE.endswith(hashlib.sha256(admin.CSS.encode()).hexdigest()[:12])
    assert hashlib.sha256((admin.CSS + " ").encode()).hexdigest()[:12] not in admin.STYLE


# --- basic and advanced ---

ADVANCED = {**FORM, "ca": "/etc/ssl/films.pem", "auth": "custom", "header": "X-Token: {secret}", "username": "u", "forward": "X-Trace, X-Other",
            "rules": "custom", "rule_name_0": "list <films>", "rule_longest_0": "timed", "rule_match_0": "GET /api/v3/movie\nGET /api/v3/movie/*",
            "rule_name_1": "add", "rule_longest_1": "once", "rule_match_1": "POST /api/v3/movie", "spec_url": "https://x.example/openapi.json"}


def fields(text):
    """What a browser would send for the grant form as it stands: every named field with its value, ticked boxes only."""
    start = text.index('action="/grants/save"')
    form = text[start:text.index("</form>", start)]
    out = []
    for tag in re.findall(r"<input[^>]*>", form):
        name, value = re.search(r'name="([^"]*)"', tag), re.search(r'value="([^"]*)"', tag)
        if name and ("checkbox" not in tag and "radio" not in tag or " checked" in tag):
            out.append((name.group(1), html.unescape(value.group(1)) if value else ""))
    out += [(n, html.unescape(v)) for n, v in re.findall(r'<textarea[^>]*name="([^"]*)"[^>]*>([^<]*)</textarea>', form)]
    out += [(n, html.unescape(re.search(r'<option value="([^"]*)" selected', body).group(1)))
            for n, body in re.findall(r'<select[^>]*name="([^"]*)"[^>]*>(.*?)</select>', form) if " selected" in body]
    return out


def set_fields(text):
    """The same, without the empty spare rule rows advanced adds and what is not the grant's."""
    return {k: v for k, v in fields(text) if k not in ("csrf", "mode", "was", "pick_as") and not (k.startswith("rule_") and k[-1] in "23")}


def test_a_new_grant_opens_in_basic_with_only_the_usual_choices(site):
    text = site.get("/grants/new").text
    assert 'name="mode" value="basic"' in text and 'name="to_mode" value="advanced">Advanced</button>' in text
    for shown in ('id="name"', 'id="description"', 'id="upstream"', 'id="secret"', 'name="allow_plain_http"', 'name="auth" value="bearer" checked',
                  'name="auth" value="api-key"', 'name="agent"', 'name="rules" value="read" checked', 'name="rules" value="write"',
                  'name="rules" value="readwrite"', ">from 1Password<", ">Test connection<"):
        assert shown in text, shown
    for hidden in ('id="ca"', 'id="header"', 'id="username"', 'id="forward"', 'name="auth" value="basic"', 'name="auth" value="custom"',
                   'name="rules" value="custom"', "<textarea", 'id="spec_url"', "More rule rows", "Look for it on the API"):
        assert hidden not in text, hidden
    wide = site.get("/grants/new?mode=advanced").text
    assert 'name="mode" value="advanced"' in wide and all(h in wide for h in ('id="ca"', 'id="forward"', "<textarea", 'id="spec_url"', "More rule rows"))


@pytest.mark.parametrize("rules,expect", [("read", [("read", ("GET /**", "HEAD /**"), "always")]),
                                          ("write", [("write", ("POST /**", "PUT /**", "PATCH /**", "DELETE /**"), "once")]),
                                          ("readwrite", [("read", ("GET /**", "HEAD /**"), "always"),
                                                         ("write", ("POST /**", "PUT /**", "PATCH /**", "DELETE /**"), "once")])])
def test_basic_saves_read_write_or_both(site, rules, expect):
    assert site.post("/grants/save", {**FORM, "rules": rules, "mode": "basic"}).status == 303
    assert [(r.name, r.match, r.longest) for r in site.store.api_grant("movies").rules] == expect
    again = site.get("/grants/edit?name=movies").text  # and it opens in basic again, with that choice ticked
    assert 'name="mode" value="basic"' in again and f'name="rules" value="{rules}" checked' in again


def test_switching_between_basic_and_advanced_changes_nothing(site):
    """Basic hides. It does not reset: what was set under advanced is carried, shown again, and saved as it was."""
    wide = site.post("/grants/form", {**ADVANCED, "mode": "advanced"}).text
    assert set_fields(wide) == ADVANCED
    narrow = site.post("/grants/form", [*fields(wide), ("to_mode", "basic")]).text
    assert 'name="mode" value="basic"' in narrow and "<textarea" not in narrow and 'id="ca"' not in narrow and 'id="header"' not in narrow
    assert "In a way set under Advanced, which is kept." in narrow and 'name="auth" value="bearer"' not in narrow
    assert "Keep this grant&#x27;s own rules (2), which are under Advanced" in narrow and 'name="rules" value="custom" checked' in narrow
    assert "list &lt;films&gt;" in narrow and "<films>" not in narrow  # a hidden field is still only text
    assert set_fields(narrow) == ADVANCED
    back = site.post("/grants/form", [*fields(narrow), ("to_mode", "advanced")]).text
    assert 'name="mode" value="advanced"' in back and set_fields(back) == ADVANCED
    # Saved from basic, it is the grant that advanced described.
    assert site.post("/grants/save", [(k, v) for k, v in fields(narrow) if k != "csrf"]).status == 303
    g = site.store.api_grant("movies")
    assert (g.ca, g.header, g.forward) == ("/etc/ssl/films.pem", "X-Token: {secret}", ("X-Trace", "X-Other"))
    assert [(r.name, r.match, r.longest) for r in g.rules] == [("list <films>", ("GET /api/v3/movie", "GET /api/v3/movie/*"), "timed"),
                                                              ("add", ("POST /api/v3/movie",), "once")]
    assert 'name="mode" value="advanced"' in site.get("/grants/edit?name=movies").text  # it uses what basic hides, so it opens there


def test_basic_replaces_a_grants_own_rules_only_when_the_owner_picks_another(site):
    narrow = site.post("/grants/form", {**ADVANCED, "auth": "bearer", "ca": "", "mode": "basic"}).text
    kept = [(k, v) for k, v in fields(narrow) if k != "csrf"]
    assert ("rules", "custom") in kept and 'name="auth" value="bearer" checked' in narrow
    assert site.post("/grants/save", [(k, "read" if k == "rules" else v) for k, v in kept]).status == 303
    assert [r.name for r in site.store.api_grant("movies").rules] == ["read"]


def test_the_mode_is_one_of_two(site):
    for odd in ("", "expert", "<script>"):
        text = site.post("/grants/form", {**FORM, "mode": odd, "to_mode": odd}).text
        assert 'name="mode" value="basic"' in text and "<script>" not in text


# --- the name is tidied, not sent back ---

@pytest.mark.parametrize("typed,kept", [("Radarr", "radarr"), ("  My Radarr!  ", "my-radarr"), ("Sonarr 4K (UHD)", "sonarr-4k-uhd"), ("api.v2", "api-v2"),
                                        ("-_lead", "lead"), ("under_score-dash", "under_score-dash"), ("Ünïcode Café", "ncode-caf"),
                                        ("x" * 80, "x" * 63), ("tab\there\nnow", "tab-here-now")])
def test_a_grants_name_is_made_lower_case_and_plain_as_it_is_saved(site, typed, kept):
    assert adminpages.tidy_name(typed) == kept
    assert site.post("/grants/save", {**FORM, "name": typed}).status == 303
    assert [g.name for g in site.store.api_grants()] == [kept]


def test_the_form_shows_the_name_as_it_will_be_kept(site):
    text = site.post("/grants/form", {**FORM, "name": "My Radarr"}).text
    assert 'id="name" name="name" value="my-radarr"' in text and 'autocapitalize="none"' in text
    assert "input#name { text-transform: lowercase; }" in admin.CSS
    # Nothing usable is still refused, with the reason, and a saved grant's name is never touched.
    a = site.post("/grants/save", {**FORM, "name": "!!!"})
    assert a.status == 400 and "Not saved" in a.text and site.store.api_grants() == []
    site.store.save_api_grant(MOVIES, "test")
    assert site.post("/grants/save", {**FORM, "was": "movies", "name": "Movies"}).status == 400  # not quietly taken for movies
    assert 'id="description" name="description" value="Radarr (movies)" spellcheck="false" autocomplete="off">' in site.get("/grants/edit?name=movies").text


def test_http_basic_authentication_is_not_offered_and_is_kept_where_a_grant_has_it(site):
    wide = site.get("/grants/new?mode=advanced").text
    assert "HTTP Basic" not in wide and 'value="basic"' not in wide.replace('name="to_mode" value="basic"', "") and 'id="username"' not in wide
    # A grant made in a file may use it. The form then shows it, so that saving the grant keeps it.
    g = Grant(name="old", upstream="https://old.example.com", secret="op://V/I/f", agents=("research",), basic=True, username="svc",
              rules=(Rule("read", ("GET /**", "HEAD /**"), "always"),))
    site.store.save_api_grant(g, "test")
    shown = site.get("/grants/edit?name=old").text
    assert 'name="auth" value="basic" checked> HTTP Basic authentication, with this user name:' in shown and 'id="username" name="username" value="svc"' in shown
    assert site.post("/grants/save", [(k, v) for k, v in fields(shown) if k != "csrf"]).status == 303 and site.store.api_grant("old") == g
    assert "kept as it is" not in site.get("/grants/new").text and "Basic shows the choices most grants need." in site.get("/grants/new").text
