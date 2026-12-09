"""The tools an agent has for APIs: `apis`, `api_call`, and API approvals in `approvals` and `revoke_my_approval`.

The tools decide nothing. `api_call` goes down the same socket a script would
use, so the grant, the owner's answer, the limits and the removal of the key
are the proxy's, and are the same.
"""
import asyncio
import base64
import json
import socket
import threading
from datetime import UTC, datetime

import pytest
from test_apiapprovals import ASSISTANT, OPEN, OTHER, RESEARCH, broker, op, setup
from test_proxy import GRANT, KEY, ME, Api, Env, api, echo_everywhere, ok  # noqa: F401 - api is a fixture

from credbroker import client, config, mcp_server
from credbroker.config import Agent
from credbroker.server import Broker

SECOND = GRANT.replace("apis.movies", "apis.shows").replace('agents = ["research"]', 'agents = ["assistant", "research"]')


def calling(env, *args, **kw):
    """client.api_call against the proxy's socket, as the MCP server makes it."""
    async def go(connect):
        return await asyncio.to_thread(client.api_call, *args, socket_path=str(env.tmp / "api.sock"), **kw)
    return env.run(go)


# --- apis ---

def test_apis_for_an_agent_with_no_grants_is_an_empty_list_not_an_error(tmp_path, api):
    """The story's own words."""
    env = Env(tmp_path, api)
    b = broker(env)
    assert op(b, OTHER, "apis") == {"ok": True, "socket": config.API_SOCKET_PATH, "port": None, "apis": []}
    env.store.remove_api_grant("movies", "test")
    assert op(b, RESEARCH, "apis")["apis"] == []


def test_apis_lists_what_the_agent_may_ask_for_and_what_is_allowed(tmp_path, api):
    both = 'agents = ["assistant", "research"]'
    env = setup(tmp_path, api, "always", "timed", toml=OPEN.replace('agents = ["research"]', both) + SECOND.replace('longest = "once"\n', ""))
    env.now[0] = datetime.now(UTC)
    b = Broker({ME: Agent("research", ME, api_port=9322), ME + 1: ASSISTANT}, {}, env.store)
    got = op(b, b.agents[ME], "apis")
    assert got["ok"] and got["port"] == 9322 and got["socket"] == config.API_SOCKET_PATH
    assert [a["name"] for a in got["apis"]] == ["movies", "shows"]
    movies = got["apis"][0]
    assert movies == {"name": "movies", "description": None, "rules": [
        {"name": "read", "calls": ["GET /api/**", "HEAD /api/**"], "longest": "always", "approval": None},
        {"name": "write", "calls": ["POST /api/items", "DELETE /api/items/*"], "longest": "always", "approval": None}]}
    env.get()                 # the owner says always for read
    env.get(method=b"POST")   # and an hour for write
    read, write = op(b, b.agents[ME], "apis")["apis"][0]["rules"]
    assert read["approval"] == {"kind": "always", "until": None}
    assert write["approval"]["kind"] == "timed" and write["approval"]["until"] > datetime.now(UTC).isoformat()
    # Another agent on the same grant sees the API, and its own approvals: none of research's.
    theirs = op(b, ASSISTANT, "apis")
    assert [a["name"] for a in theirs["apis"]] == ["movies", "shows"]
    assert all(r["approval"] is None for a in theirs["apis"] for r in a["rules"]) and theirs["port"] is None
    env.store.save_api_grant(env.store.api_grant("shows").__class__(**{**env.store.api_grant("shows").__dict__, "agents": ("research",)}), "test")
    assert [a["name"] for a in op(b, ASSISTANT, "apis")["apis"]] == ["movies"]  # and not an API it is not on


def test_apis_shows_no_key_no_reference_and_no_address(tmp_path, api):
    env = Env(tmp_path, api, toml=GRANT.replace("[[apis", 'description = "Radarr"\nforward = ["If-Match"]\n[[apis', 1))
    text = json.dumps(op(broker(env), RESEARCH, "apis"))
    g = env.store.api_grant("movies")
    for hidden in (KEY, g.secret, "test://", g.upstream, "127.0.0.1", str(api.port), g.header, "X-Api-Key", "{secret}"):
        assert hidden not in text, hidden
    assert '"description": "Radarr"' in text


# --- api_call ---

def test_a_call_from_the_tool_is_the_call_a_script_would_make(tmp_path, api):
    env = Env(tmp_path, api)
    got = calling(env, "movies", "GET", "/api/items/7", "page=2&q=a%20b", {"Accept": "application/json"}, "", "weekly report")
    assert got["ok"] and got["status"] == 200 and "body" in got and got["headers"]["content-type"] == "text/plain"
    sent = api.requests[0]
    assert sent.startswith(b"GET /api/items/7?page=2&q=a%20b HTTP/1.1\r\n") and b"accept: application/json" in sent.lower()
    assert b"x-api-key: " + KEY.encode() in sent.lower() and b"vouch-reason" not in sent.lower()
    (asked,) = env.asked
    assert (asked.method, asked.path, asked.query, asked.reason, asked.rule.name) == ("GET", "/api/items/7", "page=2&q=a%20b", "weekly report", "read")
    by_socket = env.get("/api/items/7?page=2&q=a%20b", extra=b"Accept: application/json\r\nVouch-Reason: weekly report\r\n")
    assert (by_socket[0], by_socket[2].decode()) == (got["status"], got["body"]) and api.requests[1] == sent


def test_a_body_is_sent_as_it_is(tmp_path, api):
    env = Env(tmp_path, api)
    got = calling(env, "movies", "POST", "/api/items", headers={"Content-Type": "application/json"}, body='{"title": "Dûne"}', reason="add it")
    assert got["status"] == 200
    assert api.requests[0].endswith(b'\r\n\r\n{"title": "D\xc3\xbbne"}') and b"content-length: 18\r\n" in api.requests[0].lower()
    assert env.asked[0].body == b'{"title": "D\xc3\xbbne"}'


def test_an_api_call_result_never_contains_the_secret(tmp_path):
    """The story's own words, with the echo endpoint from API 3: an API that hands back what it was sent."""
    api = Api(echo_everywhere)
    env = Env(tmp_path, api)
    got = calling(env, "movies", "GET", "/api/items", reason="list")
    assert got["status"] == 200 and KEY.encode() in api.requests[0]  # the API did get the key, and did send it back
    assert KEY not in json.dumps(got) and KEY[:-4] not in json.dumps(got)
    assert "x-echo" in got["headers"] and "x-api-key:" in got["body"].lower()
    binary = Api(lambda req: ok(b"\xff\xfe" + KEY.encode() + b"\x00"))
    (tmp_path / "2").mkdir()
    env = Env(tmp_path / "2", binary)
    got = calling(env, "movies", "GET", "/api/items")
    raw = base64.b64decode(got["body_base64"])
    assert "body" not in got and KEY.encode() not in raw and raw.startswith(b"\xff\xfe")


def test_what_the_proxy_refuses_the_tool_is_refused(tmp_path, api):
    env = Env(tmp_path, api)
    for args, status, code in ((("movies", "PUT", "/api/items/7"), 403, "not_allowed"), (("movies", "GET", "/other"), 403, "not_allowed"),
                               (("nothing", "GET", "/api/items"), 403, "no_grant"), (("movies", "GET", "/api/../admin"), 403, "not_allowed")):
        got = calling(env, *args)
        assert got["ok"] and got["status"] == status, (args, got)
        assert got["headers"]["vouch-error"] == code and json.loads(got["body"])["error"] == code
    assert api.requests == [] and env.keys.reads == 0
    # A key of the agent's own is not what the API is sent: the grant's is.
    for mine in ({"X-Api-Key": "agents-own-key"}, {"Authorization": "Bearer agents-own-key"}):
        assert calling(env, "movies", "GET", "/api/items", headers=mine)["status"] == 200
    assert len(api.requests) == 2 and all(b"agents-own-key" not in r and KEY.encode() in r for r in api.requests)


@pytest.mark.parametrize("said,status,code", [("deny", 403, "denied"), ("timeout", 504, "timeout")])
def test_a_no_from_the_phone_reaches_the_agent_as_a_no(tmp_path, api, said, status, code):
    env = setup(tmp_path, api, said)
    got = calling(env, "movies", "GET", "/api/items", reason="x")
    assert (got["status"], got["headers"]["vouch-error"]) == (status, code) and api.requests == []


@pytest.mark.parametrize("args,why", [
    (("Movies", "GET", "/x"), "api is a name"), (("movies/../x", "GET", "/x"), "api is a name"), (("", "GET", "/x"), "api is a name"),
    (("movies", "get", "/x"), "api is a name"), (("movies", "GET /x HTTP/1.1\r\nHost: shows", "/x"), "api is a name"),
    (("movies", "GET", "x"), "api is a name"), (("movies", "GET", "http://evil.example/x"), "api is a name"),
    (("movies", "GET", "/x", "", {"Host": "shows"}), "do not set Host"), (("movies", "GET", "/x", "", {"content-length": "0"}), "do not set content-length"),
    (("movies", "GET", "/x", "", {"Vouch-Reason": "a"}), "do not set Vouch-Reason"),
    (("movies", "GET", "/x", "", {"X-A": "1\r\nHost: shows"}), "Invalid header value"), (("movies", "GET", "/x", "", {"X A": "1"}), "not a header name"), (("movies", "GET", "/x", "", {"X-A: 1\r\nHost": "shows"}), "not a header name"),
    (("movies", "GET", "/x", "", {"": "1"}), "not a header name"),
    (("movies", "GET", "/x y"), "URL can't contain control characters"), (("movies", "GET", "/x", "a\r\nb"), "URL can't contain control characters"),
    (("movies", "GET", "/x", "", None, "", "why\r\nHost: shows"), "Invalid header value"),
    (("movies", "GET", "/x", 5), "every field is text"), (("movies", "GET", "/x", "", ["a"]), "every field is text"),
    (("movies", "GET", "/x", "", {"a": 1}), "every field is text"), (("movies", "GET", "/x", "", {}, b"bytes"), "every field is text"),
])
def test_a_call_that_is_not_one_request_is_not_sent(tmp_path, api, args, why):
    """Nothing an agent puts in a field becomes a second request line or a second Host."""
    env = Env(tmp_path, api)
    got = calling(env, *args)
    assert got["ok"] is False and got["error"] == "bad_request" and why in got["message"], got
    assert api.requests == [] and env.asked == []


def test_a_long_answer_is_cut_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "MAX_SHOWN", 10)
    api = Api(lambda req: ok("abé".encode() * 10))
    got = calling(Env(tmp_path, api), "movies", "GET", "/api/items")
    assert got["body"] == "abéabéab" and got["truncated"] == "the first 10 of 40 bytes. For all of it, make the call from a script"
    assert "truncated" not in calling(Env(tmp_path, Api(lambda req: ok(b"0123456789"))), "movies", "GET", "/api/items")


def test_no_broker_is_said_plainly(tmp_path):
    got = client.api_call("movies", "GET", "/x", socket_path=str(tmp_path / "none.sock"))
    assert got == {"ok": False, "error": "broker_unavailable", "message": "the credential broker is not running; tell whoever runs this machine"}
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(str(tmp_path / "dead.sock"))
        s.listen()
        threading.Thread(target=lambda: s.accept()[0].close(), daemon=True).start()
        got = client.api_call("movies", "GET", "/x", socket_path=str(tmp_path / "dead.sock"))
    assert got["ok"] is False and got["error"] == "no_answer"


# --- the MCP tools ---

def tools():
    return {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}


def test_the_tools_an_agent_is_offered():
    offered = tools()
    assert {"apis", "api_call", "approvals", "revoke_my_approval"} <= set(offered)
    assert not {"grant_approval", "approve", "all_approvals", "revoke_approval"} & set(offered)  # an agent can never grant one
    call = offered["api_call"]
    assert set(call.input_schema["required"]) == {"api", "method", "path", "reason"}
    assert set(call.input_schema["properties"]) == {"api", "method", "path", "reason", "query", "headers", "body"}
    for name, says in (("api_call", "never given it"), ("api_call", "write a script that calls the broker itself"), ("apis", "No key and no address"),
                       ("revoke_my_approval", "cannot grant an approval"), ("approvals", "rules of an API")):
        assert says in " ".join(offered[name].description.split()), name
    text = " ".join(mcp_server.INSTRUCTIONS.split())
    for says in ("curl --unix-socket /run/credbroker/api.sock http://radarr/api/v3/movie", "http://127.0.0.1:<port>/<api name>/<path>",
                 "From a script, do not use these tools", "you are never given a key", "Send no key and no Authorization header"):
        assert says in text, says


def test_the_tools_pass_on_what_they_are_given_and_nothing_more(monkeypatch, tmp_path, api):
    sent = []

    def fake(op, **args):
        sent.append((op, args))
        return {"ok": True}
    monkeypatch.setattr(mcp_server, "call", fake)
    run = asyncio.run
    assert run(mcp_server.apis()) == {"ok": True}
    run(mcp_server.approvals())
    run(mcp_server.revoke_my_approval(login="Example"))
    run(mcp_server.revoke_my_approval(api="movies", rule="read"))
    run(mcp_server.revoke_approval("research", api="movies", rule="read"))
    run(mcp_server.revoke_approval("research", login="Example"))
    assert sent == [("apis", {}), ("approvals", {}), ("revoke", {"login": "Example"}), ("revoke", {"api": "movies", "rule": "read"}),
                    ("revoke", {"agent": "research", "api": "movies", "rule": "read"}), ("revoke", {"agent": "research", "login": "Example"})]
    for bad in ({"api": "movies"}, {"rule": "read"}, {"login": "Example", "api": "movies", "rule": "read"}):
        assert run(mcp_server.revoke_my_approval(**bad))["error"] == "bad_request"
        assert run(mcp_server.revoke_approval("research", **bad))["error"] == "bad_request"
    assert len(sent) == 6  # and never an agent's name on its own revoke: the broker takes the caller's

    env = Env(tmp_path, api)
    monkeypatch.setattr(client, "API_SOCKET_PATH", str(tmp_path / "api.sock"))
    monkeypatch.setattr(client.api_call, "__defaults__", (*client.api_call.__defaults__[:-1], str(tmp_path / "api.sock")))

    async def go(connect):
        return await mcp_server.api_call("movies", "GET", "/api/items", "list them", query="page=2", headers={"Accept": "text/plain"})
    got = env.run(go)
    assert got["status"] == 200 and api.requests[0].startswith(b"GET /api/items?page=2 HTTP/1.1") and env.asked[0].reason == "list them"


def test_an_agent_ends_its_own_standing_approval_and_cannot_end_another_agents(tmp_path, api, monkeypatch):
    """The story's own words, through the tool: what the tool sends is what the broker is asked, as the caller."""
    env = setup(tmp_path, api, "always")
    env.now[0] = datetime.now(UTC)
    env.get()
    b = broker(env)
    who = [OTHER]
    monkeypatch.setattr(mcp_server, "_ask", lambda name, **args: b.ops[name](who[0], args))
    listed = asyncio.run(mcp_server.approvals())
    assert listed["api"] == []  # another agent does not even see it
    assert asyncio.run(mcp_server.revoke_my_approval(api="movies", rule="read")) == {"ok": False, "error": "not_found"}
    assert op(b, OTHER, "revoke", agent="research", api="movies", rule="read") == {"ok": False, "error": "not_admin"}
    assert len(env.store.api_approvals("research")) == 1 and env.get()[0] == 200 and len(env.phone.asked) == 1  # still in force
    who[0] = RESEARCH
    assert [(a["api"], a["rule"], a["kind"]) for a in asyncio.run(mcp_server.approvals())["api"]] == [("movies", "read", "always")]
    assert asyncio.run(mcp_server.revoke_my_approval(api="movies", rule="read")) == {"ok": True, "revoked": 1}
    assert env.store.api_approvals() == [] and env.get()[0] == 200 and len(env.phone.asked) == 2  # asked again
    # There is no operation that grants one.
    assert not [name for name in b.ops if "grant" in name or "approve" in name or "allow" in name]


@pytest.mark.parametrize("whoami", [{"ok": True, "agent": "research", "admin": False}, {"ok": True, "agent": "research"},
                                    {"ok": True, "admin": "true"}, OSError("no broker")])
def test_the_tools_that_act_on_other_agents_are_not_offered_to_an_agent_that_is_not_an_admin(monkeypatch, whoami):
    def call(op, **args):
        if isinstance(whoami, Exception):
            raise whoami
        return whoami
    ran = []
    monkeypatch.setattr(mcp_server, "call", call)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda: ran.append(True))
    mcp_server.main()
    assert ran == [True] and not {"all_approvals", "revoke_approval"} & set(tools())


def test_the_command_line_lists_apis():
    assert client.parse(["apis"]) == ("apis", {}) and "credbroker apis" in client.USAGE
