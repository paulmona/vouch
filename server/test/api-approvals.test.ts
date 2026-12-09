import assert from "node:assert/strict";
import { copyFileSync, mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { afterEach, test } from "node:test";
import { Alerts } from "../src/alerts.ts";
import { Approvals } from "../src/approvals.ts";
import { parseConfig } from "../src/config.ts";
import { MIGRATIONS_DIR, migrate, openDb } from "../src/db.ts";
import { Devices } from "../src/devices.ts";
import type { PushData } from "../src/fcm.ts";
import { createLogger } from "../src/log.ts";
import { Push } from "../src/push.ts";
import { appRoutes } from "../src/routes/app.ts";
import { brokerRoutes } from "../src/routes/broker.ts";
import { buildListener } from "../src/server.ts";
import { storedGrantChange } from "../src/detail.ts";
import { shownCanonical, shownDigest, type Shown } from "../src/shown.ts";
import { deviceKey, signedHeaders } from "./helpers/attest.ts";

const open: Approvals[] = [];
afterEach(() => { for (const a of open.splice(0)) a.stop(); });

const NEW = ["api_call", "grant_change", "notice"];

function setup() {
  const log = createLogger("error");
  const db = openDb(":memory:");
  const devices = new Devices(db, log);
  const approvals = new Approvals(db, log);
  open.push(approvals);
  approvals.start();
  const pushes: { token: string; data: PushData }[] = [];
  const push = new Push({ send: async (token, data) => { pushes.push({ token, data }); return { result: "sent" }; } },
    devices, log, (id, at) => approvals.markPushSent(id, at));
  approvals.hooks = { created: (a) => void push.request(a), settled: (a) => void push.clear(a) };
  const alerts = new Alerts(db, log);
  alerts.created = (a) => void (a.category === "notice" ? push.notice(a.alert_id) : push.alert(a.alert_id));
  const deps = { log, db, approvals, devices, roots: [] };
  const app = buildListener("app", deps);
  appRoutes(app, { config: parseConfig(""), approvals, devices, alerts, log, roots: [],
    limits: { perIpPerMinute: 1000, perDevicePerMinute: 1000 } });
  const broker = buildListener("broker", deps);
  brokerRoutes(broker, approvals, alerts, devices);

  const phone = (name: string, supports: string[] = NEW) => {
    const decisionKey = deviceKey();
    const transport = deviceKey();
    const d = devices.pair(devices.createSetupToken().token, { name, platform: "android", decision_key: decisionKey.publicKey,
      transport_key: transport.publicKey, push_token: `tok-${name}`, user_auth_bound: "attested", security_level: "tee", supports })!;
    const call = (method: "GET" | "POST", url: string, body = "", key = transport) =>
      app.inject({ method, url, payload: body || undefined,
        headers: { "x-vouch-device": d.device_id, ...signedHeaders(key.privateKey, method, url, body) } });
    return {
      d,
      get: (url: string) => call("GET", url),
      checkin: (body: object) => call("POST", "/v1/devices/me/checkin", JSON.stringify(body)),
      // Like the app: fetch, then answer with the digest of what was fetched.
      decide: async (id: string, decision: string, digest?: string) => {
        const shown = (await call("GET", `/v1/requests/${id}`)).json() as Shown;
        return call("POST", `/v1/requests/${id}/decision`, JSON.stringify({ decision, shown_digest: digest ?? shownDigest(shown) }), decisionKey);
      },
    };
  };
  let n = 0;
  const expires = () => new Date(Date.now() + 300_000).toISOString();
  const post = (url: string, payload: object) => broker.inject({ method: "POST", url, payload });
  const apiCall = (over: Record<string, unknown> = {}, call: Record<string, unknown> = {}) =>
    post("/v1/approvals", { request_id: `req_${String(++n).padStart(6, "0")}`, kind: "api_call", agent: "Research agent",
      site: "movies.example.com", expires_at: expires(), longest: "always", api_call: { ...CALL, ...call }, ...over });
  const grantChange = (g: object = CHANGED, over: Record<string, unknown> = {}) =>
    post("/v1/approvals", { request_id: `req_${String(++n).padStart(6, "0")}`, kind: "grant_change", agent: "Admin page (owner)",
      expires_at: expires(), grant_change: g, ...over });
  const settle = () => new Promise((r) => setImmediate(r));
  return { approvals, alerts, devices, broker, phone, post, apiCall, grantChange, pushes, settle };
}

const CALL = {
  title: "Delete movie 123", api_name: "movies", api_description: "Movie library", rule_name: "change movies",
  rule_matches: ["POST /api/v3/movie", "DELETE /api/v3/movie/*"], method: "DELETE", path: "/api/v3/movie/123",
  query: "deleteFiles=true", reason: "You asked me to remove the duplicate.",
  body_rows: [{ label: "deleteFiles", value: "true" }, { label: "note", value: "two\nlines" }], body_rows_truncated: false,
  raw: { content_type: "application/json", size_bytes: 21, truncated: false, binary: false, text: "{\"deleteFiles\": true}" },
};

const SNAPSHOT = { description: "Movie library", upstream: "https://movies.example.com:7878", secret_ref: "op://Agents/Movies/api key",
  auth: "X-Api-Key header", agents: ["research"], rules: [{ name: "read", matches: ["GET /api/v3/**"], longest: "always" }] };
const CHANGED = { change: "changed", grant_name: "movies", before: SNAPSHOT,
  after: { ...SNAPSHOT, upstream: "https://bücher.example:7878" } };

test("an api_call request reaches a phone with everything its card shows", async () => {
  const s = setup();
  const p = s.phone("a");
  const r = await s.apiCall();
  assert.equal(r.statusCode, 202, r.body);
  const id = r.json().request_id;
  const view = (await p.get(`/v1/requests/${id}`)).json();
  assert.deepEqual({ ...view, created_at: "", expires_at: "" }, { request_id: id, kind: "api_call", agent: "Research agent",
    site: "movies.example.com", login_title: null, created_at: "", expires_at: "", state: "pending", decided_at: null,
    decided_by: null, allowed_decisions: ["once", "timed", "always", "deny"], timed_seconds: 3600, api_call: CALL,
    allowed_until: null });
  assert.deepEqual((await p.get("/v1/requests/pending")).json().requests.map((q: { request_id: string }) => q.request_id), [id]);
});

test("optional api_call fields come back as null, empty or false", async () => {
  const s = setup();
  const p = s.phone("a");
  const { title, api_name, rule_name, rule_matches, path } = CALL;
  const r = await s.post("/v1/approvals", { request_id: "req_minimal1", kind: "api_call", agent: "Research agent",
    site: "movies.example.com", expires_at: new Date(Date.now() + 60_000).toISOString(), longest: "once",
    api_call: { title, api_name, rule_name, rule_matches, method: "GET", path } });
  assert.equal(r.statusCode, 202, r.body);
  const view = (await p.get("/v1/requests/req_minimal1")).json();
  assert.deepEqual(view.api_call, { title, api_name, api_description: null, rule_name, rule_matches, method: "GET", path,
    query: null, reason: null, body_rows: [], body_rows_truncated: false, raw: null });
  assert.equal(view.timed_seconds, null);
});

test("the rule's `longest` decides which answers the server takes", async () => {
  const s = setup();
  const p = s.phone("a");
  for (const [longest, offered, refused] of [["once", ["once", "deny"], ["timed", "always"]],
    ["timed", ["once", "timed", "deny"], ["always"]], ["always", ["once", "timed", "always", "deny"], []]] as const) {
    const id = (await s.apiCall({ longest })).json().request_id;
    assert.deepEqual((await p.get(`/v1/requests/${id}`)).json().allowed_decisions, offered);
    for (const d of refused) {
      const r = await p.decide(id, d);
      assert.equal(r.statusCode, 422, `${longest}/${d}: ${r.body}`);
      assert.equal(r.json().code, "decision_not_allowed");
    }
    assert.equal(s.approvals.get(id)!.state, "pending");
  }
});

test("timed: recorded, told to the broker, and the phone is given the end time", async () => {
  const s = setup();
  const p = s.phone("a");
  const id = (await s.apiCall({ longest: "timed" })).json().request_id;
  const r = await p.decide(id, "timed");
  assert.equal(r.statusCode, 200, r.body);
  const view = r.json();
  assert.equal(view.state, "timed");
  assert.equal(Date.parse(view.allowed_until) - Date.parse(view.decided_at), 3600_000);
  const status = (await s.broker.inject({ method: "GET", url: `/v1/approvals/${id}` })).json();
  assert.equal(status.state, "timed");
});

test("the older kinds still refuse what they refused: no timed anywhere, no always on sms_contact", async () => {
  const s = setup();
  const p = s.phone("a");
  const signIn = (await s.post("/v1/approvals", { request_id: "req_signin01", kind: "sign_in", agent: "Research agent",
    site: "example.com", expires_at: new Date(Date.now() + 60_000).toISOString() })).json().request_id;
  assert.equal((await p.decide(signIn, "timed")).statusCode, 422);
  assert.equal((await p.decide(signIn, "always")).statusCode, 200);
  s.approvals.create({ request_id: "req_sms00001", kind: "sms_contact", agent: "Assistant", site: "+12045550150", login_title: null,
    expires_at: new Date(Date.now() + 60_000).toISOString(), sms_phone: "+12045550150", sms_name: "Sam", sms_reason: "Dinner" });
  assert.deepEqual((await p.get("/v1/requests/req_sms00001")).json().allowed_decisions, ["once", "deny"]);
  for (const d of ["timed", "always"]) assert.equal((await p.decide("req_sms00001", d)).statusCode, 422);
});

test("a phone whose app predates api_call never meets one: not listed, not fetched, not pushed, not answerable", async () => {
  const s = setup();
  const old = s.phone("old", []);
  const current = s.phone("new");
  const id = (await s.apiCall()).json().request_id;
  const change = (await s.grantChange()).json().request_id;
  await s.settle();
  assert.deepEqual((await old.get("/v1/requests/pending")).json().requests, []);
  assert.equal((await current.get("/v1/requests/pending")).json().requests.length, 2);
  for (const q of [id, change]) {
    assert.equal((await old.get(`/v1/requests/${q}`)).statusCode, 404);
    assert.equal((await old.decide(q, "once")).statusCode, 404);
  }
  assert.equal(s.approvals.get(id)!.fetched_at, null, "a refused fetch is not a fetch");
  assert.deepEqual(s.pushes.filter((x) => x.data.kind === "request").map((x) => x.token), ["tok-new", "tok-new"]);
  // Answered on the new phone: only phones that were told are told to clear it.
  s.pushes.length = 0;
  assert.equal((await current.decide(id, "once")).statusCode, 200);
  await s.settle();
  assert.deepEqual(s.pushes, []);
});

test("a sign-in still reaches every phone, old app or new", async () => {
  const s = setup();
  s.phone("old", []);
  s.phone("new");
  await s.post("/v1/approvals", { request_id: "req_signin02", kind: "sign_in", agent: "Research agent", site: "example.com",
    expires_at: new Date(Date.now() + 60_000).toISOString() });
  await s.settle();
  assert.deepEqual(s.pushes.map((x) => x.token).sort(), ["tok-new", "tok-old"]);
});

test("with no phone that can show it, the broker is told at once and nothing is created", async () => {
  const s = setup();
  s.phone("old", []);
  for (const r of [await s.apiCall(), await s.grantChange()]) {
    assert.equal(r.statusCode, 409, r.body);
    assert.equal(r.json().code, "no_capable_device");
  }
  assert.equal(s.approvals.pending(10, ["api_call", "grant_change"]).length, 0);
  // A phone that can show api_call but not grant_change.
  s.phone("half", ["api_call"]);
  assert.equal((await s.apiCall()).statusCode, 202);
  assert.equal((await s.grantChange()).statusCode, 409);
});

test("check-in sets what the app can show; saying nothing clears it; unknown names are dropped", async () => {
  const s = setup();
  const p = s.phone("a", []);
  assert.equal((await p.checkin({ supports: ["api_call", "something_newer"] })).statusCode, 204);
  assert.equal(s.devices.get(p.d.device_id)!.supports, "api_call");
  assert.equal((await p.checkin({ heartbeat_id: null })).statusCode, 204);
  assert.equal(s.devices.get(p.d.device_id)!.supports, "");
  assert.equal((await p.checkin({ supports: ["Not A Name"] })).statusCode, 400);
});

test("a repeated create is the same request; the same id with other details is refused", async () => {
  const s = setup();
  s.phone("a");
  const body = { request_id: "req_retry001", expires_at: new Date(Date.now() + 60_000).toISOString() };
  assert.equal((await s.apiCall(body)).statusCode, 202);
  assert.equal((await s.apiCall(body)).statusCode, 202);
  assert.equal((await s.apiCall(body, { path: "/api/v3/movie/124" })).statusCode, 409);
  assert.equal((await s.apiCall({ ...body, longest: "once" })).statusCode, 409);
});

test("api_call: hidden characters and malformed fields are refused before a phone is asked", async () => {
  const s = setup();
  s.phone("a");
  const bad: [string, Record<string, unknown>][] = [
    ["a bidi override in the reason", { reason: "fine‮enif" }],
    ["a newline in the title", { title: "Delete\nmovie" }],
    ["an invisible title", { title: "​" }],
    ["a zero-width space in a row label", { body_rows: [{ label: "na​me", value: "x" }] }],
    ["a control character in a row value", { body_rows: [{ label: "name", value: "a\u0007b" }] }],
    ["a hidden character in a rule match", { rule_matches: ["GET /a⁦"] }],
    ["a path with a space", { path: "/api/v3/movie 1" }],
    ["a path that carries its query", { path: "/api/v3/movie?x=1" }],
    ["a path that is a full address", { path: "https://other.example/api" }],
    ["a non-ASCII query", { query: "name=Zoë" }],
    ["a method the contract does not list", { method: "TRACE" }],
    ["an API name with a capital", { api_name: "Movies" }],
    ["51 rows", { body_rows: Array.from({ length: 51 }, (_, i) => ({ label: `k${i}`, value: "v" })) }],
    ["raw text over 8 KB", { raw: { size_bytes: 9000, truncated: false, binary: false, text: "a".repeat(8193) } }],
    ["raw text with a NUL", { raw: { size_bytes: 3, truncated: false, binary: false, text: "a\u0000b" } }],
    ["a binary body that has text", { raw: { size_bytes: 3, truncated: false, binary: true, text: "abc" } }],
    ["a text body with no text", { raw: { size_bytes: 3, truncated: false, binary: false, text: null } }],
    ["a body cut short but not marked", { raw: { size_bytes: 300, truncated: false, binary: false, text: "abc" } }],
    ["text longer than the body", { raw: { size_bytes: 2, truncated: true, binary: false, text: "abc" } }],
    ["a field the contract does not have", { headers: { authorization: "x" } }],
  ];
  for (const [what, call] of bad) {
    const r = await s.apiCall({}, call);
    assert.equal(r.statusCode, 400, `${what}: ${r.statusCode} ${r.body}`);
  }
  assert.equal((await s.apiCall({ site: "movies.example.com:7878" })).statusCode, 400, "site has no port");
  assert.equal((await s.apiCall({ login_title: "Movies" })).statusCode, 400, "login_title is for sign_in");
  assert.equal((await s.apiCall({ longest: undefined })).statusCode, 400, "longest is required");
  assert.equal(s.approvals.pending(10, ["api_call"]).length, 0);
  // What is allowed: tabs and line breaks in the raw body, an empty row value, a cut body marked as cut, a binary body.
  for (const call of [{ raw: { size_bytes: 12, truncated: false, binary: false, text: "{\n\t\"a\": 1\n}\n" } },
    { body_rows: [{ label: "note", value: "" }] },
    { raw: { size_bytes: 90_000, truncated: true, binary: false, text: "a".repeat(8192) } },
    { raw: { content_type: "image/png", size_bytes: 4096, truncated: false, binary: true, text: null } }]) {
    const r = await s.apiCall({}, call);
    assert.equal(r.statusCode, 202, r.body);
  }
});

test("grant_change: the server works out the host the owner is shown, in ASCII", async () => {
  const s = setup();
  const p = s.phone("a");
  const r = await s.grantChange();
  assert.equal(r.statusCode, 202, r.body);
  const view = (await p.get(`/v1/requests/${r.json().request_id}`)).json();
  assert.equal(view.kind, "grant_change");
  assert.equal(view.site, "xn--bcher-kva.example");
  assert.deepEqual(view.allowed_decisions, ["once", "deny"]);
  assert.equal(view.timed_seconds, null);
  assert.equal(view.grant_change.before.upstream_host, "movies.example.com:7878");
  assert.equal(view.grant_change.after.upstream, "https://bücher.example:7878");
  assert.equal(view.grant_change.after.upstream_host, "xn--bcher-kva.example:7878");
  for (const d of ["timed", "always"]) assert.equal((await p.decide(view.request_id, d)).statusCode, 422);
  assert.equal((await p.decide(view.request_id, "once")).statusCode, 200);
});

test("grant_change: the headers an agent may send are shown, and are part of what is signed", async () => {
  const s = setup();
  const p = s.phone("a");
  const after = { ...SNAPSHOT, forward: ["If-Match", "X-Sonarr-Override"] };
  const r = await s.post("/v1/approvals", { request_id: "req_forward01", kind: "grant_change", agent: "Admin page",
    expires_at: new Date(Date.now() + 60_000).toISOString(), grant_change: { ...CHANGED, after } });
  assert.equal(r.statusCode, 202, r.body);
  const view = (await p.get("/v1/requests/req_forward01")).json() as Shown;
  // A broker that sends none means none: the phone always has the list.
  assert.deepEqual(view.grant_change!.before!.forward, []);
  assert.deepEqual(view.grant_change!.after!.forward, ["If-Match", "X-Sonarr-Override"]);
  assert.match(shownCanonical(view), /agent=8:research\nforward=8:If-Match\nforward=17:X-Sonarr-Override\nrule=4:read\n/);
  const none = structuredClone(view);
  none.grant_change!.after!.forward = [];
  assert.notEqual(shownDigest(none), shownDigest(view));
  // The owner answers what was shown, and an answer for the same change without the headers is not that.
  assert.equal((await p.decide("req_forward01", "once", shownDigest(none))).statusCode, 409);
  assert.equal((await p.decide("req_forward01", "once")).statusCode, 200);

  const n = await s.post("/v1/notices", { notice_id: "ntc_forward1", grant_change: { ...CHANGED, after } });
  assert.equal(n.statusCode, 202, n.body);
  const alert = (await p.get("/v1/alerts/ntc_forward1")).json();
  assert.deepEqual([alert.grant_change.before.forward, alert.grant_change.after.forward], [[], ["If-Match", "X-Sonarr-Override"]]);

  for (const [what, forward] of [["a name with a space", ["If Match"]], ["a name with a colon", ["If-Match: x"]], ["a line break", ["If-Match\nrule"]],
    ["an empty name", [""]], ["a hidden character", ["If\u200bMatch"]],
    ["too many", Array.from({ length: 21 }, (_, i) => `X-H${i}`)], ["too long", ["X".repeat(201)]]] as [string, unknown][]) {
    const bad = await s.post("/v1/notices", { notice_id: "ntc_forward2", grant_change: { ...CHANGED, after: { ...SNAPSHOT, forward } } });
    assert.equal(bad.statusCode, 400, what);
  }
});

test("grant_change: one stored before the headers were part of it still reads", () => {
  const stored = JSON.stringify({ ...CHANGED, before: { ...SNAPSHOT, upstream_host: "movies.example.com:7878" }, after: null, change: "removed" });
  const g = storedGrantChange(stored);
  assert.deepEqual(g.before!.forward, []);
  assert.equal(g.after, null);
  assert.deepEqual(storedGrantChange(JSON.stringify({ ...g, before: { ...g.before, forward: ["If-Match"] } })).before!.forward, ["If-Match"]);
});

test("grant_change: malformed changes are refused", async () => {
  const s = setup();
  s.phone("a");
  const bad: [string, object][] = [
    ["added with a before", { ...CHANGED, change: "added" }],
    ["removed with an after", { ...CHANGED, change: "removed" }],
    ["changed with no before", { ...CHANGED, before: null }],
    ["an upstream with a user name", { ...CHANGED, after: { ...SNAPSHOT, upstream: "https://user:pw@movies.example.com" } }],
    ["an upstream with a query", { ...CHANGED, after: { ...SNAPSHOT, upstream: "https://movies.example.com/?key=abc" } }],
    ["an upstream that is not http", { ...CHANGED, after: { ...SNAPSHOT, upstream: "file:///etc/passwd" } }],
    ["an upstream that is not an address", { ...CHANGED, after: { ...SNAPSHOT, upstream: "movies" } }],
    ["a hidden character in the description", { ...CHANGED, after: { ...SNAPSHOT, description: "Movies‮" } }],
    ["a hidden character in a rule name", { ...CHANGED, after: { ...SNAPSHOT, rules: [{ name: "re​ad", matches: ["GET /"], longest: "once" }] } }],
    ["an upstream_host from the caller", { ...CHANGED, after: { ...SNAPSHOT, upstream_host: "movies.example.com" } }],
  ];
  for (const [what, g] of bad) {
    const r = await s.grantChange(g);
    assert.equal(r.statusCode, 400, `${what}: ${r.statusCode} ${r.body}`);
  }
  assert.equal((await s.grantChange(CHANGED, { site: "movies.example.com" })).statusCode, 400, "the caller does not choose the site");
  assert.equal((await s.grantChange(CHANGED, { longest: "always" })).statusCode, 400);
  assert.equal((await s.grantChange({ change: "added", grant_name: "movies", before: null, after: SNAPSHOT })).statusCode, 202);
  assert.equal((await s.grantChange({ change: "removed", grant_name: "movies", before: SNAPSHOT, after: null })).statusCode, 202);
});

test("the answer is bound to every field the card shows", async () => {
  const s = setup();
  const p = s.phone("a");
  const id = (await s.apiCall()).json().request_id;
  const shown = (await p.get(`/v1/requests/${id}`)).json() as Shown;
  const digest = shownDigest(shown);
  const edits: ((v: Shown) => void)[] = [
    (v) => { v.site = "other.example.com"; }, (v) => { v.allowed_decisions = ["once", "deny"]; },
    (v) => { v.timed_seconds = 60; }, (v) => { v.api_call!.title = "List movies"; }, (v) => { v.api_call!.method = "GET"; },
    (v) => { v.api_call!.path = "/api/v3/movie/124"; }, (v) => { v.api_call!.query = null; },
    (v) => { v.api_call!.reason = null; }, (v) => { v.api_call!.rule_name = "read"; },
    (v) => { v.api_call!.rule_matches.pop(); }, (v) => { v.api_call!.api_name = "tv"; },
    (v) => { v.api_call!.api_description = null; }, (v) => { v.api_call!.body_rows[0]!.value = "false"; },
    (v) => { v.api_call!.body_rows.reverse(); }, (v) => { v.api_call!.body_rows_truncated = true; },
    (v) => { v.api_call!.raw!.text = "{\"deleteFiles\":false}"; }, (v) => { v.api_call!.raw!.truncated = true; },
    (v) => { v.api_call!.raw!.size_bytes = 22; }, (v) => { v.api_call!.raw!.content_type = null; },
    (v) => { v.api_call!.raw = null; },
  ];
  for (const [i, edit] of edits.entries()) {
    const copy = structuredClone(shown);
    edit(copy);
    assert.notEqual(shownDigest(copy), digest, `edit ${i} did not change the digest`);
  }
  // Rows can't be re-cut to mean something else: a label that swallows its value differs from the pair.
  const merged = structuredClone(shown);
  merged.api_call!.body_rows = [{ label: "deleteFiles\nval=4:true", value: "" }];
  assert.notEqual(shownDigest(merged), digest);

  const change = (await s.grantChange()).json().request_id;
  const g = (await p.get(`/v1/requests/${change}`)).json() as Shown;
  for (const [i, edit] of ([(v) => { v.grant_change!.after!.upstream_host = "movies.example.com:7878"; },
    (v) => { v.grant_change!.after!.secret_ref = "op://Agents/Other/api key"; }, (v) => { v.grant_change!.before = null; },
    (v) => { v.grant_change!.after!.rules[0]!.longest = "once"; }, (v) => { v.grant_change!.after!.agents.push("other"); },
    (v) => { v.grant_change!.after!.forward.push("If-Match"); },
    // A header name must not be able to pass for an agent, or the other way about.
    (v) => { v.grant_change!.after!.forward.push(v.grant_change!.after!.agents.pop()!); },
    (v) => { v.grant_change!.change = "added"; }] as ((v: Shown) => void)[]).entries()) {
    const copy = structuredClone(g);
    edit(copy);
    assert.notEqual(shownDigest(copy), shownDigest(g), `grant edit ${i} did not change the digest`);
  }
});

test("shown_digest test vectors", () => {
  const vectors = JSON.parse(readFileSync(new URL("../../api/test-vectors.json", import.meta.url), "utf8")) as
    { shown_digest: { cases: { name: string; request: Shown; canonical: string; shown_digest: string }[] } };
  const kinds = new Set<string>();
  for (const c of vectors.shown_digest.cases) {
    assert.equal(shownCanonical(c.request), c.canonical, c.name);
    assert.equal(shownDigest(c.request), c.shown_digest, c.name);
    kinds.add(c.request.kind);
  }
  assert.deepEqual([...kinds].sort(), ["api_call", "grant_change", "sign_in", "sms_contact"]);
});

test("a notice: stored with the alerts, worded by the server, pushed as `notice` only where the app knows it", async () => {
  const s = setup();
  const old = s.phone("old", []);
  const current = s.phone("new");
  const r = await s.post("/v1/notices", { notice_id: "ntc_00000001", grant_change: CHANGED });
  assert.equal(r.statusCode, 202, r.body);
  await s.settle();
  assert.deepEqual(s.pushes.map((x) => [x.token, x.data.kind, x.data.alert_id]).sort(),
    [["tok-new", "notice", "ntc_00000001"], ["tok-old", "alert", "ntc_00000001"]]);
  for (const p of [old, current]) {
    const a = (await p.get("/v1/alerts/ntc_00000001")).json();
    assert.equal(a.category, "notice");
    assert.equal(a.severity, "info");
    assert.equal(a.title, "Grant changed: Movie library");
    assert.equal(a.body, "Its key now goes to xn--bcher-kva.example:7878. It went to movies.example.com:7878.");
    assert.equal(a.grant_change.after.upstream_host, "xn--bcher-kva.example:7878");
  }
  assert.equal((await current.get("/v1/alerts")).json().alerts[0].alert_id, "ntc_00000001");
  // A retry is the same notice; other content under the same id is refused.
  assert.equal((await s.post("/v1/notices", { notice_id: "ntc_00000001", grant_change: CHANGED })).statusCode, 202);
  const added = { change: "added", grant_name: "movies", before: null, after: SNAPSHOT };
  assert.equal((await s.post("/v1/notices", { notice_id: "ntc_00000001", grant_change: added })).statusCode, 409);
  assert.equal((await s.post("/v1/notices", { notice_id: "ntc_00000002", grant_change: added })).statusCode, 202);
  assert.equal(s.alerts.get("ntc_00000002")!.body, "Its key goes to movies.example.com:7878.");
  assert.equal((await s.post("/v1/notices", { notice_id: "ntc_00000003", title: "Mine", grant_change: added })).statusCode, 400,
    "the caller does not word a notice");
});

test("notices and alerts are counted apart, so a run of grant changes can't silence an alert", async () => {
  const s = setup();
  s.phone("a");
  const added = { change: "added", grant_name: "movies", before: null, after: SNAPSHOT };
  for (let i = 0; i < 30; i++) {
    assert.equal((await s.post("/v1/notices", { notice_id: `ntc_${String(i).padStart(8, "0")}`, grant_change: added })).statusCode, 202);
  }
  assert.equal((await s.post("/v1/notices", { notice_id: "ntc_overflow", grant_change: added })).statusCode, 429);
  const alert = await s.post("/v1/alerts", { alert_id: "alert_0001", severity: "critical", title: "Password found", body: "in a file" });
  assert.equal(alert.statusCode, 202, alert.body);
});

test("0008 rebuilds approvals without losing approvals, contact requests or fetches", () => {
  const d = mkdtempSync(join(tmpdir(), "vouch-0008-"));
  const db = new DatabaseSync(join(d, "vouch.db"));
  db.exec("PRAGMA foreign_keys = ON;");
  try {
    const dirBefore = mkdtempSync(join(d, "m-"));
    for (const f of readdirSync(MIGRATIONS_DIR).filter((f) => f < "0008")) copyFileSync(join(MIGRATIONS_DIR, f), join(dirBefore, f));
    migrate(db, dirBefore);
    const ins = db.prepare(`INSERT INTO approvals (request_id, kind, agent, site, login_title, created_at, expires_at, state,
      sms_phone, sms_name, sms_reason) VALUES (?, ?, 'Research agent', ?, NULL, '2026-11-15T00:00:00Z', '2026-11-15T00:02:00Z', ?, ?, ?, ?)`);
    for (let i = 0; i < 20; i++) {
      const sms = i % 4 === 0;
      ins.run(`req_${String(i).padStart(8, "0")}`, sms ? "sms_contact" : "sign_in", sms ? "+12045550150" : "example.com",
        i % 2 ? "always" : "pending", sms ? "+12045550150" : null, sms ? "Sam" : null, sms ? "Dinner" : null);
    }
    const fetch = db.prepare("INSERT INTO request_fetches (request_id, device_id, fetched_at) VALUES (?, 'dev_aaaaaaaa', '2026-11-15T00:00:05Z')");
    for (let i = 0; i < 20; i += 2) fetch.run(`req_${String(i).padStart(8, "0")}`);
    db.exec(`INSERT INTO devices (device_id, name, platform, decision_key, transport_key, push_token, user_auth_bound, paired_at)
      VALUES ('dev_aaaaaaaa', 'Phone', 'ios', 'k1', 'k2', 'tok', 'client_asserted', '2026-11-15T00:00:00Z');
      INSERT INTO alerts (alert_id, severity, title, body, created_at) VALUES ('alert_0001', 'info', 'T', 'B', '2026-11-15T00:00:00Z');`);
    const before = db.prepare("SELECT * FROM approvals ORDER BY request_id").all().map((r) => ({ ...r }));
    const fetchesBefore = db.prepare("SELECT * FROM request_fetches ORDER BY request_id").all().map((r) => ({ ...r }));

    assert.deepEqual(migrate(db, MIGRATIONS_DIR), ["0008_api_approvals.sql"]);

    assert.deepEqual(db.prepare("SELECT * FROM approvals ORDER BY request_id").all().map((r) => {
      const { longest, detail, ...rest } = r as Record<string, unknown>;
      assert.deepEqual([longest, detail], [null, null]);
      return rest;
    }), before);
    assert.deepEqual(db.prepare("SELECT * FROM request_fetches ORDER BY request_id").all().map((r) => ({ ...r })), fetchesBefore);
    assert.deepEqual(db.prepare("PRAGMA foreign_key_check").all(), []);
    assert.ok(db.prepare("SELECT 1 FROM sqlite_master WHERE name = 'approvals_pending'").get());
    assert.equal((db.prepare("SELECT supports FROM devices").get() as { supports: string }).supports, "", "an existing phone can show none of it");
    assert.deepEqual({ ...db.prepare("SELECT category, detail FROM alerts").get() }, { category: "alert", detail: null });
    // The new kinds need their details; the old ones must not have them.
    const add = db.prepare(`INSERT INTO approvals (request_id, kind, agent, site, created_at, expires_at, longest, detail)
      VALUES (?, ?, 'Agent', 'example.com', '2026-11-15T00:00:00Z', '2026-11-15T00:02:00Z', ?, ?)`);
    add.run("req_api_0001", "api_call", "timed", "{}");
    assert.throws(() => add.run("req_api_0002", "api_call", null, null), /CHECK/);
    assert.throws(() => add.run("req_api_0003", "sign_in", "once", "{}"), /CHECK/);
    assert.throws(() => add.run("req_api_0004", "api_call", "forever", "{}"), /CHECK/);
    db.prepare("UPDATE approvals SET state = 'timed' WHERE request_id = 'req_api_0001'").run();
    db.prepare("DELETE FROM approvals WHERE request_id = 'req_00000000'").run();
    assert.equal((db.prepare("SELECT count(*) AS n FROM request_fetches").get() as { n: number }).n, 9, "the cascade still works");
  } finally {
    db.close();
    rmSync(d, { recursive: true });
  }
});
