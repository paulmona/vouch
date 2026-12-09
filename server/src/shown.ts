import { createHash } from "node:crypto";
import type { ApiCall, GrantChange, GrantSnapshot } from "./detail.ts";

// What a phone shows for a request, in the order the contract fixes. The phone
// sends the digest of what it displayed inside the signed decision, so an
// answer can't be moved to a request the owner never saw.
export interface Shown {
  request_id: string;
  kind: string;
  agent: string;
  site: string;
  login_title: string | null;
  expires_at: string;
  sms_contact?: { phone: string | null; name: string | null; reason: string | null };
  allowed_decisions?: string[];
  timed_seconds?: number | null;
  api_call?: ApiCall;
  grant_change?: GrantChange;
}

type Field = [string, string | number | boolean | null];

// Each field is `name=<UTF-8 byte length>:<value>` or `name=-` for null, one per
// line: the length makes a value that contains a newline unambiguous. Numbers
// are written in decimal and booleans as true or false.
const write = (header: string, fields: Field[]): string => header + "\n" + fields.map(([name, v]) => {
  if (v === null) return `${name}=-\n`;
  const value = String(v);
  return `${name}=${Buffer.byteLength(value, "utf8")}:${value}\n`;
}).join("");

const apiCallFields = (c: ApiCall): Field[] => [
  ["title", c.title], ["api_name", c.api_name], ["api_description", c.api_description], ["rule_name", c.rule_name],
  ...c.rule_matches.map((m): Field => ["rule_match", m]),
  ["method", c.method], ["path", c.path], ["query", c.query], ["reason", c.reason],
  ...c.body_rows.flatMap((r): Field[] => [["row", r.label], ["val", r.value]]),
  ["rows_truncated", c.body_rows_truncated],
  ...(c.raw === null ? [["raw", null] as Field] : [["raw", "present"], ["raw_content_type", c.raw.content_type],
    ["raw_size", c.raw.size_bytes], ["raw_truncated", c.raw.truncated], ["raw_binary", c.raw.binary],
    ["raw_text", c.raw.text]] as Field[]),
];

const snapshotFields = (side: string, s: GrantSnapshot | null): Field[] => s === null ? [[side, null]] : [
  [side, "present"], ["description", s.description], ["upstream", s.upstream], ["upstream_host", s.upstream_host],
  ["secret_ref", s.secret_ref], ["auth", s.auth],
  ...s.agents.map((a): Field => ["agent", a]),
  ...s.forward.map((h): Field => ["forward", h]),
  ...s.rules.flatMap((r): Field[] => [["rule", r.name], ["longest", r.longest], ...r.matches.map((m): Field => ["match", m])]),
];

// sign_in and sms_contact keep the first format, byte for byte, so phones from
// before api_call still answer them. The kinds added since use the second, which
// covers everything their cards show.
export function shownCanonical(v: Shown): string {
  if (v.api_call || v.grant_change) {
    return write("vouch-shown-v2", [
      ["request_id", v.request_id], ["kind", v.kind], ["agent", v.agent], ["site", v.site], ["expires_at", v.expires_at],
      ["allowed_decisions", (v.allowed_decisions ?? []).join(",")], ["timed_seconds", v.timed_seconds ?? null],
      ...(v.api_call ? apiCallFields(v.api_call) : []),
      ...(v.grant_change ? [["change", v.grant_change.change], ["grant_name", v.grant_change.grant_name],
        ...snapshotFields("before", v.grant_change.before), ...snapshotFields("after", v.grant_change.after)] as Field[] : []),
    ]);
  }
  return write("vouch-shown-v1", [
    ["request_id", v.request_id], ["kind", v.kind], ["agent", v.agent], ["site", v.site],
    ["login_title", v.login_title], ["expires_at", v.expires_at],
    ["sms_phone", v.sms_contact?.phone ?? null], ["sms_name", v.sms_contact?.name ?? null],
    ["sms_reason", v.sms_contact?.reason ?? null],
  ]);
}

export const shownDigest = (v: Shown): string => createHash("sha256").update(shownCanonical(v), "utf8").digest("hex");
