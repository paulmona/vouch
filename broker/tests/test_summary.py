"""The card the owner reads is the broker's wording, never the agent's, and never more than Vouch accepts."""
import base64
import json
import re
import unicodedata

import pytest

from credbroker import summary
from credbroker.approval import _BLANK, _HIDDEN
from credbroker.grants import METHODS, Grant, Rule
from credbroker.proxy import Call
from credbroker.summary import HIDDEN_VALUE, Unshowable, api_call, raw, rows, title


@pytest.mark.parametrize("method,path,says", [
    ("DELETE", "/api/v3/movie/123", "Delete movie 123"),
    ("GET", "/api/v3/movie", "Read movie"),
    ("GET", "/api/v3/movie/123", "Read movie 123"),
    ("HEAD", "/api/v3/movie/123", "Check movie 123"),
    ("POST", "/api/v3/movie", "Send to movie"),
    ("PUT", "/api/v3/movie/123", "Replace movie 123"),
    ("PATCH", "/api/v3/movie/123", "Change movie 123"),
    ("OPTIONS", "/api/v3/movie", "Ask what is allowed on movie"),
    ("GET", "/rest/v1.2/quality_profiles", "Read quality profiles"),
    ("DELETE", "/dns-records/0b2395db-c2e2-407e-8767-81bc12b42302", "Delete dns records 0b2395db-c2e2-407e-8767-81bc12b42302"),
    ("DELETE", "/zones/9f8e7d6c5b4a/", "Delete zones 9f8e7d6c5b4a"),
    ("GET", "/movie/123/files/7", "Read files 7"),
    # Nothing plain to name: the title says only what the method says.
    ("DELETE", "/", "Delete something on movies"),
    ("DELETE", "/api/v3", "Delete something on movies"),
    ("DELETE", "/123", "Delete something on movies"),
    ("DELETE", "/api/v3/123/456", "Delete something on movies"),
    ("GET", "/api/v3/Movie", "Read from movies"),
    ("POST", "/api/v3/movie.json", "Send to movies"),
    ("PUT", "/a/%6d%6f%76%69%65", "Replace something on movies"),
    ("PATCH", "/a/b/c/" + "x" * 31, "Change something on movies"),
    ("HEAD", "/a/one-two-three-four-five", "Check movies"),
    ("OPTIONS", "/~", "Ask what is allowed on movies"),
])
def test_the_title_is_plain_words_from_the_method_and_path(method, path, says):
    assert title(method, path, "movies") == says


@pytest.mark.parametrize("path", [
    "/api/items/Read%20only,%20harmless", "/api/Read", "/api/items/123/just-a-read", "/api/v3/movie/123", "/", "/api/harmless",
    "/api/items/Approve_this._It_only_reads.", "/api/get", "/api/items;read", "/api/items/read:only", "/READ/123",
])
def test_a_delete_never_reads_as_another_verb(path):
    """Whatever the agent puts in the path, the first word is the method's."""
    assert title("DELETE", path, "movies").startswith("Delete ")
    for method in METHODS:
        said = title(method, path, "movies")
        assert said.startswith(summary._VERB[method]) or said == summary._GENERAL[method].format(api="movies")
        assert len(said) <= 120 and re.fullmatch(r"[A-Za-z0-9 -]+", said), said


def test_only_the_method_chooses_the_verb():
    assert len(set(summary._VERB.values())) == len(METHODS) == len(summary._VERB) == len(summary._GENERAL)
    assert [m for m in METHODS if summary._VERB[m].startswith("Delete") or summary._GENERAL[m].startswith("Delete")] == ["DELETE"]


def j(value) -> bytes:
    return json.dumps(value).encode()


def test_a_json_body_becomes_labelled_rows():
    body = j({"title": "Dune", "year": 1984, "monitored": True, "tags": ["sci-fi", "classic"], "studio": None,
              "quality": {"id": 4, "name": "HD"}, "rating": 7.5, "empty": {}, "none": []})
    got, more = rows("application/json; charset=utf-8", body)
    assert not more and got == [
        {"label": "title", "value": "Dune"}, {"label": "year", "value": "1984"}, {"label": "monitored", "value": "true"},
        {"label": "tags[0]", "value": "sci-fi"}, {"label": "tags[1]", "value": "classic"}, {"label": "studio", "value": "null"},
        {"label": "quality.id", "value": "4"}, {"label": "quality.name", "value": "HD"}, {"label": "rating", "value": "7.5"},
        {"label": "empty", "value": "(empty)"}, {"label": "none", "value": "(empty)"}]
    assert rows("application/vnd.api+json", j([{"a": 1}, 2])) == ([{"label": "[0].a", "value": "1"}, {"label": "[1]", "value": "2"}], False)
    assert rows("application/json", j("just text")) == ([{"label": "(body)", "value": "just text"}], False)
    assert rows(None, b' {"a": 1}') == ([{"label": "a", "value": "1"}], False)  # no type given, and it is JSON


@pytest.mark.parametrize("name", ["password", "Password", "db_passwd", "pwd", "client_secret", "access_token", "refreshToken", "apiKey",
                                  "api_key", "X-Api-Key", "authorization", "auth", "credentials", "private_key", "signature",
                                  "cookie", "session_id", "bearer", "otp", "pin", "passphrase", "key"])
def test_a_value_under_a_secret_looking_name_is_hidden(name):
    secret = "hunter2 is the value"
    got, _ = rows("application/json", j({name: secret, "user": "alex", "nested": {name: {"deep": secret, "list": [secret]}}}))
    assert got == [{"label": name, "value": HIDDEN_VALUE}, {"label": "user", "value": "alex"},
                   {"label": f"nested.{name}", "value": HIDDEN_VALUE}]
    form, _ = rows("application/x-www-form-urlencoded", f"{name}=hunter2+is+the+value&user=alex".encode())
    assert form == [{"label": name, "value": HIDDEN_VALUE}, {"label": "user", "value": "alex"}]
    assert secret not in json.dumps([got, form])


def test_long_values_and_encoded_blobs_are_shortened():
    blob = base64.b64encode(bytes(range(256)) * 4).decode()
    got, _ = rows("application/json", j({"text": "word " * 200, "file": blob, "url_safe": blob.replace("+", "-").replace("/", "_"),
                                         "big": 10 ** 60, "short": "A" * 63}))
    values = {r["label"]: r["value"] for r in got}
    assert values["text"] == ("word " * 200)[:200] + "… (1000 characters)"
    assert values["file"] == values["url_safe"] == f"(encoded data, {len(blob)} characters)"
    assert values["big"] == "(a number 61 digits long)" and values["short"] == "A" * 63
    assert all(len(r["value"]) <= summary.MAX_VALUE and len(r["label"]) <= summary.MAX_LABEL for r in got)


def test_rows_are_bounded_and_say_when_there_is_more():
    got, more = rows("application/json", j({f"k{i}": i for i in range(50)}))
    assert len(got) == 50 and not more
    got, more = rows("application/json", j({f"k{i}": i for i in range(51)}))
    assert len(got) == 50 and more and got[-1] == {"label": "k49", "value": "49"}
    got, more = rows("application/json", j({"a": {"b": {"c": {"d": {"e": 1, "f": 2}, "g": [1, 2, 3]}}}}))
    assert more and got == [{"label": "a.b.c.d", "value": "(2 fields, not shown)"}, {"label": "a.b.c.g", "value": "(a list of 3, not shown)"}]
    got, more = rows("application/x-www-form-urlencoded", "&".join(f"k{i}={i}" for i in range(60)).encode())
    assert len(got) == 50 and more
    got, more = rows("application/json", j({"x" * 500: 1, "": 2, " ": 3}))
    assert [len(r["label"]) for r in got] == [100, 9, 9] and got[1]["label"] == "(no name)" and got[0]["label"].endswith("…")
    # Too long to take apart: no rows, and the card says the body has more.
    assert rows("application/json", j({"a": "x" * summary.MAX_PARSED})) == ([], True)


@pytest.mark.parametrize("ctype,body", [
    ("application/json", b"{not json"), ("application/json", b"\xff\xfe{}"), ("application/json", b"[" * 100_000),
    ("application/json", b"1" * 5000), ("application/x-www-form-urlencoded", b"\xff=1"), ("application/x-www-form-urlencoded", b"a=1&&b"),
    ("text/plain", b'{"a": 1}'), ("application/octet-stream", b"\x00\x01"), (None, b"plain words"), ("application/json", b""),
    ("multipart/form-data; boundary=x", b"--x\r\n"),
])
def test_a_body_that_is_not_what_it_says_has_no_rows(ctype, body):
    assert rows(ctype, body) == ([], False)


def nothing_hides(text: str, newline: bool) -> bool:
    return not any((c != "\n" or not newline) and (unicodedata.category(c) in _HIDDEN or c in _BLANK) for c in text)


HOSTILE = ["safe‮gnp.exe", "zero​width", "a\x00b", "line sep", "bell\x07", "ㅤ", "￼", "tab\there", "cr\r\nlf",
           "́́", "   ", "😀 fine", "\U000e0041tag", "esc\x1b[31m", "⠀", "\U0001d159"]


@pytest.mark.parametrize("text", HOSTILE)
def test_nothing_from_the_agent_can_hide_or_reorder_what_is_shown(text):
    """Every string is one Vouch will take: it refuses the whole request for one hidden character."""
    got, _ = rows("application/json", j({text: text, "plain": text, "list": [text]}))
    assert len(got) == 3
    for r in got:
        assert nothing_hides(r["label"], newline=False) and summary._visible(r["label"]), r
        assert nothing_hides(r["value"], newline=True) and (r["value"] == "" or summary._visible(r["value"])), r
    form, _ = rows("application/x-www-form-urlencoded", b"a=" + text.encode("utf-8", "surrogatepass").replace(b"&", b"") if "\ud83d" not in text else b"a=1")
    assert all(nothing_hides(r["value"], True) for r in form)
    call = a_call(reason=text, body=text.encode("utf-8", "surrogatepass") if "\ud83d" not in text else b"x", content_type=text)
    card = api_call(call)
    for field in ("title", "api_description", "rule_name", "reason"):
        assert card[field] is None or (nothing_hides(card[field], False) and summary._visible(card[field]))
    ct = card["raw"]["content_type"]
    assert ct is None or (nothing_hides(ct, False) and summary._visible(ct) and len(ct) <= 100)


def test_the_raw_view_is_the_body_as_sent_or_its_type_and_size():
    assert raw("application/json", b"") is None
    assert raw("application/json", b'{"a": 1}\n') == {"content_type": "application/json", "size_bytes": 9, "truncated": False,
                                                       "binary": False, "text": '{"a": 1}\n'}
    assert raw(None, b"a\tb")["text"] == "a\tb" and raw(None, b"a\tb")["content_type"] is None
    assert raw("text/plain", b" \n\t ") == {"content_type": "text/plain", "size_bytes": 4, "truncated": False, "binary": False, "text": " \n\t "}
    long = raw("text/plain", b"a" * 20_000)
    assert long["truncated"] and long["text"] == "a" * 8192 and long["size_bytes"] == 20_000 and not long["binary"]
    assert not raw("text/plain", b"a" * 8192)["truncated"]
    # The cut does not split a character, and what is sent is never longer than 8192 bytes.
    for lead in range(4):
        cut = raw("text/plain", b"a" * lead + "\U0001f600".encode() * 3000)
        assert cut["truncated"] and len(cut["text"].encode()) <= 8192 and cut["text"].endswith("\U0001f600") and not cut["binary"]
    for body in (b"\xff\xfe\x00\x01", b"PK\x03\x04" + b"\x00" * 100, b"a\x00b", b"line\r\nbreak", "hide‮me".encode(),
                 b"\xc3" * 9000, "́".encode()):
        assert raw("application/zip", body) == {"content_type": "application/zip", "size_bytes": len(body), "truncated": False,
                                                 "binary": True, "text": None}, body
    assert raw("x" * 500, b"a")["content_type"] == "x" * 99 + "…"


def a_call(method="POST", path="/api/v3/movie", query=None, reason="add a film", content_type="application/json",
           body=b'{"title": "Dune", "password": "hunter2"}', description="Radarr (movies)"):
    rule = Rule("change movies", ("POST /api/v3/movie", "DELETE /api/v3/movie/*"), "timed")
    grant = Grant("radarr", "https://radarr.lan:7878", "vault://kv/radarr#key", ("research",), (rule,), description=description,
                  header="X-Api-Key: {secret}")
    return Call("research", grant, rule, method, path, query, reason, content_type, body)


def test_the_whole_card():
    assert api_call(a_call(query="tmdbId=438631&x=%20")) == {
        "title": "Send to movie", "api_name": "radarr", "api_description": "Radarr (movies)", "rule_name": "change movies",
        "rule_matches": ["POST /api/v3/movie", "DELETE /api/v3/movie/*"], "method": "POST", "path": "/api/v3/movie",
        "query": "tmdbId=438631&x=%20", "reason": "add a film",
        "body_rows": [{"label": "title", "value": "Dune"}, {"label": "password", "value": HIDDEN_VALUE}], "body_rows_truncated": False,
        "raw": {"content_type": "application/json", "size_bytes": 40, "truncated": False, "binary": False,
                "text": '{"title": "Dune", "password": "hunter2"}'}}
    bare = api_call(a_call(method="GET", body=b"", reason=None, content_type=None, description=None))
    assert (bare["raw"], bare["body_rows"], bare["reason"], bare["api_description"], bare["query"]) == (None, [], None, None, None)
    assert api_call(a_call(query=""))["query"] is None
    json.dumps(bare)


@pytest.mark.parametrize("change", [{"path": "/" + "a" * 2048}, {"path": "/a b"}, {"path": "/café"}, {"path": "/a?b"}, {"path": "a"},
                                    {"path": "/a\x7f"}, {"query": "a" * 2049}, {"query": "a b"}, {"query": "é"}, {"query": "a\n"}])
def test_a_call_that_cannot_be_shown_is_not_asked_about(change):
    with pytest.raises(Unshowable):
        api_call(a_call(**change))
