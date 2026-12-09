import dataclasses
import io
import json
import os
import sqlite3

import pytest

from credbroker import grantcli, grants
from credbroker.config import GrantChanges
from credbroker.grantchanges import Changes
from credbroker.grantcli import Refused
from credbroker.grants import GrantError, PathError, check, find_rule, parse, rule_hash, segments
from credbroker.store import Store
from credbroker.stores import SecretError

TOML = '''
[apis.movies]
description = "Movies"
upstream    = "https://movies.example.com:7878"
secret      = "vault://kv/apis/movies#token"
header      = "X-Api-Key: {secret}"
agents      = ["research"]

[[apis.movies.rules]]
name    = "read"
match   = ["GET /api/v3/**"]

[[apis.movies.rules]]
name    = "change movies"
match   = ["POST /api/v3/movie", "PUT /api/v3/movie/*", "DELETE /api/v3/movie/*"]
longest = "timed"
'''


def no_dns(host):
    raise AssertionError(f"looked up {host}")


def table(**over):
    d = {"upstream": "https://movies.example.com", "secret": "op://Agents/Movies/token", "header": "Authorization: Bearer {secret}",
         "agents": ["research"], "rules": [{"name": "read", "match": ["GET /**"]}]}
    d.update(over)
    return {k: v for k, v in d.items() if v is not ...}


def bad(says, **over):
    with pytest.raises(GrantError, match=says):
        check("movies", table(**over), no_dns)


@pytest.fixture
def movies():
    return parse(TOML, no_dns)[0]


# --- the path matcher ---

@pytest.mark.parametrize("method,path,rule", [
    ("GET", "/api/v3/movie", "read"),
    ("GET", "/api/v3", "read"),              # ** is any number of parts, none included
    ("GET", "/api/v3/", "read"),
    ("GET", "/api/v3/movie/12/files", "read"),
    ("GET", "/api/v33/movie", None),
    ("GET", "/API/v3/movie", None),          # paths are case sensitive
    ("HEAD", "/api/v3/movie", None),
    ("POST", "/api/v3/movie", "change movies"),
    ("POST", "/api/v3/movie/", None),         # a trailing slash is another path
    ("PUT", "/api/v3/movie/12", "change movies"),
    ("PUT", "/api/v3/movie", None),           # * is exactly one part
    ("PUT", "/api/v3/movie/", None),          # and not an empty one
    ("DELETE", "/api/v3/movie/12/files", None),
    ("DELETE", "/api/v3/movie/a%20b", "change movies"),
    ("delete", "/api/v3/movie/12", "change movies"),  # methods match in any case
    ("DeLeTe", "/api/v3/movie/12", "change movies"),
    ("TRACE", "/api/v3/movie", None),
    ("CONNECT", "/api/v3/movie", None),
    ("", "/api/v3/movie", None),
])
def test_which_rule_covers_a_call(movies, method, path, rule):
    found = find_rule(movies, method, path)
    assert (found and found.name) == rule


def test_the_first_matching_rule_wins():
    g = check("x", table(rules=[{"name": "delete one", "match": ["DELETE /a/*"], "longest": "once"},
                                {"name": "everything", "match": ["DELETE /**", "GET /**"]}]), no_dns)
    assert find_rule(g, "DELETE", "/a/1").name == "delete one"
    assert find_rule(g, "DELETE", "/a/1/2").name == "everything"
    assert find_rule(g, "GET", "/a/1").name == "everything"


@pytest.mark.parametrize("path", [
    "/api/v3/../admin", "/api/v3/..", "/..", "/./api", "/api/.",                # dot segments
    "/api/%2e%2e/admin", "/api/%2E%2E/admin", "/api/.%2e/admin", "/api/%2e/x",   # the same, encoded
    "/api/v3%2fmovie", "/api/v3%2Fmovie", "/api%5cv3", "/api\\v3",                # encoded slash, backslash
    "/api/%252e%252e/admin", "/api/v3%252fmovie", "/api/%25",                     # double encoding
    "/api//v3", "//api", "/api/v3//",                                            # empty segments
    "/api/%zz", "/api/%2", "/api/%",                                             # bad escapes
    "/api/%00", "/api/%0a", "/api/%0d%0a", "/api/%7f", "/api/a b", "/api/\tb", "/api/é", "/api/‮",
    "/api?x=1", "/api#x", "api/v3", "", "*", "http://evil.example/api", "/" + "a" * 2048,
    # What Tomcat, Jetty and Spring read as .. once they have dropped the ;part, and what Windows reads as the name before it.
    "/api/v3/..;/..;/..;/admin/users", "/api/v3/..;x=1/admin", "/api/v3/movie;jsessionid=1", "/api/v3/%3b", "/api/v3/a%3Bb",
    "/api/v3/movie/7.", "/api/v3/movie/7%2e", "/api/v3/movie/7%20", "/api/v3/movie./files", "/api/v3/...",
])
def test_path_tricks_are_refused_not_matched(movies, path):
    with pytest.raises(PathError):
        segments(path)
    with pytest.raises(PathError):
        find_rule(movies, "GET", path)


def slow_fits(pattern, path):
    """The matcher as it was: right, and exponential in the number of ** in the pattern."""
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(slow_fits(rest, path[i:]) for i in range(len(path) + 1))
    if not path:
        return False
    if head == "*":
        return path[0] != b"" and slow_fits(rest, path[1:])
    return head.encode() == path[0] and slow_fits(rest, path[1:])


def test_the_matcher_agrees_with_the_one_it_replaced():
    import itertools
    import random
    rng = random.Random(7)
    for pattern in itertools.chain.from_iterable(itertools.product(("a", "b", "*", "**", ""), repeat=n) for n in range(5)):
        for _ in range(40):
            path = tuple(rng.choice((b"a", b"b", b"c", b"")) for _ in range(rng.randrange(7)))
            assert grants._fits(pattern, path) == slow_fits(pattern, path), (pattern, path)


def test_the_matcher_takes_time_in_step_with_the_path_not_doubling_with_each_wildcard():
    """Three ** and a path of 400 parts that did not match took five seconds, on the loop the whole broker runs on."""
    import time
    pattern = ("**", "a", "**", "a", "**", "a", "**", "a", "**", "b")
    start = time.monotonic()
    assert not grants._fits(pattern, (b"a",) * 2000)
    assert grants._fits(pattern, (b"a",) * 2000 + (b"b",))
    assert time.monotonic() - start < 2


def test_a_path_has_a_most_parts(movies):
    assert find_rule(movies, "GET", "/api/v3" + "/x" * 62).name == "read"
    with pytest.raises(PathError, match="too many parts"):
        find_rule(movies, "GET", "/api/v3" + "/x" * 63)


def test_an_encoded_plain_character_matches_as_itself(movies):
    assert segments("/api/v3/%6dovie") == (b"api", b"v3", b"movie")
    assert find_rule(movies, "POST", "/api/v3/%6Dovie").name == "change movies"
    assert find_rule(movies, "POST", "/%61pi/v3/movie").name == "change movies"


def test_path_only_and_not_a_string():
    assert segments("/") == (b"",)
    for nope in (None, 5, b"/api"):
        with pytest.raises(PathError):
            segments(nope)


@pytest.mark.parametrize("line", ["GET", "GET api", "/api", "FETCH /api", "GET /api/%2e%2e", "GET /a*", "GET /a/**b", "GET /../x",
                                  "GET /a//b", "GET /a?x=1", "GET /a b", "GET /a\\b", "* /api", "GET /" + "a" * 200, "", " ",
                                  "GET /a;b", "GET /a/..;/b", "GET /a./b", "GET /a/b.", "GET /..."])
def test_a_match_line_that_is_not_a_method_and_a_pattern(line):
    bad("rule 'read'", rules=[{"name": "read", "match": [line]}])


def test_match_lines_are_stored_with_the_method_in_capitals(movies):
    g = check("x", table(rules=[{"name": "r", "match": ["get  /a/*", "Post /b/"]}]), no_dns)
    assert g.rules[0].match == ("GET /a/*", "POST /b/")
    assert find_rule(g, "POST", "/b/").name == "r" and find_rule(g, "POST", "/b") is None


# --- checking a grant ---

def test_a_good_grant(movies):
    assert movies.name == "movies" and movies.agents == ("research",) and not movies.basic
    assert [(r.name, r.longest) for r in movies.rules] == [("read", "always"), ("change movies", "timed")]


@pytest.mark.parametrize("upstream", ["http://movies.example.com", "ftp://x.example", "movies.example.com", "https://", "//x.example",
                                      "https://user@x.example", "https://user:pw@x.example", "https://x.example?apikey=1",
                                      "https://x.example/api?key=1", "https://x.example/#f", "https://x.example/a/../b",
                                      "https://x.example/api/", "https://x.example:99999", "https://mövies.example", "https://x.example/a b",
                                      "", 5, None])
def test_upstream_must_be_https_with_nothing_riding_along(upstream):
    bad("upstream", upstream=upstream)


def test_upstream_may_have_a_base_path_and_loses_a_bare_slash():
    assert check("x", table(upstream="https://x.example/base/v1"), no_dns).upstream == "https://x.example/base/v1"
    assert check("x", table(upstream="https://x.example:8443/"), no_dns).upstream == "https://x.example:8443"


@pytest.mark.parametrize("upstream,addresses,ok", [
    ("http://127.0.0.1:7878", None, True),
    ("http://[::1]:7878", None, True),
    ("http://192.168.0.71:7878", None, True),
    ("http://10.1.2.3", None, True),
    ("http://8.8.8.8", None, False),
    ("http://[2001:4860:4860::8888]", None, False),
    ("http://0.0.0.0", None, False),
    ("http://[::ffff:10.1.2.3]", None, True),
    ("http://[::ffff:8.8.8.8]", None, False),
    ("http://100.64.0.1", None, False),
    ("http://169.254.169.254", None, False),   # link-local: where a cloud's metadata service answers
    ("http://169.254.0.1:8080", None, False),
    ("http://[fe80::1]", None, False),
    ("http://[::ffff:169.254.169.254]", None, False),
    ("http://metadata.lan", ["169.254.169.254"], False),
    ("http://movies.lan", ["192.168.0.71", "169.254.169.254"], False),
    ("http://movies.lan:7878", ["192.168.0.71"], True),
    ("http://movies.lan:7878", ["fd12:3456::1", "172.16.5.5"], True),
    ("http://movies.lan:7878", ["192.168.0.71", "203.0.113.9"], False),  # every address must be private
    ("http://movies.example.com", ["203.0.113.9"], False),
    ("http://movies.lan", [], False),
    ("http://movies.lan", OSError("no such host"), False),
])
def test_plain_http_only_to_a_private_address_and_only_with_the_flag(upstream, addresses, ok):
    def resolve(host):
        if isinstance(addresses, Exception):
            raise addresses
        assert addresses is not None, "an IP address needs no lookup"
        return addresses
    with pytest.raises(GrantError, match="allow_plain_http = true"):
        check("x", table(upstream=upstream), resolve)
    if ok:
        assert check("x", table(upstream=upstream, allow_plain_http=True), resolve).allow_plain_http
    else:
        with pytest.raises(GrantError, match="private or loopback"):
            check("x", table(upstream=upstream, allow_plain_http=True), resolve)


@pytest.mark.parametrize("header", ["X-Api-Key", "X-Api-Key: fixed", "X-Api-Key: {secret} {secret}", "{secret}: x", ": {secret}",
                                    "X Api Key: {secret}", "X-Api-Key: {secret}\r\nX-Other: 1", "X-Api-Key: {secret}\n", "Host: {secret}",
                                    "Cookie: session={secret}", "Content-Length: {secret}", "transfer-encoding: {secret}", "X-Kéy: {secret}", 5,
                                    "Accept-Encoding: {secret}", "Range: {secret}", "If-Range: {secret}", "Vouch-Key: {secret}",
                                    "vouch-reason: {secret}", "Proxy-Thing: {secret}", "Proxy-Authorization: {secret}",
                                    "X-Forwarded-For: {secret}", "Connection: {secret}", "Keep-Alive: {secret}", "TE: {secret}",
                                    "Trailer: {secret}", "Upgrade: {secret}", "Expect: {secret}", "Via: {secret}", "Forwarded: {secret}",
                                    "Content-Type: {secret}", "Content-Encoding: {secret}", "Content-Range: {secret}",
                                    "Request-Range: {secret}", "X_Api_Key: {secret}", "X-Api_Key: {secret}"])
def test_header_is_one_header_with_the_key_once(header):
    bad("header", header=header)


def test_the_reserved_names_cover_all_that_the_proxy_sets_or_keeps_to_itself():
    from credbroker import proxy
    sets = {"host", "accept-encoding", "connection", "content-length"}
    for name in (proxy.HOP | sets | {"range", "if-range", "content-range", "vouch-reason", "x-forwarded-host"}) - {"authorization"}:
        assert grants.reserved(name), name
        bad("header", header=f"{name}: {{secret}}")
    for name in proxy.SENT - {"content-type"}:
        assert not grants.reserved(name)
    assert check("x", table(header="Authorization: Bearer {secret}"), no_dns)


def test_forward_names_the_extra_headers_an_agent_may_send():
    g = check("x", table(forward=["X-Request-Id", "Cookie-Consent"]), no_dns)
    assert g.forward == ("X-Request-Id", "Cookie-Consent") and g.as_dict()["forward"] == ["X-Request-Id", "Cookie-Consent"]
    assert check("x", table(), no_dns).forward == () and "forward" not in check("x", table(), no_dns).as_dict()
    for nope in ("X-Request-Id", ["X-A", "x-a"], ["X-A"] * 2, [f"h{i}" for i in range(21)], [5], ["X A"], ["X_A"], [""],
                 ["Host"], ["Authorization"], ["authorization"], ["Range"], ["Transfer-Encoding"], ["Content-Length"],
                 ["Connection"], ["Vouch-Reason"], ["Proxy-Authorization"], ["X-Forwarded-For"], ["Accept-Encoding"], ["Cookie"]):
        bad("forward", forward=nope)
    bad("forward", header="X-Api-Key: {secret}", forward=["x-api-key"])
    assert check("x", table(header="X-Api-Key: {secret}", forward=["X-Other"]), no_dns)


def test_basic_needs_a_username_and_replaces_header():
    g = check("x", table(header=..., basic=True, username="svc"), no_dns)
    assert g.basic and g.username == "svc" and g.header is None
    bad("username", header=..., basic=True)
    bad("username", header=..., basic=True, username="a:b")
    bad("not both", basic=True, username="svc")
    bad("username goes with basic", username="svc")
    bad("how the key is sent", header=...)
    bad("basic must be", header=..., basic="true", username="svc")


@pytest.mark.parametrize("over,says", [
    ({"secret": "Movies/token"}, "secret"),
    ({"secret": ""}, "secret"),
    ({"secret": ...}, "secret is missing"),
    ({"agents": []}, "agents"),
    ({"agents": ["research", "research"]}, "agents"),
    ({"agents": ["Research"]}, "agents"),
    ({"agents": "research"}, "agents"),
    ({"agents": ["a"] * 21}, "agents"),
    ({"rules": []}, "rules"),
    ({"rules": ...}, "rules is missing"),
    ({"rules": [{"name": "a", "match": ["GET /"]}, {"name": "a", "match": ["GET /x"]}]}, "two rules"),
    ({"rules": [{"name": "a", "match": []}]}, "match"),
    ({"rules": [{"name": "a", "match": "GET /"}]}, "match"),
    ({"rules": [{"name": "a", "match": ["GET /"], "longest": "forever"}]}, "longest"),
    ({"rules": [{"name": "a", "match": ["GET /"], "approval": "always"}]}, "each rule"),
    ({"rules": [{"match": ["GET /"]}]}, "each rule"),
    ({"rules": [{"name": "line\nbreak", "match": ["GET /"]}]}, "control or invisible"),
    ({"description": "hidden​joiner"}, "control or invisible"),
    ({"description": "x" * 121}, "description"),
    ({"ca": "ca.pem"}, "ca"),
    ({"allow_plain_http": "yes"}, "allow_plain_http"),
    ({"approval": "always"}, "unknown field"),
    ({"query": "apikey={secret}"}, "unknown field"),
])
def test_what_else_is_refused(over, says):
    bad(says, **over)


@pytest.mark.parametrize("name", ["Movies", "", "-movies", "movies api", "movies.api", "m" * 64, 5])
def test_grant_names(name):
    with pytest.raises(GrantError, match="name"):
        check(name, table(), no_dns)


# --- the rule hash ---

def test_the_hash_follows_what_an_approval_would_allow(movies):
    read, change = movies.rules
    h = rule_hash(movies, read)
    assert len(h) == 64 and h == rule_hash(parse(TOML, no_dns)[0], read) and h != rule_hash(movies, change)

    def edited(old, new):
        g = parse(TOML.replace(old, new), no_dns)[0]
        return rule_hash(g, g.rules[0])
    assert edited('"GET /api/v3/**"', '"GET /api/**"') != h
    assert edited('"GET /api/v3/**"', '"GET /api/v3/**", "HEAD /api/v3/**"') != h
    assert edited("movies.example.com:7878", "movies.example.net:7878") != h
    assert edited("movies#token", "movies#other") != h
    assert edited('match   = ["GET /api/v3/**"]', 'match   = ["GET /api/v3/**"]\nlongest = "once"') != h
    # Where the key goes, how that is checked, the header it rides in and what the agent may send beside it.
    assert edited("X-Api-Key: {secret}", "X-Other-Key: {secret}") != h
    assert edited("X-Api-Key: {secret}", "X-Api-Key: Token {secret}") != h
    assert edited('header      = "X-Api-Key: {secret}"', 'basic = true\nusername = "svc"') != h
    assert edited("secret ", 'ca = "/etc/credbroker/ca.pem"\nsecret ') != h
    assert edited("secret ", 'forward = ["X-Request-Id"]\nsecret ') != h
    plain = TOML.replace("https://movies.example.com:7878", "http://127.0.0.1:7878").replace("secret ", "allow_plain_http = true\nsecret ")
    with_flag = parse(plain, no_dns)[0]
    assert rule_hash(with_flag, read) != rule_hash(dataclasses.replace(with_flag, allow_plain_http=False), read)
    # What an approval of this rule does not turn on leaves it standing.
    assert edited('"Movies"', '"Films"') == h
    assert edited('"research"', '"research", "assistant"') == h
    assert edited('"POST /api/v3/movie", ', "") == h


def test_the_hash_does_not_depend_on_the_order_of_match_lines():
    a = check("x", table(rules=[{"name": "r", "match": ["GET /a", "POST /b"]}]), no_dns)
    b = check("x", table(rules=[{"name": "r", "match": ["POST /b", "GET /a"]}]), no_dns)
    assert rule_hash(a, a.rules[0]) == rule_hash(b, b.rules[0])


# --- TOML in and out ---

EVERY_FIELD = '''
[apis.a-1]
description = "Quote \\" and \\\\ and café"
upstream = "http://192.168.0.71:7878/base"
ca = "/etc/credbroker/ca/a.pem"
secret = "op://Agents/Movies/api key"
basic = true
username = "svc"
agents = ["research", "assistant"]
forward = ["X-Request-Id", "X-Trace"]
allow_plain_http = true

[[apis.a-1.rules]]
name = "only"
match = ["GET /", "DELETE /x/*/y/**"]
longest = "once"
''' + TOML


def test_an_exported_grant_imports_back_unchanged():
    first = parse(EVERY_FIELD, no_dns)
    text = grants.dump(first)
    assert parse(text, no_dns) == first
    assert grants.dump(parse(text, no_dns)) == text
    assert grants.dump([]) == ""


@pytest.mark.parametrize("text,says", [
    ("not toml = = =", "not valid TOML"),
    ("", "apis"),
    ("[apis]", "apis"),
    ("[other]\nx = 1", "apis"),
    (TOML + "\n[settings]\nx = 1\n", "apis"),
    (TOML.replace("https://", "http://"), "apis.movies: upstream"),
    ("[apis.Bad]\n", "apis.Bad: a grant's name"),
])
def test_a_file_that_is_not_grants(text, says):
    with pytest.raises(GrantError, match=says):
        parse(text, no_dns)


# --- in the database ---

@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "b.db")


@pytest.mark.parametrize("address,private", [
    ("9.255.255.255", False), ("10.0.0.0", True), ("10.255.255.255", True), ("11.0.0.0", False),
    ("126.255.255.255", False), ("127.0.0.0", True), ("127.255.255.255", True), ("128.0.0.0", False),
    ("172.15.255.255", False), ("172.16.0.0", True), ("172.23.255.255", True), ("172.24.0.0", True),
    ("172.31.255.255", True), ("172.32.0.0", False), ("172.47.255.255", False),
    ("192.167.255.255", False), ("192.168.0.0", True), ("192.168.127.255", True), ("192.168.128.0", True),
    ("192.168.255.255", True), ("192.169.0.0", False),
    ("169.253.255.255", False), ("169.254.0.0", False), ("169.254.255.255", False),
    ("::", False), ("::1", True), ("::2", False),
    ("fbff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", False), ("fc00::", True), ("fcff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", True),
    ("fd00::", True), ("fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", True), ("fe00::", False), ("f800::", False),
    ("fe80::", False), ("febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff", False),
    ("::ffff:172.31.255.255", True), ("::ffff:172.32.0.0", False), ("::ffff:192.169.0.0", False),
])
def test_the_private_ranges_end_exactly_where_they_should(address, private):
    from credbroker import net
    assert net.private(address, lambda host: pytest.fail("an address needs no lookup")) is private
    assert net.private("some.name", lambda host: [address]) is private
    assert net.private("some.name", lambda host: ["10.0.0.1", address]) is private  # every address must be private
    host = f"[{address}]" if ":" in address else address
    if private:
        assert check("x", table(upstream=f"http://{host}", allow_plain_http=True), grants.lookup).allow_plain_http
    else:
        with pytest.raises(GrantError, match="private or loopback"):
            check("x", table(upstream=f"http://{host}", allow_plain_http=True), grants.lookup)


def tamper(tmp_path, sql, *args):
    db = sqlite3.connect(tmp_path / "b.db", isolation_level=None)
    db.execute(sql, args)
    db.close()


@pytest.mark.parametrize("sql,arg", [
    ("UPDATE grants SET upstream = ?", "gopher://127.0.0.1:70"),
    ("UPDATE grants SET upstream = ?", "HTTP://movies.example.com"),
    ("UPDATE grants SET upstream = ?", "ftp://movies.example.com"),
    ("UPDATE grants SET upstream = ?", "http://movies.example.com"),          # plain http without the flag
    ("UPDATE grants SET upstream = ?", "https://user:pw@movies.example.com"),
    ("UPDATE grants SET upstream = ?", "https://movies.example.com/a/../b"),
    ("UPDATE grants SET header = ?", "Host: {secret}"),
    ("UPDATE grants SET header = ?", "X-Api-Key: {secret}\r\nX-Other: 1"),
    ("UPDATE grants SET header = ?", "X-Api-Key: no key in it"),
    ("UPDATE grants SET secret = ?", "not a reference"),
    ("UPDATE grants SET agents = ?", '["Research"]'),
    ("UPDATE grants SET agents = ?", "not json"),
    ("UPDATE grants SET agents = ?", '"research"'),
    ("UPDATE grants SET forward = ?", '["Host"]'),
    ("UPDATE grants SET ca = ?", "relative/ca.pem"),
    ("UPDATE grants SET description = ?", "hidden\u202etext"),
    ("UPDATE grant_rules SET match = ? WHERE position = 0", '["GET /api/..;/admin"]'),
    ("UPDATE grant_rules SET match = ? WHERE position = 0", '["FETCH /api"]'),
    ("UPDATE grant_rules SET match = ? WHERE position = 0", "[]"),
    ("DELETE FROM grant_rules WHERE ? != ''", "every rule"),
])
def test_a_stored_grant_is_checked_again_each_time_it_is_read(store, tmp_path, movies, caplog, sql, arg):
    """The database is a file. A row is not trusted because it is there."""
    other = dataclasses.replace(movies, name="other")
    store.save_api_grant(other, "t")
    store.save_api_grant(movies, "t")
    db = sqlite3.connect(tmp_path / "b.db", isolation_level=None)
    db.execute("PRAGMA ignore_check_constraints = 1")
    db.execute(sql + (" AND grant_name = 'movies'" if "grant_rules" in sql else " WHERE name = 'movies'"), (arg,))
    db.close()
    assert store.api_grant("movies") is None and store.api_grants() == [other] and store.api_grant("other") == other
    assert "the stored grant 'movies' is not valid" in caplog.text


def test_a_grant_and_its_rules_are_read_in_one_statement(store, movies):
    store.save_api_grant(movies, "t")
    store.save_api_grant(dataclasses.replace(movies, name="other"), "t")
    asked, real = [], store._q
    store._q = lambda sql, args=(): asked.append(sql) or real(sql, args)
    assert store.api_grant("movies") == movies and len(asked) == 1
    assert [g.name for g in store.api_grants()] == ["movies", "other"] and len(asked) == 2


def test_a_ca_file_someone_else_could_write_is_not_trusted(tmp_path):
    me = {os.geteuid()}
    ca = tmp_path / "pki" / "ca.pem"
    ca.parent.mkdir()
    ca.write_text("-----BEGIN CERTIFICATE-----\n")
    ca.chmod(0o644)
    assert grants.untrusted_file(str(ca), me) is None
    assert "belong to root or the broker" in grants.untrusted_file(str(ca), {12345})  # another user's file
    for mode in (0o664, 0o646, 0o666):
        ca.chmod(mode)
        assert "writable by nobody else" in grants.untrusted_file(str(ca), me)
    ca.chmod(0o600)
    for mode in (0o775, 0o757, 0o777):
        ca.parent.chmod(mode)
        assert f"the directory {ca.parent}" in grants.untrusted_file(str(ca), me)
    ca.parent.chmod(0o1777)  # sticky, but not root's: whoever owns it can still rename the file away
    assert grants.untrusted_file(str(ca), {12345}) is not None
    ca.parent.chmod(0o755)
    tmp_path.chmod(0o777)
    assert f"the directory {tmp_path}" in grants.untrusted_file(str(ca), me)
    tmp_path.chmod(0o755)
    link = tmp_path / "link.pem"
    link.symlink_to(ca)
    assert "symbolic link" in grants.untrusted_file(str(link), me)
    (tmp_path / "pki2").symlink_to(ca.parent)
    assert "symbolic link" in grants.untrusted_file(str(tmp_path / "pki2" / "ca.pem"), me)
    assert "not a file" in grants.untrusted_file(str(ca.parent), me)
    assert "cannot be read" in grants.untrusted_file(str(tmp_path / "nope.pem"), me)
    assert "full path" in grants.untrusted_file("ca.pem", me)
    assert grants.untrusted_file(str(ca), me) is None


def test_grants_are_stored_with_every_change(store):
    a1, movies = parse(EVERY_FIELD, no_dns)
    assert store.save_api_grant(movies, "root (command line)") == "added"
    assert store.save_api_grant(a1, "root (command line)") == "added"
    assert store.save_api_grant(movies, "someone else") is None  # nothing differs: no change is recorded
    assert store.api_grants() == [a1, movies] and store.api_grant("movies") == movies and store.api_grant("nope") is None

    edited = parse(TOML.replace('longest = "timed"', 'longest = "once"'), no_dns)[0]
    assert store.save_api_grant(edited, "admin (web)") == "changed"
    assert store.api_grant("movies") == edited
    assert store.remove_api_grant("movies", "root (command line)") and not store.remove_api_grant("movies", "x")
    assert store.api_grant("movies") is None and store.api_grants() == [a1]

    log = store.api_grant_changes("movies")
    assert [(c["change"], c["actor"]) for c in log] == [("added", "root (command line)"), ("changed", "admin (web)"),
                                                          ("removed", "root (command line)")]
    assert log[0]["before"] is None and log[0]["after"] == movies.as_dict()
    assert log[1]["before"] == movies.as_dict() and log[1]["after"] == edited.as_dict()
    assert log[2]["before"] == edited.as_dict() and log[2]["after"] is None
    assert all(c["ts"].endswith("+00:00") for c in log)
    assert [c["grant"] for c in store.api_grant_changes()] == ["movies", "a-1", "movies", "movies"]


def test_a_removed_grant_leaves_no_rules_behind_and_a_failed_save_changes_nothing(store, tmp_path, movies):
    store.save_api_grant(movies, "t")
    db = sqlite3.connect(tmp_path / "b.db")
    assert db.execute("SELECT count(*) FROM grant_rules").fetchone()[0] == 2
    broken = dataclasses.replace(movies, rules=(*movies.rules, dataclasses.replace(movies.rules[0], longest="forever")))
    with pytest.raises(sqlite3.IntegrityError):
        store.save_api_grant(broken, "t")
    assert store.api_grant("movies") == movies and len(store.api_grant_changes()) == 1
    store.remove_api_grant("movies", "t")
    assert db.execute("SELECT count(*) FROM grant_rules").fetchone()[0] == 0


def test_the_grants_tables_are_added_to_a_database_from_before_them(tmp_path):
    from credbroker.store import MIGRATIONS
    db = sqlite3.connect(tmp_path / "old.db", isolation_level=None)
    db.executescript(f"BEGIN; {MIGRATIONS[0]}; PRAGMA user_version = 1; COMMIT;")
    db.execute("INSERT INTO standing_approvals (agent, login_id, login_title, granted_at) VALUES ('research', 'a', 'Example', 'now')")
    db.close()
    s = Store(tmp_path / "old.db")
    assert s.is_standing("research", "a") and s.api_grants() == []


def test_forward_is_added_to_grants_saved_before_it(tmp_path, movies):
    from credbroker.store import MIGRATIONS
    db = sqlite3.connect(tmp_path / "old.db", isolation_level=None)
    db.executescript(f"BEGIN; {MIGRATIONS[0]}; {MIGRATIONS[1]}; PRAGMA user_version = 2; COMMIT;")
    db.execute("INSERT INTO grants (name, upstream, secret, header, agents) VALUES ('movies', ?, ?, ?, '[\"research\"]')",
               (movies.upstream, movies.secret, movies.header))
    for i, r in enumerate(movies.rules):
        db.execute("INSERT INTO grant_rules VALUES ('movies', ?, ?, ?, ?)", (i, r.name, json.dumps(list(r.match)), r.longest))
    db.close()
    s = Store(tmp_path / "old.db")
    assert s.api_grant("movies") == dataclasses.replace(movies, description=None) and s.api_grant("movies").forward == ()
    s.save_api_grant(dataclasses.replace(movies, forward=("X-Trace",)), "t")
    assert Store(tmp_path / "old.db").api_grant("movies").forward == ("X-Trace",)


# --- the commands ---

class FakeSecrets:
    def __init__(self, fail=None):
        self.checked, self.fail = [], fail

    async def check(self, agent, ref):
        self.checked.append((agent, ref))
        if self.fail:
            raise self.fail


def quiet(store):
    """Changes with no phone to tell: what the phone is told and asked is tested in test_grantchanges.py."""
    return Changes(store, policy=GrantChanges(notify_grant_changes=False))


def cli(store, *argv, secrets=None, stdin=""):
    return grantcli.run(list(argv), store, lambda: secrets or FakeSecrets(), io.StringIO(stdin), who="root (command line)", changes=quiet)


@pytest.fixture(autouse=True)
def lookups(monkeypatch):
    monkeypatch.setattr(grants.parse, "__defaults__", (no_dns,))


def test_add_show_list_export_remove(store, tmp_path):
    f = tmp_path / "movies.toml"
    f.write_text(TOML)
    s = FakeSecrets()
    assert cli(store, "add", str(f), secrets=s) == ["movies: added"]
    assert s.checked == [("research", "vault://kv/apis/movies#token")]
    assert cli(store, "list") == ["movies\thttps://movies.example.com:7878\tresearch\t2 rules"]
    shown = cli(store, "show", "movies")[0]
    assert shown.startswith("[apis.movies]") and parse(shown, no_dns) == store.api_grants()
    assert cli(store, "export") == cli(store, "export", "movies") == [shown]
    assert cli(store, "history", "movies") and cli(store, "history")[0].split("\t")[1:] == ["movies", "added", "root (command line)"]
    assert cli(store, "remove", "movies") == ["movies: removed"]
    assert cli(store, "list") == [] and cli(store, "export") == []


def test_add_refuses_a_name_that_is_taken_and_import_replaces(store):
    assert cli(store, "import", "--no-check", "-", stdin=EVERY_FIELD) == ["a-1: added", "movies: added"]
    with pytest.raises(Refused, match="already there: movies"):
        cli(store, "add", "-", stdin=TOML)
    assert cli(store, "import", "--no-check", "-", stdin=EVERY_FIELD) == ["a-1: unchanged", "movies: unchanged"]
    assert cli(store, "import", "-", stdin=TOML.replace('"timed"', '"once"')) == ["movies: changed"]
    assert len(store.api_grant_changes()) == 3


def test_an_export_of_everything_imports_into_an_empty_database(store, tmp_path):
    cli(store, "import", "--no-check", "-", stdin=EVERY_FIELD)
    other = Store(tmp_path / "other.db")
    assert cli(other, "add", "--no-check", "-", stdin=cli(store, "export")[0]) == ["a-1: added", "movies: added"]
    assert other.api_grants() == store.api_grants()


def test_nothing_is_saved_when_the_key_cannot_be_read(store, tmp_path):
    down = FakeSecrets(SecretError("not_found", "Vault: no secret at that path"))
    with pytest.raises(Refused, match="movies: the key cannot be read for research: Vault: no secret at that path"):
        cli(store, "add", "-", secrets=down, stdin=TOML)
    with pytest.raises(Refused, match="no ca file"):
        cli(store, "add", "-", stdin=TOML.replace("secret ", 'ca = "/nonexistent/ca.pem"\nsecret '))
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n")
    ca.chmod(0)
    if os.getuid() != 0:
        with pytest.raises(Refused, match="no ca file that can be read"):
            cli(store, "add", "-", stdin=TOML.replace("secret ", f'ca = "{ca}"\nsecret '))
    assert store.api_grants() == [] and store.api_grant_changes() == []
    ca.chmod(0o666)
    with pytest.raises(Refused, match="cannot be trusted: it must belong to root or the broker's user and be writable by nobody else"):
        cli(store, "add", "-", stdin=TOML.replace("secret ", f'ca = "{ca}"\nsecret '))
    ca.chmod(0o644)
    assert cli(store, "add", "-", stdin=TOML.replace("secret ", f'ca = "{ca}"\nsecret ')) == ["movies: added"]
    store.remove_api_grant("movies", "t")
    store._db.execute("DELETE FROM grant_changes")

    def never():
        raise AssertionError("the stores were opened")
    assert grantcli.run(["add", "--no-check", "-"], store, never, io.StringIO(TOML), who="t", changes=quiet) == ["movies: added"]


def test_every_agent_on_the_grant_is_checked(store):
    s = FakeSecrets()
    cli(store, "add", "-", secrets=s, stdin=TOML.replace('["research"]', '["research", "assistant"]'))
    assert [a for a, _ in s.checked] == ["research", "assistant"]


@pytest.mark.parametrize("argv,says", [
    ((), "usage:"), (("nope",), "usage:"), (("show",), "usage:"), (("add",), "usage:"), (("add", "a", "b", "c"), "usage:"),
    (("add", "a", "b"), "usage:"), (("import", "--no-check"), "usage:"), (("remove",), "usage:"), (("history", "a", "b"), "usage:"),
    (("show", "nope"), "no grant named nope"), (("export", "nope"), "no grant named nope"), (("remove", "nope"), "no grant named nope"),
    (("add", "/nonexistent/x.toml"), "cannot read"), (("add", "-"), "apis"),
])
def test_bad_commands(store, argv, says):
    with pytest.raises(Refused, match=says):
        cli(store, *argv)


def test_the_command_never_creates_the_database(tmp_path):
    with pytest.raises(Refused, match="no broker database"):
        grantcli.open_store(str(tmp_path / "missing.db"))
    assert not (tmp_path / "missing.db").exists()
    Store(tmp_path / "b.db")
    assert grantcli.open_store(str(tmp_path / "b.db")).api_grants() == []


def test_who_made_the_change(monkeypatch):
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    assert grantcli.actor({}) == f"{me} (command line)"
    assert grantcli.actor({"SUDO_USER": "paul"}) == "paul (sudo, command line)"
    assert grantcli.actor({"SUDO_USER": me}) == f"{me} (command line)"
    # It is only what the environment says, and it lands in a tab-separated history.
    assert grantcli.actor({"SUDO_USER": "paul\tmovies\tremoved\troot\n2026"}) == "paulmoviesremovedroot2026 (sudo, command line)"
    assert grantcli.actor({"SUDO_USER": "pa\x1b[31mul\u202e\u200b \r"}) == "pa[31mul (sudo, command line)"
    assert grantcli.actor({"SUDO_USER": "\t\n"}) == f"{me} (command line)"
    assert len(grantcli.actor({"SUDO_USER": "x" * 500})) == 64 + len(" (sudo, command line)")


def test_two_names_for_one_unix_user_are_refused(tmp_path, monkeypatch):
    """A caller is known by its uid alone. With two names for it, each would get the other's grants."""
    import pwd
    from types import SimpleNamespace

    from credbroker import config
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid={"research": 1001, "alias": 1001, "other": 1002}[name]))
    f = tmp_path / "c.toml"
    f.write_text("[agents.research]\n[agents.other]\n[agents.alias]\n")
    with pytest.raises(ValueError, match="agents.alias and agents.research are the same unix user"):
        config.load(f)
    f.write_text("[agents.research]\n[agents.other]\n")
    assert sorted(a.name for a in config.load(f).agents.values()) == ["other", "research"]


def test_credbroker_grant_reaches_these_commands(monkeypatch, tmp_path, capsys):
    from credbroker import client, config
    Store(tmp_path / "b.db")
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "b.db"))
    monkeypatch.setattr("sys.argv", ["credbroker", "grant", "list"])
    client.main()
    assert capsys.readouterr().out == ""
    monkeypatch.setattr("sys.argv", ["credbroker", "grant", "show", "nope"])
    with pytest.raises(SystemExit, match="credbroker grant: no grant named nope"):
        client.main()
