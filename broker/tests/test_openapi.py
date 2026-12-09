"""An API's own description (OpenAPI 3, Swagger 2.0) read into rules for a grant, and fetched without the key."""
import http.server
import json
import threading
import time

import pytest

from credbroker import grants, openapi
from credbroker.openapi import SpecError

THREE = {
    "openapi": "3.0.1", "info": {"title": "Films"}, "servers": [{"url": "https://films.example.com/api/v3"}],
    "paths": {
        "/movie": {"get": {"tags": ["Movie"], "summary": "List"}, "post": {"tags": ["Movie"], "summary": "Add"},
                   "parameters": [{"name": "x"}], "x-note": {"get": 1}},
        "/movie/{id}": {"get": {"tags": ["Movie"]}, "delete": {"tags": ["Movie"]}, "trace": {"tags": ["Movie"]}},
        "/movie/{id}/file/{fileId}": {"get": {"tags": ["Movie"]}},
        "/movie/lookup": {"get": {"tags": ["Lookup"], "operationId": "lookup"}},
        "/config/host": {"get": {"tags": ["Host"], "summary": "Settings, with the API key"}, "put": {"tags": ["Host"]}},
        "/queue": {"get": {}}, "/queue/{id}": {"delete": {}}, "/calendar": {"get": {"tags": ["Calendar"]}}, "/system/status": {"get": {}},
        "/a b": {"get": {"tags": ["Odd"]}}, "/semi;colon": {"get": {}}, "relative": {"get": {}}, "/ref": {"$ref": "http://evil.example/x.json"},
    },
}
TWO = {"swagger": "2.0", "info": {"title": "Pets"}, "basePath": "/v2", "host": "pets.example.com",
       "paths": {"/pet": {"post": {"tags": ["pet"]}}, "/pet/{petId}": {"get": {"tags": ["pet"]}}, "/store/inventory": {"get": {"tags": ["store"]}}}}


def spec_of(d=THREE):
    return openapi.read(openapi.load(json.dumps(d)))


def grant_with(rules):
    return grants.check("films", {"upstream": "https://films.example.com", "secret": "op://a/b/c", "header": "X-Api-Key: {secret}",
                                  "agents": ["research"], "rules": rules}, lambda host: [])


def allowed(spec, rules):
    """Every operation of the spec that a grant with these rules lets through, asked as an agent would."""
    g = grant_with(rules)
    return {o.call for o in spec.operations if grants.find_rule(g, o.method, o.path.replace("{", "").replace("}", ""))}


# --- reading ---

def test_an_openapi_3_document_is_read_into_its_calls():
    s = spec_of()
    assert (s.title, s.kind, s.prefix) == ("Films", "OpenAPI 3.0.1", "/api/v3")
    assert [o.call for o in s.operations] == [
        "GET /api/v3/calendar", "GET /api/v3/config/host", "PUT /api/v3/config/host", "GET /api/v3/movie", "POST /api/v3/movie",
        "GET /api/v3/movie/lookup", "GET /api/v3/movie/*", "DELETE /api/v3/movie/*", "GET /api/v3/movie/*/file/*", "GET /api/v3/queue",
        "DELETE /api/v3/queue/*", "GET /api/v3/system/status"]
    by = {o.call: o for o in s.operations}
    assert by["GET /api/v3/movie"].summary == "List" and by["GET /api/v3/movie/lookup"].summary == "lookup"
    assert by["GET /api/v3/movie/*"].path == "/api/v3/movie/{id}" and by["GET /api/v3/movie"].read and not by["POST /api/v3/movie"].read
    # What a rule cannot say is left out and named, not bent to fit. A $ref to another file is not followed.
    assert s.skipped == ("GET /api/v3/a b", "GET /api/v3/semi;colon")
    assert by["GET /api/v3/config/host"].sensitive and by["PUT /api/v3/config/host"].sensitive and not by["GET /api/v3/movie"].sensitive


def test_a_swagger_2_document_is_read_the_same_way():
    s = spec_of(TWO)
    assert (s.title, s.kind, s.prefix) == ("Pets", "Swagger 2.0", "/v2")
    assert [o.call for o in s.operations] == ["POST /v2/pet", "GET /v2/pet/*", "GET /v2/store/inventory"]


@pytest.mark.parametrize("servers,prefix", [([{"url": "/api/v1/"}], "/api/v1"), ([{"url": "https://x.example"}], ""), ([{"url": "{scheme}://x/{base}"}], ""),
                                            ([], ""), ("nonsense", ""), ([{"url": 7}], ""), ([{"url": "https://[bad"}], "")])
def test_the_prefix_is_the_first_servers_path_and_nothing_when_it_is_not_fixed(servers, prefix):
    assert spec_of({**THREE, "servers": servers}).prefix == prefix


@pytest.mark.parametrize("doc,why", [
    ("[1, 2]", "not an OpenAPI"), ("not json", "not JSON"), ('{"openapi": "4.0", "paths": {"/a": {"get": {}}}}', "not OpenAPI 3"),
    ('{"swagger": "1.2", "paths": {"/a": {"get": {}}}}', "not OpenAPI 3"), ('{"paths": {"/a": {"get": {}}}}', "not OpenAPI 3"),
    ('{"openapi": "3.0.0"}', "no paths"), ('{"openapi": "3.0.0", "paths": {"/a b": {"get": {}}}}', "no operation"),
    ("[" * 100000, "nested too deeply"), (b"\xff\xfe{}", "not JSON"),
])
def test_what_is_not_a_spec_is_refused_with_the_reason(doc, why):
    with pytest.raises(SpecError, match=why):
        openapi.read(openapi.load(doc))


def test_a_document_over_the_limits_is_refused(monkeypatch):
    monkeypatch.setattr(openapi, "MAX_BYTES", 100)
    with pytest.raises(SpecError, match="larger than"):
        openapi.load(json.dumps(THREE))
    monkeypatch.undo()
    monkeypatch.setattr(openapi, "MAX_OPERATIONS", 3)
    with pytest.raises(SpecError, match="more than 3 operations"):
        spec_of()


def test_a_specs_words_are_made_one_visible_line():
    """They go on the page and, as a rule's name, to the phone."""
    d = {"openapi": "3.0.0", "info": {"title": "A‮B\nC\x00" + "x" * 300},
         "paths": {"/a": {"get": {"tags": ["  Mo​vie\r\n<b>  ", 7, ""], "summary": "one\ttwo three"}}}}
    s = spec_of(d)
    assert s.title.startswith("A B C x") and len(s.title) == openapi.MAX_TEXT and s.title.endswith("…")
    assert s.operations[0].tags == ("Mo vie <b>",) and s.operations[0].summary == "one two three"


# --- groups, and rules from them ---

def test_operations_are_grouped_by_tag_or_by_path():
    s = spec_of()
    assert {k: len(v) for k, v in openapi.groups(s).items()} == {
        "/api/v3/queue": 2, "/api/v3/system": 1, "Calendar": 1, "Host": 2, "Lookup": 1, "Movie": 5}
    # By path a group is as deep as it takes for no one group to hold most of the API: not /api.
    assert {k: len(v) for k, v in openapi.groups(s, "path").items()} == {
        "/api/v3/calendar": 1, "/api/v3/config": 2, "/api/v3/movie": 6, "/api/v3/queue": 2, "/api/v3/system": 1}
    for by in ("tag", "path"):
        assert sorted(o.call for ops in openapi.groups(s, by).values() for o in ops) == sorted(o.call for o in s.operations)


def test_a_group_ticked_becomes_a_rule_for_its_reads_and_one_for_its_writes():
    s = spec_of()
    rules = openapi.rules_for(s, {("Movie", "read"), ("Movie", "write"), ("/api/v3/queue", "read")})
    assert rules == [
        {"name": "/api/v3/queue: read", "match": ["GET /api/v3/queue"], "longest": "always"},
        {"name": "Movie: read", "match": ["GET /api/v3/movie", "GET /api/v3/movie/*", "GET /api/v3/movie/*/file/*"], "longest": "always"},
        {"name": "Movie: write", "match": ["DELETE /api/v3/movie/*", "POST /api/v3/movie"], "longest": "once"}]
    grant_with(rules)  # and they are rules a grant accepts
    # A call under another group that a * takes in is found, so the page can say so.
    meant = {o.call for o in s.operations if (o.tags[:1] == ("Movie",)) or o.call == "GET /api/v3/queue"}
    assert openapi.covered(s, [m for r in rules for m in r["match"]]) == allowed(s, rules) == meant | {"GET /api/v3/movie/lookup"}


def test_everything_under_a_path_is_one_line_only_when_nothing_unticked_is_under_it():
    s = spec_of()
    one = openapi.rules_for(s, {("Movie", "read"), ("Lookup", "read")})
    assert {r["name"]: r["match"] for r in one} == {"Movie: read": ["GET /api/v3/movie/**"], "Lookup: read": ["GET /api/v3/movie/lookup"]}
    assert allowed(s, one) == {"GET /api/v3/movie", "GET /api/v3/movie/*", "GET /api/v3/movie/*/file/*", "GET /api/v3/movie/lookup"}
    # By path the same six calls are one group, so it is one line for the reads. A lone call is written as it is.
    by_path = openapi.rules_for(s, {(g, k) for g in openapi.groups(s, "path") for k in ("read", "write")}, "path")
    assert {r["name"]: r["match"] for r in by_path} == {
        "/api/v3/calendar: read": ["GET /api/v3/calendar"], "/api/v3/system: read": ["GET /api/v3/system/status"],
        "/api/v3/config: read": ["GET /api/v3/config/host"], "/api/v3/config: write": ["PUT /api/v3/config/host"],
        "/api/v3/movie: read": ["GET /api/v3/movie/**"], "/api/v3/movie: write": ["DELETE /api/v3/movie/*", "POST /api/v3/movie"],
        "/api/v3/queue: read": ["GET /api/v3/queue"], "/api/v3/queue: write": ["DELETE /api/v3/queue/*"]}
    assert allowed(s, by_path) == {o.call for o in s.operations}
    assert all(r["longest"] == ("always" if r["name"].endswith("read") else "once") for r in by_path)


def test_the_whole_api_is_never_one_line():
    """`GET /**` is what this page is there to avoid. A group at the top of the API is written out call by call."""
    d = {"openapi": "3.0.0", "paths": {"/a": {"get": {}}, "/b": {"get": {}}, "/{id}": {"get": {}}, "/{id}/x": {"get": {}}}}
    s = spec_of(d)
    for by in ("tag", "path"):
        rules = openapi.rules_for(s, {(g, "read") for g in openapi.groups(s, by)}, by)
        assert all("**" not in m or m.count("/") > 1 for r in rules for m in r["match"]), rules
        assert "GET /**" not in [m for r in rules for m in r["match"]]
    with_prefix = spec_of({**d, "servers": [{"url": "/api"}]})
    assert "GET /api/**" not in [m for r in openapi.rules_for(with_prefix, {(g, "read") for g in openapi.groups(with_prefix)}) for m in r["match"]]


def test_a_selection_a_grant_cannot_hold_is_refused_not_trimmed():
    many = {"openapi": "3.0.0", "paths": {f"/g{i}/{{id}}": {"get": {"tags": [f"g{i}"]}} for i in range(21)}}
    s = spec_of(many)
    with pytest.raises(SpecError, match="21 rules, and a grant holds 20"):
        openapi.rules_for(s, {(f"g{i}", "read") for i in range(21)})
    assert len(openapi.rules_for(s, {(f"g{i}", "read") for i in range(20)})) == 20
    with pytest.raises(SpecError, match="nothing was ticked"):
        openapi.rules_for(s, {("g1", "write"), ("nobody", "read")})
    # More calls than one rule holds are split over numbered rules, none dropped.
    big = spec_of({"openapi": "3.0.0", "paths": {**{f"/a{i}/{{x}}/b": {"get": {"tags": ["Big"]}} for i in range(45)}, "/z": {"get": {"tags": ["Z"]}}}})
    rules = openapi.rules_for(big, {("Big", "read")})
    assert [(r["name"], len(r["match"])) for r in rules] == [("Big: read 1", 20), ("Big: read 2", 20), ("Big: read 3", 5)]
    assert len(allowed(big, rules)) == 45


# --- fetching ---

class Server:
    """A local API that serves what it is told and keeps every request's headers."""

    def __init__(self, pages):
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                status, headers, body = pages.get(self.path.split("?")[0], (404, {}, b"no"))
                if callable(body):
                    body = body()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def api():
    servers = []

    def make(pages):
        servers.append(Server(pages))
        return servers[-1]
    yield make
    for s in servers:
        s.close()


def test_a_spec_is_fetched_with_nothing_but_the_request(api):
    a = api({"/openapi.json": (200, {}, json.dumps(THREE).encode())})
    assert spec_of(json.loads(openapi.fetch(a.url + "/openapi.json?v=1"))).title == "Films"
    (path, headers), = a.seen
    assert path == "/openapi.json?v=1"
    assert set(headers) == {"host", "accept", "accept-encoding", "user-agent"}  # no key, no cookie, nothing of the grant's


def test_a_redirect_is_followed_on_the_same_host_and_to_no_other(api):
    b = api({"/s.json": (200, {}, json.dumps(TWO).encode())})
    a = api({"/old": (301, {"Location": "/new"}, b""), "/new": (302, {"Location": "s.json"}, b""), "/s.json": (200, {}, json.dumps(THREE).encode()),
             "/away": (302, {"Location": b.url + "/s.json"}, b""), "/loop": (302, {"Location": "/loop"}, b"")})
    assert spec_of(json.loads(openapi.fetch(a.url + "/old"))).title == "Films"
    with pytest.raises(SpecError, match="another host"):
        openapi.fetch(a.url + "/away")
    assert b.seen == []  # and it was never asked
    with pytest.raises(SpecError, match="too many times"):
        openapi.fetch(a.url + "/loop")


def test_an_answer_that_is_not_a_spec_is_refused_and_not_shown(api, monkeypatch):
    slow = threading.Event()
    a = api({"/secret": (200, {}, b"root:x:0:0 the contents of some other service"), "/gone": (404, {}, b"hidden"),
             "/locked": (401, {}, b"hidden"), "/big": (200, {}, b"x" * 5000), "/slow": (200, {}, lambda: (slow.wait(5), b"{}")[1])})
    with pytest.raises(SpecError) as e:
        openapi.load(openapi.fetch(a.url + "/secret"))
    assert "not JSON" in str(e.value) and "root" not in str(e.value)
    with pytest.raises(SpecError, match="answered 404") as e:
        openapi.fetch(a.url + "/gone")
    assert "hidden" not in str(e.value)
    with pytest.raises(SpecError, match="answered 401, so it may need a key: this page never sends one"):
        openapi.fetch(a.url + "/locked")
    monkeypatch.setattr(openapi, "MAX_BYTES", 4000)
    with pytest.raises(SpecError, match="larger than"):
        openapi.fetch(a.url + "/big")
    started = time.monotonic()
    with pytest.raises(SpecError, match="took too long"):
        openapi.fetch(a.url + "/slow", timeout=0.5)
    assert time.monotonic() - started < 3
    slow.set()


@pytest.mark.parametrize("url,addresses,why", [
    ("http://api.example.com/openapi.json", ["93.184.216.34"], "plain http"), ("http://api.example.com/x", ["10.0.0.5", "93.184.216.34"], "plain http"),
    ("https://meta.example.com/x", ["169.254.169.254"], "not one the broker will ask"), ("http://169.254.169.254/latest", [], "not one the broker"),
    ("https://[fe80::1]/x", [], "not one the broker"), ("https://0.0.0.0/x", [], "not one the broker"), ("https://x.example/x", ["::ffff:169.254.169.254"], "not one"),
    ("ftp://x.example/x", ["10.0.0.5"], "must start with https"), ("file:///etc/passwd", [], "must start with https"), ("https:///x", [], "must start with"),
    ("https://paul:pw@x.example/x", ["10.0.0.5"], "user name or password"), ("https://x.example/a b", ["10.0.0.5"], "plain ASCII"),
    ("https://x.example/é", ["10.0.0.5"], "plain ASCII"), ("https://x.example:99999/x", ["10.0.0.5"], "not an address"),
    ("https://nowhere.example/x", [], "no address was found"), ("", [], "plain ASCII"),
])
def test_an_address_the_broker_will_not_ask(url, addresses, why):
    with pytest.raises(SpecError, match=why):
        openapi.fetch(url, resolve=lambda host: addresses)


def test_a_name_is_looked_up_once_and_that_address_is_the_one_asked(api):
    """A name that answers with a private address the first time and another the next cannot move the request."""
    a = api({"/openapi.json": (200, {}, json.dumps(THREE).encode())})
    asked = []

    def resolve(host):
        asked.append(host)
        return ["127.0.0.1"] if len(asked) == 1 else ["93.184.216.34"]
    port = a.url.rsplit(":", 1)[1]
    assert openapi.fetch(f"http://films.test:{port}/openapi.json", resolve=resolve)
    assert asked == ["films.test"] and a.seen[0][1]["host"] == f"films.test:{port}"


def test_a_spec_is_found_in_the_usual_places_under_the_api(api):
    a = api({"/base/swagger.json": (200, {}, json.dumps(TWO).encode()), "/base/openapi.json": (200, {}, b"<html>a page, not a spec</html>")})
    where, spec = openapi.find(a.url + "/base")
    assert where == a.url + "/base/swagger.json" and spec.title == "Pets"
    assert all(set(h) == {"host", "accept", "accept-encoding", "user-agent"} for _, h in a.seen)
    top = api({"/v3/api-docs": (200, {}, json.dumps(THREE).encode())})
    assert openapi.find(top.url + "/api/v3")[0] == top.url + "/v3/api-docs"  # at the top of the host when not under the grant's path
    none = api({})
    assert openapi.find(none.url) is None and len(none.seen) == len(openapi.USUAL)
    assert openapi.find(none.url, timeout=0) is None and len(none.seen) == len(openapi.USUAL)  # out of time: nothing more is asked
