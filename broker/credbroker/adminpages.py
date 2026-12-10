"""The admin page's pages: grants, the key picker, the connection test, approvals, the request log.

Every page is made by `admin.page()`, which escapes what is put into it. A
grant goes through `grants.check` exactly as one from the command line does, and
is saved with the account that saved it. Nothing here reads a key's value: the
picker asks the stores for names, and the test asks only whether a key can be read.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import ssl
from datetime import datetime
from urllib.parse import quote, urlsplit

from . import grants, net, openapi
from .admin import Answer, Form, Request, Safe, page, plain, rows, see, table
from .grantchanges import Dropped
from .grants import Grant, GrantError
from .openapi import SpecError
from .stores import SecretError

log = logging.getLogger("credbroker")

CONNECT_TIMEOUT = 10
BEARER, API_KEY = "Authorization: Bearer {secret}", "X-Api-Key: {secret}"
# The two rule presets. Reading is allowed for as long as the owner says on the phone. Anything that
# changes something is asked about each time unless the owner edits the rule to allow longer.
READ = {"name": "read", "match": ["GET /**", "HEAD /**"], "longest": "always"}
WRITE = {"name": "write", "match": ["POST /**", "PUT /**", "PATCH /**", "DELETE /**"], "longest": "once"}
LONGEST = {"once": "Each call is asked about", "timed": "Up to 1 hour", "always": "Up to always"}
SPARE_RULES = 2
NOTHING = Safe("")
# What the grant form sends, and so what the picker carries through and hands back untouched.
FIELDS = ("was", "name", "description", "upstream", "ca", "allow_plain_http", "auth", "header", "username", "secret", "agent",
          "forward", "rules", "pick_as", "mode", "spec", "spec_url", "spec_by", "spec_pick")
MAX_SPECS = 8  # API descriptions held in memory, for the forms that are open


def _when(ts: str | None) -> str:
    """A stored time in this machine's own zone."""
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    except (TypeError, ValueError):
        return ts or ""


def _rule_fields(form: Form) -> list[tuple[str, str, list[str]]]:
    """The rule rows that have anything in them: (name, longest, match lines)."""
    out = []
    for i in sorted({int(m.group(1)) for k, _ in form.pairs if (m := re.fullmatch(r"rule_(?:name|match)_([0-9]{1,3})", k))}):
        name = form.one(f"rule_name_{i}").strip()
        match = [line.strip() for line in form.one(f"rule_match_{i}").splitlines() if line.strip()]
        if name or match:
            out.append((name, form.one(f"rule_longest_{i}", "once"), match))
    return out


def tidy_name(typed: str) -> str:
    """A grant's name as it will be kept, from what was typed: "My Radarr!" is my-radarr. The owner is
    not sent back to fix capitals and spaces. An agent calls the grant by this name, so the form shows it."""
    name = re.sub(r"[^a-z0-9_-]", "", re.sub(r"[\s.]+", "-", typed.strip().lower()))
    return name.lstrip("-_")[:63]


def grant_of(form: Form, resolve=net.lookup) -> Grant:
    """The grant a form describes, checked as any grant is. GrantError says what to fix."""
    d: dict = {"upstream": form.one("upstream").strip(), "secret": form.one("secret").strip(), "agents": form.all("agent")}
    for key in ("description", "ca"):
        if form.one(key).strip():
            d[key] = form.one(key).strip()
    if form.one("allow_plain_http"):
        d["allow_plain_http"] = True
    match form.one("auth"):
        case "bearer":
            d["header"] = BEARER
        case "api-key":
            d["header"] = API_KEY
        case "basic":
            d["basic"], d["username"] = True, form.one("username").strip()
        case "custom":
            d["header"] = form.one("header").strip()
        case _:
            raise GrantError("choose how the key is sent")
    if forward := [h.strip() for h in form.one("forward").split(",") if h.strip()]:
        d["forward"] = forward
    match form.one("rules"):
        case "read":
            d["rules"] = [READ]
        case "write":
            d["rules"] = [WRITE]
        case "readwrite":
            d["rules"] = [READ, WRITE]
        case "custom":
            d["rules"] = [{"name": n, "longest": longest, "match": m} for n, longest, m in _rule_fields(form)]
        case _:
            raise GrantError("choose what the agents may call")
    if not d["agents"]:
        raise GrantError("tick at least one agent")
    return grants.check(form.one("name") if form.one("was") else tidy_name(form.one("name")), d, resolve)


def form_of(g: Grant) -> Form:
    """The form that shows a saved grant, with the presets ticked where the grant is exactly one."""
    d = g.as_dict()
    auth = "basic" if g.basic else {BEARER: "bearer", API_KEY: "api-key"}.get(g.header, "custom")
    preset = {(0,): "read", (1,): "write", (0, 1): "readwrite"}.get(tuple(i for r in d["rules"] for i, p in enumerate((READ, WRITE)) if r == p)
                                                                    if all(r in (READ, WRITE) for r in d["rules"]) else None, "custom")
    pairs = [("was", g.name), ("name", g.name), ("description", g.description or ""), ("upstream", g.upstream), ("ca", g.ca or ""),
             ("auth", auth), ("header", g.header or ""), ("username", g.username or ""), ("secret", g.secret),
             ("forward", ", ".join(g.forward)), ("rules", preset), *[("agent", a) for a in g.agents]]
    if g.allow_plain_http:
        pairs.append(("allow_plain_http", "1"))
    for i, r in enumerate(g.rules):
        pairs += [(f"rule_name_{i}", r.name), (f"rule_longest_{i}", r.longest), (f"rule_match_{i}", "\n".join(r.match))]
    return Form(pairs)


def mode_of(form: Form) -> str:
    """Basic shows the few choices most grants need. It hides the rest and changes none of it: what is
    hidden is carried through and saved as it was. A grant that uses something hidden opens in advanced."""
    if form.one("mode") in ("basic", "advanced"):
        return form.one("mode")
    beyond = (form.one("rules") == "custom" or form.one("auth") in ("basic", "custom") or form.one("ca").strip()
              or form.one("forward").strip() or form.one("spec") or form.one("spec_url").strip())
    return "advanced" if beyond else "basic"


def carried(form: Form, without: tuple[str, ...] = ()) -> Safe:
    """A form's fields as hidden inputs, so that a trip through the picker loses nothing typed."""
    return rows(page('<input type="hidden" name="{k}" value="{v}">', k=k, v=v) for k, v in form.pairs
                if (k in FIELDS or k.startswith("rule_")) and k not in without)


def test_connection(g: Grant, addresses: list[str]) -> tuple[bool, str]:
    """Connect to the API and, for https, check its certificate. Nothing is sent: no request, no key."""
    u = urlsplit(g.upstream)
    port = u.port or (443 if u.scheme == "https" else 80)
    if u.scheme == "https" and g.ca and (why := grants.untrusted_file(g.ca, {os.geteuid()})):
        return False, f"The ca file cannot be trusted: {why}."
    try:
        context = ssl.create_default_context(cafile=g.ca) if u.scheme == "https" else None
    except (OSError, ssl.SSLError):
        return False, "The ca file is not a certificate file that can be read."
    last = "no address"
    for ip in addresses:
        try:
            with socket.create_connection((ip, port), CONNECT_TIMEOUT) as sock:
                if context is None:
                    return True, f"Connected to {ip} port {port}. Plain http: there is no certificate, and the key will cross the network unencrypted."
                with context.wrap_socket(sock, server_hostname=u.hostname) as tls:
                    until = (tls.getpeercert() or {}).get("notAfter", "")
                    return True, f"Connected to {ip} port {port}. The certificate is valid for {u.hostname}" + (f", until {until}." if until else ".")
        except ssl.SSLCertVerificationError as e:
            return False, f"The certificate was not accepted: {e.verify_message}."
        except (OSError, ssl.SSLError) as e:
            last = type(e).__name__
    return False, f"Could not connect to port {port} ({last})."


class Pages:
    def __init__(self, admin):
        self.a = admin
        self.specs: dict[str, tuple[openapi.Spec, str]] = {}  # by a token the form carries. Lost on a restart: it is loaded again
        self.routes = {
            ("GET", "/"): self.home, ("GET", "/grants/new"): self.new, ("GET", "/grants/edit"): self.edit,
            ("POST", "/grants/form"): self.again, ("POST", "/grants/save"): self.save, ("POST", "/grants/test"): self.test,
            ("POST", "/grants/remove"): self.remove, ("POST", "/grants/spec"): self.spec, ("POST", "/secrets"): self.pick,
            ("GET", "/approvals"): self.approvals, ("POST", "/approvals/revoke"): self.revoke,
            ("GET", "/log"): self.requests, ("GET", "/history"): self.history,
        }

    def _who(self, req: Request) -> str:
        return f"{req.session.username} (admin page)"

    # --- grants ---

    async def home(self, req: Request) -> Answer:
        found = self.a.store.api_grants()
        grants_table = table(("API", "Address", "Agents", "Rules"), (
            (page('<a href="/grants/edit?name={link}"><strong>{name}</strong></a><br><span class="note">{about}</span>',
                  link=quote(g.name), name=g.name, about=g.description or ""), g.upstream, ", ".join(g.agents),
             rows(page('{name} <span class="note">({longest})</span><br>', name=r.name, longest=LONGEST[r.longest].lower()) for r in g.rules))
            for g in found)) if found else page('<p class="note">No grants yet.</p>')
        note = {"saved": "Saved.", "removed": "Removed.",
                "asked": "Not changed yet. Approve the change on your phone."}.get(req.form.one("done"))
        changes = self.a.changes
        held = page("<h2>Changes that need the phone</h2>{t}", t=table(("When", "Grant", "Who", "What happened"), (
            (_when(h.asked_at), page("{name}<br>{change}", name=h.name, change=h.change), h.who,
             {"waiting": "Waiting for approval on the phone. Nothing has changed.", "made": "Approved on the phone, and made.",
              "dropped": f"Not made: {h.note}."}[h.state])
            for h in reversed(changes.held)))) if changes.held else NOTHING
        policy = page('<p class="note">The phone is told of each change to a grant: {notify} (<code>notify_grant_changes</code>). '
                      "A change takes effect only after it is approved on the phone: {require} (<code>require_phone_for_grant_changes</code>). "
                      "Both are set in the broker's config.toml, under <code>[grants]</code>.</p>",
                      notify="yes" if changes.policy.notify_grant_changes else "no",
                      require="yes" if changes.policy.require_phone_for_grant_changes else "no")
        body = page('<h1>API grants</h1>{note}{table}<p class="actions"><a href="/grants/new"><button type="button">Add a grant</button></a></p>'
                    "{held}{policy}", note=page('<p class="ok">{n}</p>', n=note) if note else Safe(""), table=grants_table, held=held, policy=policy)
        # While a change waits, the page asks again by itself, so the answer from the phone shows without a click.
        return Answer(200, self.a.frame("Grants", body, req.session), headers=(("Refresh", "5; url=/"),) if changes.waiting else ())

    async def new(self, req: Request) -> Answer:
        return self._form(req, Form([("auth", "bearer"), ("rules", "read"), ("mode", req.form.one("mode"))]))

    async def edit(self, req: Request) -> Answer:
        g = self.a.store.api_grant(req.form.one("name"))
        if g is None:
            return plain(404, "No grant of that name.")
        return self._form(req, form_of(g).but(mode=req.form.one("mode")), note="Saved." if req.form.one("done") == "saved" else "")

    async def again(self, req: Request) -> Answer:
        """The form as it was sent, shown again: back from the picker, or asking for more rule rows."""
        form = req.form
        if form.one("picked"):
            form = form.but(secret=form.one("picked"))
        if form.one("to_mode"):
            form = Form([(k, v) for k, v in form.pairs if k not in ("mode", "to_mode")] + [("mode", form.one("to_mode"))])
        return self._form(req, form)

    def _form(self, req: Request, form: Form, error: str = "", note: str = "", results: Safe = NOTHING, status: int = 200) -> Answer:
        was = form.one("was")
        if was and self.a.store.api_grant(was) is None:
            was = ""
        if not was:
            form = Form([(k, tidy_name(v) if k == "name" else v) for k, v in form.pairs])

        def text(name: str, label: str, hint: str = "", fixed: bool = False) -> Safe:
            return page('<label for="{n}">{label}</label><input type="text" id="{n}" name="{n}" value="{v}"{fixed} spellcheck="false" '
                        'autocomplete="off"{plainly}>{hint}', n=name, label=label, v=form.one(name), fixed=Safe(" readonly") if fixed else Safe(""),
                        plainly=NOTHING if name == "description" else Safe(' autocapitalize="none" autocorrect="off"'),  # a phone would capitalise a name
                        hint=page('<div class="note">{h}</div>', h=hint) if hint else Safe(""))

        def radio(name: str, value: str, label: str) -> Safe:
            return page('<label class="pick"><input type="radio" name="{n}" value="{v}"{on}> {label}</label>', n=name, v=value,
                        label=label, on=Safe(" checked") if form.one(name) == value else Safe(""))

        # Those on the grant first, in the grant's own order: saving a grant as it was shown must change nothing.
        names = list(dict.fromkeys([*form.all("agent"), *self.a.agents]))
        agents = rows(page('<label class="pick"><input type="checkbox" name="agent" value="{a}"{on}> {a}</label>', a=a,
                           on=Safe(" checked") if a in form.all("agent") else Safe("")) for a in names)
        filled = _rule_fields(form)
        rules = rows(page(
            '<div class="rule"><label for="rn{i}">Rule name</label><input type="text" id="rn{i}" name="rule_name_{i}" value="{name}">'
            '<label for="rl{i}">The phone may allow</label><select id="rl{i}" name="rule_longest_{i}">{options}</select>'
            '<label for="rm{i}">Calls, one on each line</label><textarea id="rm{i}" name="rule_match_{i}" rows="4" spellcheck="false">'
            "{match}</textarea></div>", i=i, name=name, match="\n".join(match),
            options=rows(page('<option value="{v}"{on}>{label}</option>', v=v, label=label, on=Safe(" selected") if v == longest else Safe(""))
                         for v, label in LONGEST.items()))
            for i, (name, longest, match) in enumerate([*filled, *[("", "once", [])] * SPARE_RULES]))
        pick_as = rows(page('<option value="{a}"{on}>{a}</option>', a=a, on=Safe(" selected") if a == form.one("pick_as") else Safe(""))
                       for a in names)
        mode = mode_of(form)
        basic = mode == "basic"

        def kept(*names: str) -> Safe:
            """Fields that basic does not show, carried as they are."""
            return rows(page('<input type="hidden" name="{k}" value="{v}">', k=k, v=v) for k, v in form.pairs
                        if k in names or ("rule_" in names and k.startswith("rule_")))

        switch = page(
            '<input type="hidden" name="mode" value="{mode}"><p class="actions">'
            '<button class="{b}" formaction="/grants/form" name="to_mode" value="basic">Basic</button>'
            '<button class="{a}" formaction="/grants/form" name="to_mode" value="advanced">Advanced</button></p>'
            '<p class="note">{about}</p>', mode=mode, b="" if basic else "quiet", a="quiet" if basic else "",
            about="Basic shows the choices most grants need." if basic
            else "Advanced shows every setting: your own rules, rules from the API's description, other ways to send the key.")
        own_auth = form.one("auth") in ("basic", "custom")
        own_rules = form.one("rules") == "custom"
        body = page(
            '<h1>{title}</h1>{error}{note}{results}<form method="post" action="/grants/save">'
            '<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="was" value="{was}">{switch}'
            "<fieldset><legend>The API</legend>{name}{description}{upstream}{ca}"
            '<label class="pick"><input type="checkbox" name="allow_plain_http" value="1"{plain}> Allow plain http:// '
            "(private addresses only; the key then crosses the network unencrypted)</label></fieldset>"
            "<fieldset><legend>The key</legend>{secret}"
            '<p class="actions"><span>Pick it, as agent <select name="pick_as">{pick_as}</select></span>'
            '<button class="quiet" formaction="/secrets" name="at" value="op://">from 1Password</button>'
            '<button class="quiet" formaction="/secrets" name="at" value="vault://">from Vault</button></p>'
            "<p><strong>How it is sent</strong></p>{bearer}{apikey}{basic}{username}{custom}{header}</fieldset>"
            "<fieldset><legend>Who may use it</legend>{agents}{forward}</fieldset>"
            "<fieldset><legend>What they may call</legend>{read}{write}{readwrite}{customrules}{spec}{rules}</fieldset>"
            '<p class="actions"><button>Save</button><button class="quiet" formaction="/grants/test">Test connection</button>'
            '<a href="/"><button type="button" class="quiet">Cancel</button></a></p></form>{remove}',
            title=f"Grant: {was}" if was else "Add a grant", csrf=req.session.csrf, was=was,
            error=page('<p class="error">{e}</p>', e=error) if error else Safe(""),
            note=page('<p class="ok">{n}</p>', n=note) if note else Safe(""), results=results,
            name=text("name", "Name", "" if was else "What agents call it, like radarr: lower-case letters, digits, - and _. It cannot be changed later.", bool(was)),
            description=text("description", "Description", "Shown on the phone, like “Radarr (movies)”."),
            upstream=text("upstream", "Address", "Like https://radarr.example.com or https://api.example.com/v1."),
            switch=switch,
            ca=kept("ca") if basic else
            text("ca", "Certificate file (optional)", "The full path of a CA file on the broker's machine, for an API with a private certificate."),
            plain=Safe(" checked") if form.one("allow_plain_http") else Safe(""),
            secret=text("secret", "Where the key is kept", "A reference, never the key itself: op://vault/item/field or vault://mount/path#field."),
            pick_as=pick_as, agents=agents,
            # Basic: the two usual ways to send a key. Another way, set under advanced, is said and kept.
            bearer=Safe('<p class="note">In a way set under Advanced, which is kept.</p>') if basic and own_auth
            else radio("auth", "bearer", "Bearer token (Authorization: Bearer …)"),
            apikey=NOTHING if basic and own_auth else radio("auth", "api-key", "X-Api-Key header"),
            # HTTP Basic authentication is not offered. A grant made in a file may use it: it is then shown, so that it is kept.
            basic=(kept("auth") if own_auth else NOTHING) if basic else
            radio("auth", "basic", "HTTP Basic authentication, with this user name:") if form.one("auth") == "basic" else NOTHING,
            username=kept("username") if basic or form.one("auth") != "basic" else text("username", "User name"),
            custom=NOTHING if basic else radio("auth", "custom", "Another header:"),
            header=kept("header") if basic else text("header", "Header", "Like X-Token: {secret}. The key goes where {secret} is."),
            forward=kept("forward") if basic else
            text("forward", "Extra headers an agent may send (optional)", "Names, with commas between them."),
            read=radio("rules", "read", "Read: look things up. Your phone can allow it once, for an hour or always" if basic
                       else "Read only (GET and HEAD of anything; the phone may allow up to always)"),
            write=radio("rules", "write", "Write: add, change and delete. Your phone is asked each time" if basic
                        else "Write only (POST, PUT, PATCH and DELETE of anything, each asked about)"),
            readwrite=radio("rules", "readwrite", "Read and write: both" if basic
                            else "Read and write (GET and HEAD as above, and POST, PUT, PATCH and DELETE, each asked about)"),
            customrules=(radio("rules", "custom", f"Keep this grant's own rules ({len(filled)}), which are under Advanced")
                         if own_rules else NOTHING) if basic else radio("rules", "custom", "My own rules, below"),
            spec=kept("spec", "spec_url", "spec_by", "spec_pick") if basic else self._spec_part(form),
            rules=kept("rule_") if basic else page(
                '<p class="note">For your own rules, each line is a method and a path, like <code>GET /api/v3/movie/*</code>. '
                "<code>*</code> is one part of the path and <code>**</code> any number of parts.</p>{rules}"
                '<p><button class="quiet" formaction="/grants/form">More rule rows</button></p>', rules=rules),
            remove=page('<form method="post" action="/grants/remove"><fieldset><legend>Remove this grant</legend>'
                        '<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="name" value="{was}">'
                        '<label class="pick"><input type="checkbox" name="sure" value="yes" required> Yes, remove {was}. '
                        'Its approvals end with it.</label><p><button class="danger">Remove</button></p></fieldset></form>',
                        csrf=req.session.csrf, was=was) if was else Safe(""))
        return Answer(status, self.a.frame(f"Grant {was}" if was else "Add a grant", body, req.session))

    def _spec_part(self, form: Form) -> Safe:
        """The part of the form that offers an API's own list of calls, a group at a time."""
        held = self.specs.get(form.one("spec"))
        if held is None:
            return page(
                '<div class="rule"><p><strong>Or tick them from the API\'s own description</strong> '
                '<span class="note">(OpenAPI 3 or Swagger 2.0, as JSON)</span></p>'
                '<label for="spec_url">Address of the description</label><input type="text" id="spec_url" name="spec_url" value="{url}" '
                'spellcheck="false" autocomplete="off" inputmode="url"><p class="actions">'
                '<button class="quiet" formaction="/grants/spec" name="spec_do" value="url">Load from this address</button>'
                '<button class="quiet" formaction="/grants/spec" name="spec_do" value="api">Look for it on the API</button></p>'
                '<p class="note">The broker fetches it without the key. An API that shows its description only to a caller with a key '
                "will not work here.</p></div>", url=form.one("spec_url"))
        spec, source = held
        by = "path" if form.one("spec_by") == "path" else "tag"
        ticked = set(form.all("spec_pick"))

        def tick(kind: str, group: str, ops: list) -> Safe:
            if not ops:
                return NOTHING
            value = f"{kind[0]}:{group}"
            return page('<label><input type="checkbox" name="spec_pick" value="{v}"{on}> {kind} ({n})</label>', v=value, kind=kind,
                        n=len(ops), on=Safe(" checked") if value in ticked else NOTHING)

        items = rows(page(
            '<li><strong>{group}</strong> {read}{write}{hint}<details><summary>{n} calls</summary><ul class="plain">{calls}</ul></details></li>',
            group=group, n=len(ops), read=tick("read", group, [o for o in ops if o.read]),
            write=tick("write", group, [o for o in ops if not o.read]),
            hint=Safe('<span class="warn">may show or change credentials</span>') if any(o.sensitive for o in ops) else NOTHING,
            calls=rows(page('<li><code>{m} {p}</code> <span class="note">{s}</span></li>', m=o.method, p=o.path, s=o.summary) for o in ops))
            for group, ops in openapi.groups(spec, by).items())
        return page(
            '<div class="rule"><input type="hidden" name="spec" value="{token}"><input type="hidden" name="spec_by" value="{by}">'
            '<input type="hidden" name="spec_url" value="{url}">'
            "<p><strong>{title}</strong> <span class=\"note\">{kind}, {n} calls, from <code>{source}</code></span></p>"
            '<p class="note">Tick what the agents may call. Reading and changing are separate rules, and a rule that changes something '
            "asks the phone each time. The marks are a hint from the words in the description: an unmarked group is not thereby safe.</p>"
            '<ul class="plain spec">{items}</ul>{skipped}<p class="actions">'
            '<button formaction="/grants/spec" name="spec_do" value="rules">Replace the rules below with what is ticked</button>'
            '<button class="quiet" formaction="/grants/spec" name="spec_do" value="{other}">Group by {other} instead</button>'
            '<button class="quiet" formaction="/grants/spec" name="spec_do" value="drop">Put the description away</button></p></div>',
            token=form.one("spec"), by=by, url=form.one("spec_url"), title=spec.title, kind=spec.kind, n=len(spec.operations), source=source,
            items=items, other="path" if by == "tag" else "tag",
            skipped=page('<p class="note">{n} calls are left out, because a rule cannot be written for their path: {some}</p>',
                         n=len(spec.skipped), some=", ".join(spec.skipped[:5])) if spec.skipped else NOTHING)

    async def spec(self, req: Request) -> Answer:
        """Load an API's description, or turn what is ticked in one into the form's rule rows. Nothing is saved here."""
        form, what = req.form, req.form.one("spec_do")
        without = Form([(k, v) for k, v in form.pairs if k not in ("spec", "spec_pick", "spec_by")])
        if what in ("url", "api"):
            ca = form.one("ca").strip() or None
            try:
                if what == "url":
                    url = form.one("spec_url").strip()
                    if not url:
                        raise SpecError("give the address of the description")
                    same = urlsplit(url).hostname == urlsplit(form.one("upstream").strip()).hostname
                    data = await asyncio.to_thread(openapi.fetch, url, net.lookup, ca if same else None)
                    spec = await asyncio.to_thread(lambda: openapi.read(openapi.load(data)))
                else:
                    upstream = await asyncio.to_thread(grants._upstream, form.one("upstream").strip(), bool(form.one("allow_plain_http")), net.lookup)
                    found = await asyncio.to_thread(openapi.find, upstream, net.lookup, ca)
                    if found is None:
                        raise SpecError(f"no description was found in the usual places under {upstream}. If the API publishes one, give its address")
                    url, spec = found
            except (SpecError, GrantError, ValueError) as e:
                return self._form(req, without, error=f"Not loaded: {e}.", status=400)
            token = secrets.token_urlsafe(16)
            self.specs[token] = (spec, url.split("?")[0])
            while len(self.specs) > MAX_SPECS:
                del self.specs[next(iter(self.specs))]
            log.info("admin page: %s loaded an API description from %s", req.session.username, url.split("?")[0])
            return self._form(req, without.but(spec=token, spec_url=url), note=f"Loaded the description of {spec.title}. Nothing is changed until you save.")
        held = self.specs.get(form.one("spec"))
        if what == "drop" or held is None:
            return self._form(req, without, error="" if what == "drop" else "The description is no longer held. Load it again.",
                              status=200 if what == "drop" else 400)
        if what in ("tag", "path"):
            return self._form(req, without.but(spec=form.one("spec"), spec_by=what))
        by = "path" if form.one("spec_by") == "path" else "tag"
        chosen = {(v[2:], "read" if v[0] == "r" else "write") for v in form.all("spec_pick") if v[:2] in ("r:", "w:")}
        try:
            rules = openapi.rules_for(held[0], chosen, by)
        except SpecError as e:
            return self._form(req, form, error=f"No rules were made: {e}.", status=400)
        pairs = [(k, v) for k, v in form.pairs if not k.startswith("rule_") and k != "rules"] + [("rules", "custom")]
        for i, r in enumerate(rules):
            pairs += [(f"rule_name_{i}", r["name"]), (f"rule_longest_{i}", r["longest"]), (f"rule_match_{i}", "\n".join(r["match"]))]
        groups = openapi.groups(held[0], by)
        meant = {o.call for (g, kind) in chosen for o in groups.get(g, ()) if o.read == (kind == "read")}
        more = sorted(openapi.covered(held[0], [m for r in rules for m in r["match"]]) - meant)
        also = page('<p class="note">These rules also allow {n} calls the description lists under other groups, because a path such as '
                    "<code>/movie/*</code> takes in every name in that place: {some}{rest}</p>", n=len(more),
                    some=rows(page("<code>{c}</code> ", c=c) for c in more[:12]), rest="…" if len(more) > 12 else "") if more else NOTHING
        return self._form(req, Form(pairs), note=f"{len(rules)} rules made from the ticks. Check them below, then save.", results=also)

    async def _checked(self, req: Request) -> Grant:
        was = req.form.one("was")
        g = await asyncio.to_thread(grant_of, req.form)  # looks up the address of a plain-http API
        if was and was != g.name:
            raise GrantError("a grant's name cannot be changed. Add a new grant and remove this one")
        if not was and self.a.store.api_grant(g.name):
            raise GrantError(f"there is already a grant named {g.name}")
        try:
            self.a.secrets.shape(g.secret)  # a grant whose key can never be read refuses every call
        except SecretError as e:
            raise GrantError(f"the key's reference: {e}") from None
        return g

    async def save(self, req: Request) -> Answer:
        try:
            g = await self._checked(req)
        except GrantError as e:
            return self._form(req, req.form, error=f"Not saved: {e}.", status=400)
        try:
            change = await self.a.changes.save(g, self._who(req), wait=False)
        except Dropped as e:
            return self._form(req, req.form, error=f"Not saved: {e}.", status=409)
        if change:
            log.info("admin page: %s %s the grant %s", req.session.username, "asked to change" if change == "asked" else change, g.name)
        return see("/?done=asked" if change == "asked" else f"/grants/edit?name={quote(g.name)}&done=saved")

    async def remove(self, req: Request) -> Answer:
        name = req.form.one("name")
        if req.form.one("sure") != "yes":
            return plain(400, "Tick the box to remove the grant.")
        try:
            change = await self.a.changes.remove(name, self._who(req), wait=False)
        except Dropped as e:
            return plain(409, f"Not removed: {e}.")
        if change is None:
            return plain(404, "No grant of that name.")
        log.info("admin page: %s %s the grant %s", req.session.username, "asked to remove" if change == "asked" else "removed", name)
        return see(f"/?done={'asked' if change == 'asked' else 'removed'}")

    async def test(self, req: Request) -> Answer:
        """Is the API there, is its certificate good, and can each agent's key be read. No call is made
        to the API and no key is read into view: the page never learns more than yes or no."""
        try:
            g = await asyncio.to_thread(grant_of, req.form)
        except GrantError as e:
            return self._form(req, req.form, error=f"Not tested: {e}.", status=400)
        lines: list[tuple[bool, str]] = []
        host = urlsplit(g.upstream).hostname
        try:
            addresses = [host] if net.is_ip(host) else await asyncio.wait_for(asyncio.to_thread(net.lookup, host), CONNECT_TIMEOUT)
        except (OSError, TimeoutError):
            addresses = []
        if not addresses:
            lines.append((False, f"No address was found for {host}."))
        else:
            lines.append(await asyncio.to_thread(test_connection, g, addresses))
        for agent in g.agents:
            if self.a.secrets is None:
                lines.append((False, "The key store is not available to the admin page."))
                break
            try:
                await self.a.secrets.check(agent, g.secret)
                lines.append((True, f"The key can be read for {agent}."))
            except SecretError as e:
                lines.append((False, f"The key cannot be read for {agent}: {e}."))
        results = page('<ul class="plain">{items}</ul><p class="note">Nothing was sent to the API, and nothing is saved until you press Save.</p>',
                       items=rows(page('<li class="{c}">{t}</li>', c="ok" if ok else "error", t=t) for ok, t in lines))
        return self._form(req, req.form, results=results)

    # --- the key picker ---

    async def pick(self, req: Request) -> Answer:
        form, at = req.form, req.form.one("at")
        agent = form.one("pick_as")
        if at == "vault://" and form.one("folder").strip():
            at = "vault://" + form.one("folder").strip().strip("/") + "/"
        entries, error = [], ""
        if self.a.secrets is None:
            error = "The key store is not available to the admin page."
        elif at != "vault://":
            try:
                entries = await self.a.secrets.browse(agent, at)
            except SecretError as e:
                error = str(e)
        keep = carried(form)
        ask = page('<label for="folder">Vault mount and folder</label><input type="text" id="folder" name="folder" spellcheck="false" '
                   'placeholder="secret/apis"><p><button name="at" value="vault://">Look</button></p>') if at.startswith("vault://") else Safe("")
        items = rows(
            page('<li><button class="link" formaction="/grants/form" name="picked" value="{ref}">{label}</button> <span class="note">{note}</span></li>',
                 ref=e.ref, label=e.label, note=e.note) if e.final else
            page('<li><button class="link" name="at" value="{ref}">{label}</button></li>', ref=e.ref, label=e.label) for e in entries)
        body = page('<h1>Pick the key</h1><p class="note">Looking in <code>{at}</code>{who}. Names only: no value is read into this page.</p>'
                    '{error}<form method="post" action="/secrets"><input type="hidden" name="csrf" value="{csrf}">{keep}{ask}'
                    '<ul class="plain">{items}</ul>{none}<p class="actions"><button class="quiet" formaction="/grants/form">Back to the grant</button></p></form>',
                    at=at, who=f" as {agent}" if at.startswith("op://") else "", csrf=req.session.csrf, keep=keep, ask=ask, items=items,
                    error=page('<p class="error">{e}</p>', e=error) if error else Safe(""),
                    none=page('<p class="note">Nothing here.</p>') if not entries and not error and at != "vault://" else Safe(""))
        return Answer(200, self.a.frame("Pick the key", body, req.session))

    # --- approvals, the request log, the history ---

    async def approvals(self, req: Request) -> Answer:
        def button(**fields) -> Safe:
            return page('<form method="post" action="/approvals/revoke"><input type="hidden" name="csrf" value="{csrf}">{fields}'
                        '<button class="danger">Revoke</button></form>', csrf=req.session.csrf,
                        fields=rows(page('<input type="hidden" name="{k}" value="{v}">', k=k, v=v) for k, v in fields.items()))
        api = [(a["agent"], a["api"], a["rule"], f"until {_when(a['expires_at'])}" if a["kind"] == "timed" else "always",
                _when(a["granted_at"]), button(kind="api", agent=a["agent"], api=a["api"], rule=a["rule"]))
               for a in self.a.store.api_approvals()]
        logins = [(a["agent"], a["login_title"], _when(a["granted_at"]), button(kind="login", agent=a["agent"], login=a["login_id"]))
                  for a in self.a.store.approvals()]
        note = "Revoked." if req.form.one("done") == "revoked" else ""
        body = page('<h1>Approvals in force</h1>{note}<h2>API calls</h2>{api}<h2>Sign-ins</h2>{logins}',
                    note=page('<p class="ok">{n}</p>', n=note) if note else Safe(""),
                    api=table(("Agent", "API", "Rule", "Allowed", "Since", ""), api) if api else page('<p class="note">None.</p>'),
                    logins=table(("Agent", "Login", "Since", ""), logins) if logins else page('<p class="note">None.</p>'))
        return Answer(200, self.a.frame("Approvals", body, req.session))

    async def revoke(self, req: Request) -> Answer:
        f, by = req.form, self._who(req)
        if f.one("kind") == "api":
            done = self.a.store.end_api(f.one("agent"), f.one("api"), f.one("rule"), by)
        elif f.one("kind") == "login":
            done = self.a.store.revoke(f.one("agent"), f.one("login"), by)
        else:
            return plain(400, "Not an approval.")
        if not done:
            return plain(404, "That approval is not in force.")
        log.info("admin page: %s revoked an approval of %s", req.session.username, f.one("agent"))
        return see("/approvals?done=revoked")

    async def requests(self, req: Request) -> Answer:
        found = self.a.store.recent_requests(200)
        log_table = table(("When", "Agent", "What", "Answer", "Result"), (
            (_when(r["ts"]), r["agent"],
             page('{what}<br><span class="note">{reason}</span>', reason=r["reason"] or "",
                  what=page('{api} / {rule}<br><span class="mono">{method} {path}</span>', api=r["api"], rule=r["rule"], method=r["method"],
                            path=r["path"]) if r["kind"] == "api_call"
                  else page("Sign in to {site}<br>{title}", site=r["site"], title=r["login_title"] or "")),
             r["decision"] or "", " ".join(str(x) for x in (r["result"], r["status"]) if x is not None))
            for r in found)) if found else page('<p class="note">Nothing yet.</p>')
        body = page('<h1>Requests</h1><p class="note">The last {n}, newest first. A header or a body is never kept.</p>{table}', n=200,
                    table=log_table)
        return Answer(200, self.a.frame("Requests", body, req.session))

    async def history(self, req: Request) -> Answer:
        def shown(d: dict | None) -> Safe:
            return page("<pre>{t}</pre>", t=json.dumps(d, indent=1, ensure_ascii=False)) if d else Safe("")
        found = list(reversed(self.a.store.api_grant_changes()))[:200]
        changed = table(("When", "Who", "Grant", "Before", "After"), (
            (_when(c["ts"]), c["actor"], page("{grant}<br>{change}", grant=c["grant"], change=c["change"]), shown(c["before"]), shown(c["after"]))
            for c in found)) if found else page('<p class="note">Nothing yet.</p>')
        body = page('<h1>Changes to grants</h1><p class="note">Every change, from this page or the command line, newest first.</p>{table}',
                    table=changed)
        return Answer(200, self.a.frame("Changes", body, req.session))
