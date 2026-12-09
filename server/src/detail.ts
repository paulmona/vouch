import { isHost, lines, oneLine } from "./text.ts";

// What the phone shows for the two request kinds that API approvals add, in the
// contract's shape. The broker builds these; the server checks every string an
// agent or an admin could have chosen before a phone is asked to show it.

export type Longest = "once" | "timed" | "always";
export type Decision = "once" | "timed" | "always" | "deny";

export const TIMED_SECONDS = 3600;
export const RAW_MAX_BYTES = 8192;

export interface ApiCall {
  title: string;
  api_name: string;
  api_description: string | null;
  rule_name: string;
  rule_matches: string[];
  method: string;
  path: string;
  query: string | null;
  reason: string | null;
  body_rows: { label: string; value: string }[];
  body_rows_truncated: boolean;
  raw: { content_type: string | null; size_bytes: number; truncated: boolean; binary: boolean; text: string | null } | null;
}

export interface GrantRule { name: string; matches: string[]; longest: Longest }

export interface GrantSnapshot {
  description: string | null;
  upstream: string;
  // Written by the server from `upstream`: the host in ASCII (an internationalised
  // name in its xn-- form) with the port when it isn't the scheme's own.
  upstream_host: string;
  secret_ref: string;
  auth: string;
  agents: string[];
  // Request header names an agent may send through, beyond the few every grant allows.
  forward: string[];
  rules: GrantRule[];
}

export interface GrantChange {
  change: "added" | "changed" | "removed";
  grant_name: string;
  before: GrantSnapshot | null;
  after: GrantSnapshot | null;
}

// The answers a request offers, in the order the phone shows them.
export function allowedDecisions(kind: string, longest: Longest | null): Decision[] {
  if (kind === "sign_in") return ["once", "always", "deny"];
  if (longest === "always") return ["once", "timed", "always", "deny"];
  if (longest === "timed") return ["once", "timed", "deny"];
  return ["once", "deny"];
}

const NAME = "^[a-z0-9][a-z0-9_-]{0,62}$";
const text = (maxLength: number) => ({ type: "string", minLength: 1, maxLength });
const optionalText = (maxLength: number) => ({ type: ["string", "null"], minLength: 1, maxLength });
const matches = { type: "array", minItems: 1, maxItems: 20, items: text(200) };

export const apiCallSchema = {
  type: "object",
  additionalProperties: false,
  required: ["title", "api_name", "rule_name", "rule_matches", "method", "path"],
  properties: {
    title: text(120),
    api_name: { type: "string", pattern: NAME },
    api_description: optionalText(120),
    rule_name: text(64),
    rule_matches: matches,
    method: { type: "string", enum: ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"] },
    path: { type: "string", maxLength: 2048, pattern: "^/[\\x21-\\x3e\\x40-\\x7e]*$" },
    query: { type: ["string", "null"], maxLength: 2048, pattern: "^[\\x21-\\x7e]*$" },
    reason: optionalText(500),
    body_rows: { type: "array", maxItems: 50, items: { type: "object", additionalProperties: false,
      required: ["label", "value"], properties: { label: text(100), value: { type: "string", maxLength: 300 } } } },
    body_rows_truncated: { type: "boolean" },
    raw: { type: ["object", "null"], additionalProperties: false, required: ["size_bytes", "truncated", "binary", "text"],
      properties: { content_type: optionalText(100), size_bytes: { type: "integer", minimum: 0 },
        truncated: { type: "boolean" }, binary: { type: "boolean" }, text: { type: ["string", "null"] } } },
  },
} as const;

const snapshotSchema = {
  type: ["object", "null"],
  additionalProperties: false,
  required: ["upstream", "secret_ref", "auth", "agents", "rules"],
  properties: {
    description: optionalText(120),
    upstream: text(500),
    secret_ref: text(300),
    auth: text(100),
    agents: { type: "array", maxItems: 20, items: text(64) },
    forward: { type: "array", maxItems: 20, items: { type: "string", pattern: "^[!#$%&'*+.^`|~0-9A-Za-z-]{1,200}$" } },
    rules: { type: "array", maxItems: 20, items: { type: "object", additionalProperties: false,
      required: ["name", "matches", "longest"],
      properties: { name: text(64), matches, longest: { type: "string", enum: ["once", "timed", "always"] } } } },
  },
} as const;

export const grantChangeSchema = {
  type: "object",
  additionalProperties: false,
  required: ["change", "grant_name", "before", "after"],
  properties: {
    change: { type: "string", enum: ["added", "changed", "removed"] },
    grant_name: { type: "string", pattern: NAME },
    before: snapshotSchema,
    after: snapshotSchema,
  },
} as const;

const PLAIN = "must be one line of visible text, with no control or invisible characters.";
// A tab is common in a request body and shows as space; nothing else that hides is let through.
const rawText = (s: string): boolean => s === "" || lines(s.replaceAll("\t", " ")) || /^[\n\t ]*$/.test(s);

type Checked<T> = { value: T } | { error: string };

// The body has passed apiCallSchema. Returns it with every optional field present.
export function checkApiCall(b: Partial<ApiCall> & Pick<ApiCall, "title" | "api_name" | "rule_name" | "rule_matches" | "method" | "path">):
  Checked<ApiCall> {
  for (const [name, v] of [["title", b.title], ["rule_name", b.rule_name], ["api_description", b.api_description],
    ["reason", b.reason]] as const) {
    if (v != null && !oneLine(v)) return { error: `api_call.${name} ${PLAIN}` };
  }
  if (!b.rule_matches.every(oneLine)) return { error: `api_call.rule_matches: each ${PLAIN}` };
  for (const row of b.body_rows ?? []) {
    if (!oneLine(row.label)) return { error: `api_call.body_rows: each label ${PLAIN}` };
    if (row.value !== "" && !lines(row.value)) {
      return { error: "api_call.body_rows: each value must be visible text. Line breaks are allowed; other control or invisible characters are not." };
    }
  }
  const raw = b.raw ?? null;
  if (raw) {
    if (raw.content_type != null && !oneLine(raw.content_type)) return { error: `api_call.raw.content_type ${PLAIN}` };
    if (raw.binary !== (raw.text === null)) return { error: "api_call.raw.text must be null for a binary body, and only then." };
    if (raw.text !== null) {
      const bytes = Buffer.byteLength(raw.text, "utf8");
      if (bytes > RAW_MAX_BYTES) return { error: `api_call.raw.text must be at most ${RAW_MAX_BYTES} bytes.` };
      if (bytes > raw.size_bytes) return { error: "api_call.raw.text is longer than size_bytes." };
      if (!raw.truncated && bytes !== raw.size_bytes) return { error: "api_call.raw.truncated must be true when text is not the whole body." };
      if (!rawText(raw.text)) {
        return { error: "api_call.raw.text has control or invisible characters. Send a body like that as binary." };
      }
    } else if (raw.truncated) {
      return { error: "api_call.raw.truncated must be false for a binary body." };
    }
  }
  return { value: { title: b.title, api_name: b.api_name, api_description: b.api_description ?? null, rule_name: b.rule_name,
    rule_matches: b.rule_matches, method: b.method, path: b.path, query: b.query ?? null, reason: b.reason ?? null,
    body_rows: b.body_rows ?? [], body_rows_truncated: b.body_rows_truncated ?? false,
    raw: raw && { content_type: raw.content_type ?? null, size_bytes: raw.size_bytes, truncated: raw.truncated,
      binary: raw.binary, text: raw.text } } };
}

type SnapshotIn = Omit<GrantSnapshot, "upstream_host" | "description" | "forward"> & { description?: string | null; forward?: string[] };

function checkSnapshot(side: "before" | "after", s: SnapshotIn): Checked<GrantSnapshot> {
  const at = `grant_change.${side}`;
  let url: URL;
  try {
    url = new URL(s.upstream);
  } catch {
    return { error: `${at}.upstream must be an http or https address.` };
  }
  // The owner is shown where the key would go. Nothing may ride along in the address.
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash ||
    !isHost(url.hostname.replace(/^\[|\]$/g, ""))) {
    return { error: `${at}.upstream must be an http or https address, with no user name, query or fragment.` };
  }
  if (!oneLine(s.upstream)) return { error: `${at}.upstream ${PLAIN}` };
  for (const [name, v] of [["description", s.description], ["secret_ref", s.secret_ref], ["auth", s.auth]] as const) {
    if (v != null && !oneLine(v)) return { error: `${at}.${name} ${PLAIN}` };
  }
  if (!s.agents.every(oneLine)) return { error: `${at}.agents: each ${PLAIN}` };
  for (const r of s.rules) {
    if (!oneLine(r.name) || !r.matches.every(oneLine)) return { error: `${at}.rules: each name and match ${PLAIN}` };
  }
  return { value: { description: s.description ?? null, upstream: s.upstream, upstream_host: url.host, secret_ref: s.secret_ref,
    auth: s.auth, agents: s.agents, forward: s.forward ?? [], rules: s.rules.map((r) => ({ name: r.name, matches: r.matches, longest: r.longest })) } };
}

// The body has passed grantChangeSchema.
export function checkGrantChange(b: { change: GrantChange["change"]; grant_name: string; before: SnapshotIn | null;
  after: SnapshotIn | null }): Checked<GrantChange> {
  if ((b.before === null) !== (b.change === "added") || (b.after === null) !== (b.change === "removed")) {
    return { error: "grant_change: `added` has only `after`, `removed` has only `before`, and `changed` has both." };
  }
  const sides: { before: GrantSnapshot | null; after: GrantSnapshot | null } = { before: null, after: null };
  for (const side of ["before", "after"] as const) {
    const s = b[side];
    if (!s) continue;
    const r = checkSnapshot(side, s);
    if ("error" in r) return r;
    sides[side] = r.value;
  }
  return { value: { change: b.change, grant_name: b.grant_name, ...sides } };
}

// A change as it was stored. One stored before `forward` was part of a snapshot has none.
export function storedGrantChange(detail: string): GrantChange {
  const g = JSON.parse(detail) as GrantChange;
  for (const s of [g.before, g.after]) if (s) s.forward ??= [];
  return g;
}

// The host the key goes to, or went to: every request names one.
export const grantChangeSite = (g: GrantChange): string => new URL((g.after ?? g.before)!.upstream).hostname.replace(/^\[|\]$/g, "");
