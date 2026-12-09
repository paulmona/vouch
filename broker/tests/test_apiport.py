"""An agent's own TCP port: the same proxy as the socket, for clients that take only a base URL.

A port cannot say who is calling, so the port is the identity. That holds only
while nobody else can connect to it, which is the port guard's work and is
checked again by the broker on every connection.
"""
import asyncio
import getpass
import grp
import logging
import os
import re
import socket
import subprocess
from pathlib import Path

import pytest
from test_admin import free_port
from test_proxy import GRANT, KEY, ME, Env, FakeStore, answer, api, refused  # noqa: F401 - api is a fixture

from credbroker import cdp, config, net
from credbroker.config import AdminPage, Agent

BROWSER = Path(__file__).parents[2] / "browser"
SH = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


class PortEnv(Env):
    """The proxy on a TCP port as well as its socket. `state` is the port guard's record."""

    def __init__(self, tmp_path, api=None, uid=ME, covered=True, peer_uid=net.peer_uid, **kw):
        self.agent = Agent(name="research", uid=uid)
        super().__init__(tmp_path, api, agents={uid: self.agent}, **kw)
        self.port, self.peer_uid = free_port(), peer_uid
        self.state = tmp_path / "guarded"
        if covered:
            self.cover()

    def cover(self, text=None):
        self.state.write_text(f"9222 {self.agent.uid}\n{self.port} {self.agent.uid}\n" if text is None else text)

    def on_port(self, *raws: bytes, source="127.0.0.1"):
        """Each request sent to the port on its own connection: the answers, or b"" where there was none."""
        async def go():
            server = await self.proxy.serve_port(self.agent, self.port, lambda: cdp.guarded(self.port, self.agent.uid, str(self.state)),
                                                 self.peer_uid)
            self.listening = [s.getsockname() for s in server.sockets]
            out = []
            try:
                for raw in raws:
                    try:
                        r, w = await asyncio.open_connection("127.0.0.1", self.port, local_addr=(source, 0))
                        w.write(raw.replace(b"PORT", str(self.port).encode()))
                        await w.drain()
                        out.append(await asyncio.wait_for(r.read(-1), 20))
                        w.close()
                    except ConnectionError:
                        out.append(b"")
                return out
            finally:
                server.close()
        return asyncio.run(go())

    def port_get(self, path="/movies/api/items", extra=b"", method=b"GET", body=b"", host=b"127.0.0.1:PORT"):
        length = b"Content-Length: %d\r\n" % len(body) if body else b""
        (data,) = self.on_port(method + b" " + path.encode() + b" HTTP/1.1\r\nHost: " + host + b"\r\n" + extra + length + b"\r\n" + body)
        return answer(data) if data else (0, {}, b"")


# --- the same as the socket ---

SAME = [
    (b"GET", "/api/items", b"", b""),
    (b"GET", "/api/items/7?page=2&q=a%20b", b"Accept: application/json\r\nVouch-Reason: weekly report\r\n", b""),
    (b"HEAD", "/api/items", b"", b""),
    (b"POST", "/api/items", b"Content-Type: application/json\r\n", b'{"title": "Dune"}'),
    (b"DELETE", "/api/items/7", b"", b""),
    (b"PUT", "/api/items/7", b"", b"{}"),                                   # no rule allows it
    (b"GET", "/other", b"", b""),                                           # nor that path
    (b"GET", "/api/../admin", b"", b""),
    (b"GET", "/api/%2e%2e/admin", b"", b""),
    (b"GET", "/api//items", b"", b""),
    (b"GET", "/api/items?x=\x7f", b"", b""),
    (b"GET", "/api/items", b"X-Api-Key: mine\r\n", b""),
    (b"GET", "/api/items", b"X_Api_Key: mine\r\n", b""),
    (b"GET", "/api/items", b"Vouch-Reason: a\r\nVouch-Reason: b\r\n", b""),
]


@pytest.mark.parametrize("method,path,extra,body", SAME, ids=[f"{m.decode()} {p[:24]}" for m, p, _, _ in SAME])
def test_a_request_on_the_port_and_the_same_request_on_the_socket_behave_the_same(tmp_path, api, method, path, extra, body):
    """The story's own words. The answer, the refusal, what the API was sent and what the owner was asked: all the same."""
    env = PortEnv(tmp_path, api)
    by_socket = env.get(path, extra=extra, method=method, body=body)
    sent, asked = list(api.requests), [(c.method, c.path, c.query, c.reason, c.rule.name, c.body) for c in env.asked]
    api.requests.clear()
    env.asked.clear()
    by_port = env.port_get("/movies" + path, extra=extra, method=method, body=body)
    assert by_port == by_socket and by_port[0] != 0
    assert api.requests == sent and [(c.method, c.path, c.query, c.reason, c.rule.name, c.body) for c in env.asked] == asked
    assert all(KEY.encode() not in part for part in (by_port[2], repr(by_port[1]).encode()))


def test_the_api_is_named_by_the_first_part_of_the_path(tmp_path, api):
    env = PortEnv(tmp_path, api, toml=GRANT.replace('"GET /api/**"', '"GET /api/**", "GET /"'))
    assert env.port_get("/movies/api/items")[0] == 200 and api.requests[-1].startswith(b"GET /api/items HTTP/1.1")
    assert env.port_get("/movies")[0] == 200 and api.requests[-1].startswith(b"GET / HTTP/1.1")
    assert env.port_get("/movies/")[0] == 200 and api.requests[-1].startswith(b"GET / HTTP/1.1")
    assert env.port_get("/movies?page=2")[0] == 200 and api.requests[-1].startswith(b"GET /?page=2 HTTP/1.1")
    assert env.port_get("/movies/api/movies/1")[0] == 200 and api.requests[-1].startswith(b"GET /api/movies/1 HTTP/1.1")
    n = len(api.requests)
    for path in ("/", "/api/items", "/Movies/api/items", "//movies/api/items", "/movies%2Fapi/items", "/%6dovies/api/items", "/movies;x/api/items",
                 "/other/api/items", "/?movies/api/items", "/.."):
        refused(env.port_get(path), 403, "no_grant")
    for path in ("http://evil.example/movies/api/items", "movies/api/items", "*"):
        assert env.port_get(path)[0] == 400
    assert len(api.requests) == n
    assert env.port_get("/movies/api/items", host=b"localhost:PORT")[0] == 200


def test_the_host_header_does_not_name_the_api_on_a_port(tmp_path, api):
    env = PortEnv(tmp_path, api)
    for host in (b"movies", b"movies:PORT", b"evil.example", b"evil.example:PORT", b"127.0.0.1", b"127.0.0.1:1", b"[::1]:PORT", b""):
        got = env.port_get("/movies/api/items", host=host)
        refused(got, 400, "bad_request")
        assert b"http://127.0.0.1:%d/" % env.port in got[2]
    assert api.requests == [] and env.asked == []


@pytest.mark.parametrize("header", [b"Origin: http://evil.example", b"Origin: http://127.0.0.1:PORT", b"Origin: null", b"Sec-Fetch-Site: cross-site",
                                    b"Sec-Fetch-Site: same-origin", b"Sec-Fetch-Site: none", b"Sec-Fetch-Mode: no-cors", b"Sec-Fetch-Dest: image",
                                    b"sec-fetch-site: cross-site"])
def test_a_request_a_browser_made_for_a_web_page_is_refused(tmp_path, api, header):
    """The agent's own browser runs as the agent. A page in it must not be able to spend a standing approval."""
    env = PortEnv(tmp_path, api)
    for method in (b"GET", b"POST"):
        refused(env.port_get("/movies/api/items", extra=header + b"\r\n", method=method), 403, "not_allowed")
    assert api.requests == [] and env.asked == [] and env.keys.checks == 0
    assert env.get("/api/items", extra=header + b"\r\n")[0] == 200  # the socket, which no web page can reach, is as it was


# --- who may connect ---

def test_the_agent_reaches_its_own_port_and_it_listens_on_this_machine_only(tmp_path, api, caplog):
    caplog.set_level(logging.INFO)
    env = PortEnv(tmp_path, api)
    status, headers, body = env.port_get()
    assert status == 200 and len(api.requests) == 1 and b"x-api-key" in api.requests[0].lower()
    assert env.listening == [("127.0.0.1", env.port)]
    assert "research api movies GET '/api/items' -> 200" in caplog.text


def test_another_unix_user_on_the_machine_is_refused(tmp_path, api, caplog):
    """The story's own words, by the broker's own check: the kernel says whose socket is calling.
    This test's user is not the agent, whatever the guard's record says."""
    env = PortEnv(tmp_path, api, uid=ME + 1)
    got = env.on_port(b"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n", b"", b"GET / HTTP/1.1\r\n\r\n")
    assert got == [b"", b"", b""]  # not a byte: no status, no error that says an agent's port is here
    assert api.requests == [] and env.asked == [] and env.keys.checks == 0
    assert caplog.text.count(f"a connection to API port {env.port} from uid {ME} was dropped") == 3


@pytest.mark.parametrize("says", [None, 0, ME + 7, -1])
def test_a_caller_the_kernel_does_not_vouch_for_is_dropped(tmp_path, api, says, caplog):
    env = PortEnv(tmp_path, api, peer_uid=lambda sock: says)
    assert env.on_port(b"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n") == [b""]
    assert api.requests == [] and "was dropped" in caplog.text
    assert ("could not be told" in caplog.text) == (says is None)


def test_the_kernels_table_names_the_caller(tmp_path):
    """net.peer_uid on a real connection, from a second loopback address too, and on tables that do not have it."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        for source in ("127.0.0.1", "127.0.0.2"):
            with socket.socket() as client:
                client.bind((source, 0))
                client.connect(listener.getsockname())
                accepted, _ = listener.accept()
                with accepted:
                    assert net.peer_uid(accepted) == ME
                    theirs, ours = client.getsockname()[1], listener.getsockname()[1]
                    hexed = "0100007F" if source == "127.0.0.1" else "0200007F"
                    row = "   0: {}:{:04X} 0100007F:{:04X} 01 00000000:00000000 00:00000000 00000000  {} 0 1 1 0\n"
                    table = tmp_path / "tcp"
                    table.write_text("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                                     + row.format(hexed, theirs, ours, 1234) + row.format("0100007F", ours, theirs, 999))
                    assert net.peer_uid(accepted, str(table)) == 1234
                    table.write_text(row.format(hexed, theirs + 1, ours, 1234))
                    assert net.peer_uid(accepted, str(table)) is None                      # no such connection
                    table.write_text(row.format(hexed, theirs, ours, 1234) + row.format(hexed, theirs, ours, 5678))
                    assert net.peer_uid(accepted, str(table)) is None                      # two answers is no answer
                    table.write_text(row.format(hexed, theirs, ours, "paul") + "short row\n")
                    assert net.peer_uid(accepted, str(table)) is None
                    assert net.peer_uid(accepted, str(tmp_path / "missing")) is None
            with socket.socket() as closed:
                assert net.peer_uid(closed) is None


# --- the guard ---

@pytest.mark.parametrize("state", [None, "", "# nothing\n", "9222 UID\n", "PORT OTHER\n", "PORT\n", "UID PORT\n", "1PORT UID\n", "PORT UID1\n"])
def test_with_the_guard_unloaded_the_port_answers_nothing_and_the_log_says_why(tmp_path, api, state, caplog):
    """The story's own words. The guard's record is missing, empty, or names this port for someone else."""
    env = PortEnv(tmp_path, api, covered=False)
    if state is not None:
        env.cover(state.replace("PORT", str(env.port)).replace("OTHER", str(ME + 1)).replace("UID", str(ME)))
    raw = b"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n"
    # The last one connects and only listens: it must hear nothing at all, not even a refusal.
    assert env.on_port(raw, raw, b"") == [b"", b"", b""]
    assert api.requests == [] and env.asked == [] and env.keys.checks == 0
    said = [r.getMessage() for r in caplog.records if "is not served" in r.getMessage()]
    assert len(said) == 1 and said[0].startswith(f"research: API port {env.port} is not served: the port guard does not restrict it")
    assert f"sudo browser/setup research:<browser port>:{env.port}" in said[0]  # said once, not once a connection


def test_the_port_is_served_as_soon_as_the_guard_covers_it_and_stops_when_it_does_not(tmp_path, api, caplog):
    caplog.set_level(logging.INFO)
    env = PortEnv(tmp_path, api, covered=False)
    raw = b"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n"

    async def go():
        server = await env.proxy.serve_port(env.agent, env.port, lambda: cdp.guarded(env.port, ME, str(env.state)))
        out = []

        async def ask():
            try:
                r, w = await asyncio.open_connection("127.0.0.1", env.port)
                w.write(raw.replace(b"PORT", str(env.port).encode()))
                data = await asyncio.wait_for(r.read(-1), 10)
                w.close()
                out.append(answer(data)[0] if data else 0)
            except ConnectionError:
                out.append(0)
        try:
            await ask()
            env.cover()          # sudo vouch-cdp-guard load, with the broker still running
            await ask()
            env.state.unlink()   # and the record gone again
            await ask()
            await ask()
        finally:
            server.close()
        return out
    assert asyncio.run(go()) == [0, 200, 0, 0] and len(api.requests) == 1
    assert caplog.text.count("is not served") == 2 and caplog.text.count("restricted by the port guard again, and served") == 1


def test_a_machine_that_guards_its_ports_another_way_turns_the_check_off(tmp_path, api):
    """CREDBROKER_GUARD_STATE empty, as for the browser port. The kernel's word on who is calling still stands."""
    env = PortEnv(tmp_path, api, covered=False)
    assert cdp.guarded(env.port, ME, "") is True

    async def go(agent):
        server = await env.proxy.serve_port(agent, env.port, lambda: cdp.guarded(env.port, agent.uid, ""))
        try:
            r, w = await asyncio.open_connection("127.0.0.1", env.port)
            w.write(f"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:{env.port}\r\n\r\n".encode())
            try:
                data = await asyncio.wait_for(r.read(-1), 10)
            except ConnectionError:
                data = b""
            w.close()
            return data
        finally:
            server.close()
    assert answer(asyncio.run(go(env.agent)))[0] == 200
    assert asyncio.run(go(Agent(name="research", uid=ME + 1))) == b""


def test_the_port_counts_toward_the_same_limits_as_the_socket(tmp_path, api, monkeypatch):
    from credbroker import proxy
    monkeypatch.setattr(proxy, "MAX_PER_AGENT", 1)
    env = PortEnv(tmp_path, api)

    async def client(connect):
        held, _w = await connect()  # one open on the socket, saying nothing
        server = await env.proxy.serve_port(env.agent, env.port, lambda: True)
        try:
            await asyncio.sleep(0.05)
            r, w = await asyncio.open_connection("127.0.0.1", env.port)
            w.write(f"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:{env.port}\r\n\r\n".encode())
            data = await asyncio.wait_for(r.read(-1), 10)
            w.close()
            _w.close()
            return data
        finally:
            server.close()
    refused(answer(env.run(client)), 429, "busy")


# --- the settings ---

def load(tmp_path, text):
    (tmp_path / "config.toml").write_text(text.replace("ME", getpass.getuser()))
    return config.load(tmp_path / "config.toml")


def test_api_port_in_the_config(tmp_path):
    c = load(tmp_path, "[agents.ME]\ncdp_port = 9222\napi_port = 9322\n[agents.daemon]\napi_port = 9323\n")
    assert c.agents[ME].api_port == 9322 and c.agents[ME].cdp_port == 9222
    assert {a.name: a.api_port for a in c.agents.values()} == {getpass.getuser(): 9322, "daemon": 9323}
    assert load(tmp_path, "[agents.ME]\ncdp_port = 9222\n").agents[ME].api_port is None
    assert load(tmp_path, "[agents.ME]\napi_port = 8377\n[admin]\nenabled = false\n").agents[ME].api_port == 8377
    assert load(tmp_path, '[agents.ME]\napi_port = 8377\n[admin]\nlisten = "127.0.0.1:9000"\n').agents[ME].api_port == 8377


@pytest.mark.parametrize("text,why", [
    ("[agents.ME]\napi_port = 9322\n[agents.daemon]\napi_port = 9322\n", "api_port 9322 is already agents"),
    ("[agents.ME]\ncdp_port = 9322\napi_port = 9322\n", "api_port 9322 is already agents.[a-z0-9_-]+.cdp_port"),
    ("[agents.ME]\napi_port = 9222\n[agents.daemon]\ncdp_port = 9222\n", "api_port 9222 is already agents.daemon.cdp_port"),
    ("[agents.daemon]\ncdp_port = 9222\n[agents.ME]\napi_port = 9222\n", "api_port 9222 is already agents.daemon.cdp_port"),
    ("[agents.ME]\napi_port = 8377\n", "api_port 8377 is already the admin page"),
    ('[agents.ME]\napi_port = 9000\n[admin]\nlisten = "127.0.0.1:9000"\n', "already the admin page"),
    ("[agents.ME]\napi_port = 80\n", "between 1024 and 65535"), ("[agents.ME]\napi_port = 0\n", "between 1024 and 65535"),
    ("[agents.ME]\napi_port = 65536\n", "between 1024 and 65535"), ("[agents.ME]\napi_port = -9322\n", "between 1024 and 65535"),
    ('[agents.ME]\napi_port = "9322"\n', "whole number"), ("[agents.ME]\napi_port = true\n", "whole number"),
    ("[agents.ME]\napi_port = 9322.0\n", "whole number"), ("[agents.ME]\napi_ports = [9322]\n", "unknown field"),
])
def test_an_api_port_that_is_not_one_agents_alone_is_refused(tmp_path, text, why):
    with pytest.raises(ValueError, match=why):
        load(tmp_path, text)


def test_the_example_config_explains_the_port():
    text = (Path(__file__).parent.parent / "config.example.toml").read_text()
    assert "api_port" in text and "browser/setup" in text


# --- the broker starts them ---

def test_the_broker_serves_each_agents_port_and_checks_the_guard(tmp_path, api, monkeypatch, caplog):
    from credbroker import server
    caplog.set_level(logging.INFO)
    Env(tmp_path, api)
    port, unguarded, taken = free_port(), free_port(), free_port()
    cfg = config.Config({ME: Agent(name="research", uid=ME, api_port=port), ME + 1: Agent(name="other", uid=ME + 1, api_port=unguarded),
                         ME + 2: Agent(name="third", uid=ME + 2, api_port=taken), ME + 3: Agent(name="plain", uid=ME + 3)},
                        admin=AdminPage(enabled=False))
    (tmp_path / "guarded").write_text(f"{port} {ME}\n{taken} {ME + 2}\n")
    monkeypatch.setattr(server.config, "load", lambda: cfg)
    monkeypatch.setattr("credbroker.bootstrap.load_secrets", lambda: {})
    monkeypatch.setattr(server.stores, "load", lambda ctx: {"test": FakeStore()})
    for name, value in (("DB_PATH", "b.db"), ("SOCKET_PATH", "b.sock"), ("API_SOCKET_PATH", "api.sock"), ("VOUCH_SOCKET", "vouch.sock"),
                        ("GUARD_STATE", "guarded")):
        monkeypatch.setattr(server.config, name, str(tmp_path / value))
    monkeypatch.setattr(server.grp, "getgrnam", lambda name: grp.getgrgid(os.getgid()))

    async def ask(p):
        try:
            r, w = await asyncio.open_connection("127.0.0.1", p)
            w.write(f"GET /movies/api/items HTTP/1.1\r\nHost: 127.0.0.1:{p}\r\n\r\n".encode())
            data = await asyncio.wait_for(r.read(-1), 10)
            w.close()
            return answer(data) if data else (0, {}, b"")
        except ConnectionError:
            return (0, {}, b"")

    async def go():
        with socket.socket() as squatter:
            squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            squatter.bind(("127.0.0.1", taken))
            squatter.listen()
            task = asyncio.create_task(server.run())
            while not (tmp_path / "api.sock").exists() and not task.done():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            out = [await ask(port), await ask(unguarded)]
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), 1).close()  # closed with the broker
        return out
    mine, other = asyncio.run(go())
    refused(mine, 503, "approval_unavailable")  # the whole way to the phone, which nobody answers in this test
    assert other == (0, {}, b"") and api.requests == []
    assert f"research: API calls on 127.0.0.1:{port}" in caplog.text
    assert f"other: API port {unguarded} is not served: the port guard does not restrict it to this agent ({tmp_path / 'guarded'})" in caplog.text
    assert caplog.text.count(f"API port {unguarded} is not served") == 1  # at start, and not again for the connection
    assert f"third: API port {taken} did not start: OSError" in caplog.text


# --- the port guard and setup ---

def rules(tmp_path, ports: str):
    f = tmp_path / "ports"
    f.write_text(ports)
    return subprocess.run([BROWSER / "cdp-guard", "print"], env={**SH, "VOUCH_BROWSER_PORTS": str(f), "VOUCH_BROKER_USER": "daemon"},
                          capture_output=True, text=True)


def recorded(text: str) -> list[str]:
    """What `load` would write to /run/vouch-browser/guarded for these rules, by the script's own sed."""
    (expr,) = re.findall(r"sed -n '(s/[^']+/p)' <<<\"\$text\"", (BROWSER / "cdp-guard").read_text())
    return subprocess.run(["sed", "-n", expr], input=text, capture_output=True, text=True, check=True).stdout.split("\n")[:-1]


def test_the_guard_lets_only_the_agent_reach_its_api_port(tmp_path):
    r = rules(tmp_path, "# agents\nroot 9222 9322\nbin - 9323\nsys 9224\n")
    lines = [line.strip() for line in r.stdout.splitlines()]
    assert r.returncode == 0 and r.stderr == ""
    # The browser's port: the agent and the broker, which types into it. The API port: the agent alone.
    assert 'oifname "lo" tcp dport 9222 meta skuid { 0, 1 } accept' in lines and 'oifname "lo" tcp dport 9322 meta skuid { 0 } accept' in lines
    assert 'oifname "lo" tcp dport 9323 meta skuid { 2 } accept' in lines and 'oifname "lo" tcp dport 9224 meta skuid { 3, 1 } accept' in lines
    for port in (9222, 9322, 9323, 9224):  # each closed to everyone else, after its own accept
        accept = next(i for i, line in enumerate(lines) if f"dport {port} meta skuid" in line)
        assert lines.index(f'oifname "lo" tcp dport {port} counter reject with tcp reset') > accept
    assert sum("accept" in line and "skuid" in line for line in lines) == 4 and r.stdout.count("reject with tcp reset") == 4
    assert recorded(r.stdout) == ["9222 0", "9322 0", "9323 2", "9224 3"]


def test_a_port_listed_twice_is_one_agents_and_the_record_says_so(tmp_path):
    """The first rule for a port decides. A second agent on it would be recorded as allowed and never be,
    and the broker would serve the port as an agent the guard does not keep the first one away from."""
    r = rules(tmp_path, "root 9222 9322\nbin 9223 9322\nsys 9322\ndaemon 9225 9222\nsync 9226 9326\n")
    assert r.returncode != 0 and r.stderr.count("is listed twice") == 3
    assert recorded(r.stdout) == ["9222 0", "9322 0", "9226 4", "9326 4"]
    assert "dport 9223" not in r.stdout and "dport 9225" not in r.stdout  # a skipped line records nothing: its ports are refused by their users


@pytest.mark.parametrize("line,says", [("root 9222 80", "bad port for root: 80"), ("root 9222 api", "bad port for root: api"),
                                       ("root 9222 70000", "bad port for root: 70000"), ("root -", "no port for root"),
                                       ("root - -", "bad port for root: -"), ("root", "no port for root")])
def test_a_line_with_a_bad_api_port_is_skipped_and_the_rest_still_load(tmp_path, line, says):
    r = rules(tmp_path, f"{line}\nbin 9223 9323\n")
    assert r.returncode != 0 and says in r.stderr
    assert recorded(r.stdout) == ["9223 2", "9323 2"]


def test_a_user_that_does_not_exist_has_both_ports_closed_to_everyone(tmp_path):
    r = rules(tmp_path, "no-such-user 9222 9322\nroot 9223\n")
    assert r.returncode != 0 and "dport 9322 meta skuid" not in r.stdout and "dport 9222 meta skuid" not in r.stdout
    assert "tcp dport 9322 counter reject" in r.stdout and "tcp dport 9222 counter reject" in r.stdout
    assert recorded(r.stdout) == ["9223 0"]


def setup(function: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/bash", "-c", 'source "$1"; shift; "$@"', "_", str(BROWSER / "setup"), function, *args],
                          env=SH, capture_output=True, text=True)


@pytest.mark.parametrize("arg,line", [("research:9222", "research 9222 -"), ("research:9222:9322", "research 9222 9322"),
                                      ("reports::9323", "reports - 9323"), ("a_b-c:9999:65535", "a_b-c 9999 65535"),
                                      ("research:9222:1024", "research 9222 1024")])
def test_setup_takes_an_api_port_beside_the_browser_port(arg, line):
    r = setup("parse_agent", arg)
    assert (r.returncode, r.stdout.strip(), r.stderr) == (0, line, "")


@pytest.mark.parametrize("arg,why", [
    ("research", "not USER:PORT"), ("research:", "no port given"), ("research::", "not USER:PORT"), (":9222", "not USER:PORT"),
    ("research:9222:", "not USER:PORT"), ("research:9222:9322:9422", "not USER:PORT"), ("research:abc", "not USER:PORT"),
    ("Research:9222", "not USER:PORT"), ("research:9222:-1", "not USER:PORT"), ("research:9221", "browser port from 9222 to 9999"),
    ("research:10000:9322", "browser port from 9222 to 9999"), ("research:9222:80", "API port from 1024 to 65535"),
    ("research:9222:65536", "API port from 1024 to 65535"), ("research::0", "API port from 1024 to 65535"),
    ("research:9222:9222", "must differ"), ("research:9222 9322", "not USER:PORT"), ("research:9222:9322\nroot:9223", "not USER:PORT"),
])
def test_setup_refuses_what_is_not_an_agent_and_its_ports(arg, why):
    r = setup("parse_agent", arg)
    assert r.returncode == 1 and r.stdout == "" and why in r.stderr


def test_setup_finds_who_already_has_a_port_in_either_column(tmp_path):
    ports = tmp_path / "ports"
    ports.write_text("# One agent per line\nresearch 9222 9322\nreports - 9323\nassistant 9223\n")
    def who(port, user):
        return setup("port_owner", port, str(ports), user).stdout.strip()
    assert who("9322", "assistant") == "research" and who("9222", "assistant") == "research" and who("9323", "assistant") == "reports"
    assert who("9223", "research") == "assistant"
    assert who("9322", "research") == "" and who("9400", "research") == "" and who("-", "research") == "reports"
    assert who("One", "research") == ""  # a comment is nobody's


def test_chrome_start_reads_no_browser_port_for_an_agent_that_has_only_an_api_port(tmp_path):
    ports = tmp_path / "ports"
    ports.write_text(f"{getpass.getuser()} - 9323\n")
    r = subprocess.run([BROWSER / "chrome-start"], env={**SH, "VOUCH_BROWSER_PORTS": str(ports), "USER": getpass.getuser(), "HOME": str(tmp_path)},
                       capture_output=True, text=True, timeout=20)
    assert r.returncode != 0 and f"no port for {getpass.getuser()}" in r.stderr and "9323" not in r.stderr


def test_the_docs_show_the_port():
    for path in (BROWSER / "README.md", Path(__file__).parent.parent / "README.md"):
        text = path.read_text()
        assert "api_port" in text and "9322" in text, path
