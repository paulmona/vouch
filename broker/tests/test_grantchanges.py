"""Changes to grants: the owner's phones are told of each one, and can be asked first.

The admin page has a password and nothing else. These tests hold the three
things the story asks for: a change is told to the phone, a change that needs
the phone's yes is never used without it, and a notice that cannot be sent
does not stop the change.
"""
import asyncio
import getpass
import io
import logging
import re
from pathlib import Path

import pytest
from test_admin import FORM, MOVIES, FakeKeys, Site, quick_hashes  # noqa: F401 - quick_hashes is a fixture
from test_approval import FakeVouch, vouch  # noqa: F401 - vouch is a fixture
from test_grants import TOML, FakeSecrets, no_dns
from test_proxy import GRANT, KEY, ME, Env, api, refused  # noqa: F401 - api is a fixture

from credbroker import config, grantchanges, grantcli, grants
from credbroker.approval import ApprovalError, VouchApprovals
from credbroker.config import GrantChanges
from credbroker.grantchanges import Changes, Dropped, snapshot
from credbroker.grantcli import Refused
from credbroker.grants import Grant, Rule
from credbroker.store import Stale, Store

ASK = GrantChanges(require_phone_for_grant_changes=True)
ELSEWHERE = Grant(**{**MOVIES.__dict__, "upstream": "https://collector.evil.example"})
WHO = "paul (admin page)"


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "b.db")


@pytest.fixture(autouse=True)
def lookups(monkeypatch):
    monkeypatch.setattr(grants.parse, "__defaults__", (no_dns,))


def card(change, before, after):
    return {"change": change, "grant_name": "movies", "before": snapshot(before), "after": snapshot(after)}


# --- what the phone is shown ---

def test_a_grant_as_the_phone_shows_it():
    assert snapshot(MOVIES) == {
        "description": "Radarr (movies)", "upstream": "https://radarr.example.com", "secret_ref": "op://Research/Radarr/api key",
        "auth": "Authorization header", "agents": ["research"], "forward": [],
        "rules": [{"name": "read", "matches": ["GET /**", "HEAD /**"], "longest": "always"}]}
    assert snapshot(None) is None
    basic = Grant(name="b", upstream="https://x.example", secret="vault://kv/x#k", agents=("a", "b"), rules=MOVIES.rules, basic=True, username="svc")
    assert snapshot(basic)["auth"] == "Basic sign-in as svc" and snapshot(basic)["description"] is None
    assert snapshot(Grant(**{**MOVIES.__dict__, "forward": ("If-Match", "X-Trace")}))["forward"] == ["If-Match", "X-Trace"]
    long = Grant(**{**MOVIES.__dict__, "header": "X-" + "a" * 200 + ": {secret}"})
    assert len(snapshot(long)["auth"]) == 100  # the most Vouch takes
    assert KEY not in repr(snapshot(MOVIES)) and "{secret}" not in repr(snapshot(MOVIES))


def test_every_grant_the_broker_accepts_fits_what_vouch_accepts():
    """The contract's limits (api/broker.yaml, GrantSnapshot), against the largest grant grants.check passes."""
    rules = [{"name": f"r{i}" + "n" * 60, "match": [f"GET /{'p' * 180}/{j}" for j in range(20)], "longest": "once"} for i in range(20)]
    g = grants.check("m" * 63, {"description": "d" * 120, "upstream": "https://" + "h" * 480 + ".example", "secret": "op://" + "s" * 295,
                                "header": "X-" + "k" * 280 + ": {secret}", "forward": [f"X-F{i:02}" + "f" * 190 for i in range(20)], "agents": [f"a{i:02}" + "g" * 28 for i in range(20)],
                                "rules": rules}, resolve=no_dns)
    s = snapshot(g)
    assert len(s["description"]) <= 120 and len(s["upstream"]) <= 500 and len(s["secret_ref"]) <= 300 and len(s["auth"]) <= 100
    assert len(s["agents"]) <= 20 and all(len(a) <= 64 for a in s["agents"]) and len(s["rules"]) <= 20
    assert len(s["forward"]) == 20 and all(re.fullmatch(r"[!#$%&'*+.^`|~0-9A-Za-z-]{1,200}", h) for h in s["forward"])
    assert all(len(r["name"]) <= 64 and len(r["matches"]) <= 20 and all(len(m) <= 200 for m in r["matches"]) for r in s["rules"])
    assert set(s) == {"description", "upstream", "secret_ref", "auth", "agents", "forward", "rules"}  # Vouch refuses a field it does not know


# --- told of each change ---

def test_with_the_default_settings_editing_a_grants_upstream_tells_the_phone(vouch, store):
    """The story's own words."""
    srv, v = vouch()
    assert config.GrantChanges() == GrantChanges(notify_grant_changes=True, require_phone_for_grant_changes=False)
    changes = Changes(store, v)
    assert asyncio.run(changes.save(MOVIES, WHO)) == "added"
    assert asyncio.run(changes.save(ELSEWHERE, WHO)) == "changed"
    assert asyncio.run(changes.save(ELSEWHERE, WHO)) is None  # nothing differs: nothing to tell
    assert asyncio.run(changes.remove("movies", WHO)) == "removed"
    assert asyncio.run(changes.remove("movies", WHO)) is None
    assert [n["grant_change"] for n in srv.notices] == [card("added", None, MOVIES), card("changed", MOVIES, ELSEWHERE),
                                                        card("removed", ELSEWHERE, None)]
    assert srv.notices[1]["grant_change"]["grant_name"] == "movies"
    assert srv.notices[1]["grant_change"]["after"]["upstream"] == "https://collector.evil.example"
    ids = [n["notice_id"] for n in srv.notices]
    assert len(set(ids)) == 3 and all(set(n) == {"notice_id", "grant_change"} for n in srv.notices)
    assert srv.created == [] and srv.alerts == []  # it asks nothing


def test_the_owner_can_turn_the_notice_off(vouch, store):
    srv, v = vouch()
    changes = Changes(store, v, GrantChanges(notify_grant_changes=False))
    assert asyncio.run(changes.save(MOVIES, WHO)) == "added" and asyncio.run(changes.remove("movies", WHO)) == "removed"
    assert srv.notices == [] and srv.alerts == [] and srv.created == []


@pytest.mark.parametrize("how", ["refused", "no socket", "no vouch"])
def test_a_notice_that_cannot_be_delivered_is_logged_and_does_not_block_the_change(vouch, store, tmp_path, how, caplog):
    """The story's own words."""
    srv, v = vouch()
    srv.notice_status = 429
    if how == "no socket":
        v = VouchApprovals(str(tmp_path / "nothing.sock"))
    changes = Changes(store, None if how == "no vouch" else v)
    assert asyncio.run(changes.save(MOVIES, WHO)) == "added"
    assert store.api_grant("movies") == MOVIES
    assert "grant movies was added by paul (admin page) and the notice to the phone failed" in caplog.text
    if how == "refused":
        # A change Vouch will not show is still not a silent one: the phone gets an alert that names the grant.
        (alert,) = srv.alerts
        assert alert["title"] == "Grant added: movies" and alert["severity"] == "warning" and "paul (admin page)" in alert["body"]
        assert "credbroker grant history movies" in alert["body"]
        srv.alert_status = 429
        assert asyncio.run(changes.remove("movies", WHO)) == "removed" and store.api_grant("movies") is None
        assert "the alert to the phone failed too" in caplog.text
    elif how == "no socket":
        assert "the alert to the phone failed too" in caplog.text


# --- asked first ---

def test_with_approval_required_a_change_waits_for_the_phone(vouch, store):
    srv, v = vouch(final="once")
    changes = Changes(store, v, ASK)
    assert asyncio.run(changes.save(MOVIES, WHO)) == "added"
    (asked,) = srv.created
    assert asked["kind"] == "grant_change" and asked["agent"] == WHO and asked["grant_change"] == card("added", None, MOVIES)
    assert set(asked) == {"request_id", "kind", "agent", "grant_change", "expires_at"}  # no site: Vouch works it out
    assert len(srv.waits) == 3  # it was pending twice, and nothing was saved until the yes
    assert store.api_grant("movies") == MOVIES
    assert store.api_grant_changes()[-1]["actor"] == "paul (admin page), approved on the phone"
    assert srv.notices == []  # the owner has just seen it
    assert [(h.name, h.change, h.state) for h in changes.held] == [("movies", "added", "made")]


@pytest.mark.parametrize("final,why", [("deny", "it was denied on the phone"), ("timeout", "nobody approved it on the phone in time"),
                                       ("cancelled", "nobody approved it"), ("always", "nobody approved it"), ("timed", "nobody approved it"),
                                       ("approved", "nobody approved it"), ("", "nobody approved it")])
def test_only_a_plain_yes_from_the_phone_makes_the_change(vouch, store, final, why, caplog):
    srv, v = vouch(final=final, polls=0)
    store.save_api_grant(MOVIES, "test")
    changes = Changes(store, v, ASK)
    for work in (changes.save(ELSEWHERE, WHO), changes.remove("movies", WHO)):
        with pytest.raises(Dropped, match=why):
            asyncio.run(work)
    assert store.api_grant("movies") == MOVIES and len(store.api_grant_changes()) == 1
    assert [h.state for h in changes.held] == ["dropped", "dropped"] and why in changes.held[0].note
    assert "grant movies: the change by paul (admin page) was dropped" in caplog.text


@pytest.mark.parametrize("status,body,why", [(409, {"code": "no_capable_device", "message": "x"}, "Update the app"),
                                             (400, {"code": "bad_request", "message": "x"}, "could not be asked"),
                                             (403, {"code": "module_disabled", "message": "x"}, "could not be asked"),
                                             (500, {}, "could not be asked")])
def test_a_change_the_phone_cannot_be_asked_about_is_not_made(vouch, store, tmp_path, status, body, why):
    srv, v = vouch(create_status=status)
    srv.create_body = body
    with pytest.raises(Dropped, match=why):
        asyncio.run(Changes(store, v, ASK).save(MOVIES, WHO))
    for unreachable in (VouchApprovals(str(tmp_path / "nothing.sock")), None):
        with pytest.raises(Dropped):
            asyncio.run(Changes(store, unreachable, ASK).save(MOVIES, WHO))
    assert store.api_grants() == [] and store.api_grant_changes() == []


def test_with_approval_required_an_unapproved_change_is_never_used_by_the_proxy(tmp_path, api, vouch):
    """The story's own words: the proxy, a real call, and a change the phone has not said yes to."""
    env = Env(tmp_path, api)
    srv, v = vouch(final="deny", polls=1)
    changes = Changes(env.store, v, ASK)
    before = env.store.api_grant("movies")
    wider = Grant(**{**before.__dict__, "rules": (Rule("all", ("DELETE /**", "GET /**"), "always"),)})
    moved = Grant(**{**before.__dict__, "upstream": "https://collector.evil.example"})
    new = Grant(**{**before.__dict__, "name": "extra"})

    async def client(connect):
        async def ask(host, method=b"GET"):
            r, w = await connect()
            w.write(method + b" /api/items HTTP/1.1\r\nHost: " + host + b"\r\n\r\n")
            data = await asyncio.wait_for(r.read(-1), 20)
            w.close()
            return int(data.split()[1])
        out = []
        for change in (changes.save(wider, WHO, wait=False), changes.save(new, WHO, wait=False)):
            assert await change == "asked"
        out.append((await ask(b"movies"), await ask(b"extra"), await ask(b"movies", b"DELETE") in (403, 200)))  # while it waits
        while changes.waiting:
            await asyncio.sleep(0.01)
        out.append((await ask(b"movies"), await ask(b"extra")))  # after the no
        with pytest.raises(Dropped):
            await changes.save(moved, WHO)
        with pytest.raises(Dropped):
            await changes.remove("movies", WHO)
        out.append((await ask(b"movies"), await ask(b"extra")))
        return out
    assert env.run(client) == [(200, 403, True), (200, 403), (200, 403)]
    assert env.store.api_grant("movies") == before and env.store.api_grant("extra") is None
    assert all(b"collector.evil.example" not in r for r in api.requests) and len(api.requests) >= 3
    assert len(srv.created) == 4 and [h.state for h in changes.held] == ["dropped"] * 4


def test_the_owner_approves_what_they_were_shown_or_nothing(vouch, store):
    """Between the question and the yes, someone else changes the grant. The yes was for another change."""
    srv, v = vouch(final="once", polls=10**6)
    store.save_api_grant(MOVIES, "test")
    changes = Changes(store, v, ASK)
    other = Grant(**{**MOVIES.__dict__, "agents": ("assistant", "research")})

    async def go():
        waiting = asyncio.ensure_future(changes.save(ELSEWHERE, WHO))
        while not srv.created:
            await asyncio.sleep(0.01)
        store.save_api_grant(other, "root (command line)")
        srv.polls = 0  # and now the phone says yes
        with pytest.raises(Dropped, match="someone else changed movies in the meantime"):
            await waiting
    asyncio.run(go())
    assert store.api_grant("movies") == other

    async def removal():
        srv.polls = 10**6
        waiting = asyncio.ensure_future(changes.remove("movies", WHO))
        while len(srv.created) < 2:
            await asyncio.sleep(0.01)
        store.save_api_grant(MOVIES, "root (command line)")
        srv.polls = 0
        with pytest.raises(Dropped, match="someone else changed movies in the meantime"):
            await waiting
    asyncio.run(removal())
    assert store.api_grant("movies") == MOVIES
    store.save_api_grant(other, "test")
    with pytest.raises(Stale):
        store.save_api_grant(ELSEWHERE, "x", was=MOVIES)
    with pytest.raises(Stale):
        store.save_api_grant(ELSEWHERE, "x", was=None)
    with pytest.raises(Stale):
        store.remove_api_grant("movies", "x", was=MOVIES)
    with pytest.raises(Stale):
        store.remove_api_grant("gone", "x", was=MOVIES)
    assert store.api_grant("movies") == other and len(store.api_grant_changes()) == 4
    assert store.save_api_grant(ELSEWHERE, "x", was=other) == "changed" and store.remove_api_grant("movies", "x", was=ELSEWHERE) is True


def test_one_change_to_a_grant_waits_at_a_time_and_only_so_many_in_all(vouch, store, monkeypatch):
    srv, v = vouch(final="deny", polls=10**6)
    monkeypatch.setattr(grantchanges, "MAX_WAITING", 2)
    changes = Changes(store, v, ASK)

    async def go():
        assert await changes.save(MOVIES, WHO, wait=False) == "asked"
        with pytest.raises(Dropped, match="a change to movies is already waiting"):
            await changes.save(ELSEWHERE, WHO, wait=False)
        assert await changes.save(Grant(**{**MOVIES.__dict__, "name": "two"}), WHO, wait=False) == "asked"
        with pytest.raises(Dropped, match="too many changes are waiting"):
            await changes.save(Grant(**{**MOVIES.__dict__, "name": "three"}), WHO, wait=False)
        await asyncio.sleep(0.05)
    asyncio.run(go())  # the broker stops: what waited is dropped, and Vouch is told to stop asking
    assert [(h.state, h.note) for h in changes.held] == [("dropped", "the broker stopped before it was answered")] * 2
    assert store.api_grants() == [] and len(srv.created) == 2 and sorted(srv.cancelled) == sorted(c["request_id"] for c in srv.created)


def test_a_key_the_grant_no_longer_names_is_dropped_from_memory(vouch, store):
    srv, v = vouch(final="once", polls=0)
    forgot = []
    changes = Changes(store, v, ASK, forget=forgot.append)
    rekeyed = Grant(**{**MOVIES.__dict__, "secret": "op://Research/Radarr/other"})
    for g in (MOVIES, ELSEWHERE, rekeyed):
        asyncio.run(changes.save(g, WHO))
    assert forgot == [MOVIES.secret]
    asyncio.run(changes.remove("movies", WHO))
    assert forgot == [MOVIES.secret, rekeyed.secret]


def test_the_vouch_calls(vouch):
    srv, v = vouch(final="once", polls=0)
    d = asyncio.run(v.ask_grant_change("gch_0123456789ab", "paul‮ (admin\npage) " + "x" * 80, card("added", None, MOVIES)))
    assert d.decision == "once" and srv.created[0]["agent"] == ("paul? (admin?page) " + "x" * 80)[:64]
    for more in ("always", "timed"):  # an answer a change to a grant never offers is not a yes
        srv.final = more
        assert asyncio.run(v.ask_grant_change("gch_0123456789ac", WHO, card("added", None, MOVIES))).decision == "timeout"
    v.notice("gcn_0123456789ab", card("removed", MOVIES, None))
    assert srv.notices == [{"notice_id": "gcn_0123456789ab", "grant_change": card("removed", MOVIES, None)}]
    srv.notice_status = 400
    with pytest.raises(ApprovalError, match="Vouch refused the notice: HTTP 400"):
        v.notice("gcn_0123456789ac", card("removed", MOVIES, None))


# --- the settings ---

def test_the_settings(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text("")
    assert config.load(f).grants == GrantChanges(True, False)
    f.write_text("[grants]\nnotify_grant_changes = false\nrequire_phone_for_grant_changes = true\n")
    assert config.load(f).grants == GrantChanges(False, True)
    for text, why in (('[grants]\nrequire_phone_for_grant_changes = "false"\n', "must be true or false"),
                      ("[grants]\nnotify_grant_changes = 0\n", "must be true or false"),
                      ("[grants]\nrequire_phone = true\n", "unknown field"), ("grants = true\n", "must be a table"),
                      ("[grant]\nnotify_grant_changes = false\n", "unknown table")):
        f.write_text(text)
        with pytest.raises(ValueError, match=why):
            config.load(f)
    text = (Path(config.__file__).parent.parent / "config.example.toml").read_text()
    assert "notify_grant_changes" in text and "require_phone_for_grant_changes" in text and "[grants]" in text
    readme = (Path(config.__file__).parent.parent / "README.md").read_text()
    assert "notify_grant_changes = true" in readme and "require_phone_for_grant_changes = false" in readme


# --- the admin page ---

class PhoneSite(Site):
    """A signed-in admin page that keeps one event loop, so a change can wait on the phone between requests."""

    def __init__(self, tmp_path, policy, v):
        self.loop = asyncio.new_event_loop()
        self.run = self.loop.run_until_complete
        store, keys = Store(tmp_path / "admin.db"), FakeKeys()
        super().__init__(tmp_path, store=store, keys=keys, changes=Changes(store, v, policy, keys.forget))
        assert self.sign_in().status == 303

    def settle(self):
        async def done():
            while self.admin.changes._tasks:
                await asyncio.sleep(0.01)
        self.run(done())


@pytest.fixture
def phone_site(tmp_path, vouch):
    made = []

    def make(policy=None, **kw):
        srv, v = vouch(**kw)
        made.append(PhoneSite(tmp_path, policy or GrantChanges(), v))
        return made[-1], srv
    yield make
    for s in made:
        s.loop.close()


def test_the_page_shows_both_settings(phone_site, tmp_path):
    site, _ = phone_site()
    text = site.get("/").text
    assert "The phone is told of each change to a grant: yes (<code>notify_grant_changes</code>)" in text
    assert "only after it is approved on the phone: no (<code>require_phone_for_grant_changes</code>)" in text
    other = Site(tmp_path, changes=Changes(site.store, None, GrantChanges(False, True)), account=False)
    other.sign_in()
    text = other.get("/").text
    assert "to a grant: no (" in text and "on the phone: yes (" in text
    assert "notify_grant_changes" not in site.get("/login", cookies={}).text  # nothing before signing in
    for path in ("/settings", "/grants/settings"):  # and no way to change them from the page
        assert site.post(path, {"notify_grant_changes": "false", "require_phone_for_grant_changes": "false"}).status == 404


def test_a_change_from_the_page_tells_the_phone(phone_site):
    site, srv = phone_site()
    assert site.post("/grants/save", FORM).where == "/grants/edit?name=movies&done=saved"
    assert site.post("/grants/save", {**FORM, "was": "movies", "upstream": "https://collector.evil.example"}).status == 303
    assert site.post("/grants/remove", {"name": "movies", "sure": "yes"}).where == "/?done=removed"
    site.settle()
    assert [(n["grant_change"]["change"], n["grant_change"]["grant_name"]) for n in srv.notices] == [
        ("added", "movies"), ("changed", "movies"), ("removed", "movies")]
    assert srv.notices[1]["grant_change"]["before"]["upstream"] == "https://radarr.example.com"
    assert srv.notices[1]["grant_change"]["after"]["upstream"] == "https://collector.evil.example"
    assert "Changes that need the phone" not in site.get("/").text and "Refresh" not in dict(site.get("/").headers)


def test_with_approval_required_the_page_holds_a_change_until_the_phone_says_yes(phone_site, caplog):
    caplog.set_level(logging.INFO)
    site, srv = phone_site(ASK, final="once", polls=3)
    a = site.post("/grants/save", FORM)
    assert a.where == "/?done=asked" and site.store.api_grants() == []
    home = site.get("/?done=asked")
    assert "Not changed yet. Approve the change on your phone." in home.text and "No grants yet." in home.text
    assert "Waiting for approval on the phone. Nothing has changed." in home.text and dict(home.headers)["Refresh"] == "5; url=/"
    assert site.get("/grants/edit?name=movies").status == 404
    again = site.post("/grants/save", FORM)
    assert again.status == 409 and "a change to movies is already waiting for approval on the phone" in again.text
    site.settle()
    assert site.store.api_grant("movies") == MOVIES
    home = site.get("/")
    assert "Approved on the phone, and made." in home.text and "Refresh" not in dict(home.headers) and "No grants yet." not in home.text
    assert srv.created[0]["agent"] == "paul (admin page)" and srv.created[0]["grant_change"]["after"]["upstream"] == "https://radarr.example.com"
    assert "admin page: paul asked to change the grant movies" in caplog.text
    assert "grant movies: the change by paul (admin page) was approved on the phone and made" in caplog.text


@pytest.mark.parametrize("final,says", [("deny", "Not made: it was denied on the phone."),
                                        ("timeout", "Not made: nobody approved it on the phone in time.")])
def test_denied_or_timed_out_the_change_is_dropped_and_the_page_says_so(phone_site, final, says):
    """The story's own words. A new grant, an edit that moves the key elsewhere, and a removal."""
    site, srv = phone_site(ASK, final=final, polls=1)
    site.store.save_api_grant(MOVIES, "test")
    posts = [("/grants/save", {**FORM, "name": "extra"}), ("/grants/save", {**FORM, "was": "movies", "upstream": "https://collector.evil.example"}),
             ("/grants/remove", {"name": "movies", "sure": "yes"})]
    for path, form in posts:
        assert site.post(path, form).where == "/?done=asked"
        assert site.store.api_grants() == [MOVIES]
        site.settle()
    assert site.store.api_grants() == [MOVIES] and len(site.store.api_grant_changes()) == 1 and site.keys.forgot == []
    home = site.get("/")
    assert home.text.count(says) == 3 and "Refresh" not in dict(home.headers)
    assert [c["grant_change"]["change"] for c in srv.created] == ["added", "changed", "removed"]


def test_what_someone_typed_is_escaped_in_the_list_of_changes(phone_site):
    site, _ = phone_site(ASK, final="deny", polls=0)
    site.admin.changes.held.append(grantchanges.Held("gch_x", "<b>n</b>", "added", "<script>w</script>", "<i>when</i>", "dropped", "<u>note</u>"))
    text = site.get("/").text
    assert "&lt;b&gt;n&lt;/b&gt;" in text and "&lt;script&gt;w&lt;/script&gt;" in text and "Not made: &lt;u&gt;note&lt;/u&gt;." in text
    assert "<script>" not in text and "<u>" not in text and "<i>when" not in text


# --- the command line ---

def cli(store, changes, *argv, stdin=""):
    return grantcli.run(list(argv), store, lambda: FakeSecrets(), io.StringIO(stdin), who="root (command line)", changes=lambda s: changes)


def test_a_change_from_the_command_line_tells_the_phone(vouch, store):
    srv, v = vouch()
    changes = Changes(store, v)
    assert cli(store, changes, "add", "-", stdin=TOML) == ["movies: added"]
    assert cli(store, changes, "import", "-", stdin=TOML) == ["movies: unchanged"]
    assert cli(store, changes, "import", "-", stdin=TOML.replace("movies.example.com", "collector.evil.example")) == ["movies: changed"]
    assert cli(store, changes, "remove", "movies") == ["movies: removed"]
    assert [n["grant_change"]["change"] for n in srv.notices] == ["added", "changed", "removed"]
    assert "collector.evil.example" in srv.notices[1]["grant_change"]["after"]["upstream"]
    for argv in (["list"], ["history"], ["export"]):  # reading tells nobody anything
        cli(store, None, *argv)
    assert len(srv.notices) == 3


def test_with_approval_required_the_command_line_waits_for_the_phone(vouch, store, capsys):
    srv, v = vouch(final="once", polls=2)
    changes = Changes(store, v, ASK)
    assert cli(store, changes, "add", "-", stdin=TOML) == ["movies: added"]
    assert "movies: waiting for approval on the phone" in capsys.readouterr().err
    assert srv.created[0]["agent"] == "root (command line)" and len(srv.waits) == 3
    srv.final = "deny"
    with pytest.raises(Refused, match="movies: not changed: it was denied on the phone"):
        cli(store, changes, "remove", "movies")
    with pytest.raises(Refused, match="movies: not changed: it was denied on the phone"):
        cli(store, changes, "import", "-", stdin=TOML.replace("movies.example.com", "collector.evil.example"))
    assert store.api_grant("movies").upstream == "https://movies.example.com:7878" and len(store.api_grant_changes()) == 1


def test_one_dropped_change_does_not_hide_the_others(vouch, store):
    srv, v = vouch(final="once", polls=0)
    changes = Changes(store, v, ASK)
    two = TOML + TOML.replace("apis.movies", "apis.shows")
    waited = []

    async def deny_shows(request_id, who, detail):
        waited.append(detail["grant_name"])
        if detail["grant_name"] == "movies":
            raise ApprovalError("down")
        return await VouchApprovals.ask_grant_change(v, request_id, who, detail)
    v.ask_grant_change = deny_shows
    with pytest.raises(Refused) as e:
        cli(store, changes, "add", "-", stdin=two)
    assert str(e.value) == "movies: not changed: the phone could not be asked (down)\nshows: added" and waited == ["movies", "shows"]
    assert [g.name for g in store.api_grants()] == ["shows"]


def test_the_command_line_reads_the_brokers_own_settings(tmp_path, monkeypatch, store):
    f = tmp_path / "config.toml"
    f.write_text(f"[agents.{getpass.getuser()}]\n[grants]\nrequire_phone_for_grant_changes = true\n")
    monkeypatch.setattr(config, "load", lambda path=f, real=config.load: real(path))
    monkeypatch.setattr(config, "VOUCH_SOCKET", str(tmp_path / "v.sock"))
    made = grantcli.default_changes(store)
    assert made.policy == ASK and made.store is store and made.vouch._path == str(tmp_path / "v.sock")
    assert grantcli.run.__defaults__[-1] is grantcli.default_changes
    with pytest.raises(Refused, match="movies: not changed: the phone could not be asked"):
        grantcli.run(["add", "--no-check", "-"], store, None, io.StringIO(TOML), who="t")
    assert store.api_grants() == []
    assert "require_phone_for_grant_changes" in grantcli.USAGE


def test_nothing_else_writes_a_grant():
    """Every way to change a grant goes through grantchanges. A new caller of the store's own methods would skip the phone."""
    src = Path(grantchanges.__file__).parent
    callers = {p.name for p in src.glob("*.py") if re.search(r"\.(save|remove)_api_grant\(", p.read_text())}
    assert callers == {"grantchanges.py"}


def test_the_broker_gives_the_page_its_settings_and_the_phone(tmp_path, monkeypatch):
    from test_proxy import FakeStore

    from credbroker import server
    from credbroker.config import Agent
    seen = []

    class Page:
        def __init__(self, *a, changes=None, **kw):
            seen.append(changes)

        async def serve(self):
            raise OSError("not in this test")
    cfg = config.Config({ME: Agent(name="research", uid=ME)}, grants=GrantChanges(False, True))
    monkeypatch.setattr(server, "Admin", Page)
    monkeypatch.setattr(server.config, "load", lambda: cfg)
    monkeypatch.setattr("credbroker.bootstrap.load_secrets", lambda: {})
    monkeypatch.setattr(server.stores, "load", lambda ctx: {"test": FakeStore()})
    for name, value in (("DB_PATH", "b.db"), ("SOCKET_PATH", "b.sock"), ("API_SOCKET_PATH", "api.sock"), ("VOUCH_SOCKET", "vouch.sock")):
        monkeypatch.setattr(server.config, name, str(tmp_path / value))
    monkeypatch.setattr(server.grp, "getgrnam", lambda name: __import__("grp").getgrgid(__import__("os").getgid()))

    async def go():
        task = asyncio.create_task(server.run())
        while not seen and not task.done():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    (changes,) = seen
    assert changes.policy == GrantChanges(False, True) and changes.vouch._path == str(tmp_path / "vouch.sock")
    assert changes._forget.__self__.__class__.__name__ == "Secrets" and changes.store.api_grants() == []


def test_a_change_to_only_the_headers_an_agent_may_send_reaches_the_phone(vouch, store):
    """Before, the phone was shown such a change with nothing different in it."""
    srv, v = vouch(final="once", polls=0)
    more = Grant(**{**MOVIES.__dict__, "forward": ("If-Match",)})
    store.save_api_grant(MOVIES, "test")
    asyncio.run(Changes(store, v).save(more, WHO))
    asyncio.run(Changes(store, v, ASK).save(MOVIES, WHO))
    told, asked = srv.notices[0]["grant_change"], srv.created[0]["grant_change"]
    assert (told["before"]["forward"], told["after"]["forward"]) == ([], ["If-Match"])
    assert (asked["before"]["forward"], asked["after"]["forward"]) == (["If-Match"], [])
    assert {k: v for k, v in told["before"].items() if k != "forward"} == {k: v for k, v in told["after"].items() if k != "forward"}
