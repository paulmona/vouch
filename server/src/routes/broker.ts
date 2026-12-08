import type { FastifyInstance } from "fastify";
import type { Alerts, NewAlert } from "../alerts.ts";
import type { Approval, Approvals, NewApproval } from "../approvals.ts";
import { apiCallSchema, checkApiCall, checkGrantChange, grantChangeSchema, grantChangeSite, type GrantChange,
  type Longest } from "../detail.ts";
import type { Devices } from "../devices.ts";
import { isHost, lines, oneLine } from "../text.ts";

const MAX_WAIT_S = 30;
const MAX_TTL_MS = 3600 * 1000;

interface CreateBody {
  request_id: string;
  kind: "sign_in" | "api_call" | "grant_change";
  agent: string;
  site?: string;
  login_title?: string | null;
  expires_at: string;
  longest?: Longest;
  api_call?: Parameters<typeof checkApiCall>[0];
  grant_change?: Parameters<typeof checkGrantChange>[0];
}

const TITLE = { added: "Grant added", changed: "Grant changed", removed: "Grant removed" };

// The words of a notice are the server's: the caller supplies only the change.
function noticeText(g: GrantChange): { title: string; body: string } {
  const s = (g.after ?? g.before)!;
  const moved = g.before && g.after && g.before.upstream !== g.after.upstream;
  return { title: `${TITLE[g.change]}: ${s.description ?? g.grant_name}`,
    body: moved ? `Its key now goes to ${g.after!.upstream_host}. It went to ${g.before!.upstream_host}.`
      : `Its key ${g.change === "removed" ? "went" : "goes"} to ${s.upstream_host}.` };
}

const status = (a: Approval) => ({
  request_id: a.request_id,
  state: a.state,
  device_id: a.device_id,
  decided_at: a.decided_at,
  push_sent_at: a.push_sent_at,
  fetched_at: a.fetched_at,
});

const bad = (message: string) => ({ code: "bad_request", message });
const PLAIN = "must be one line of visible text, with no control or invisible characters.";

const notFound = { code: "not_found", message: "No approval with that id." };

// The broker's side of an approval: create it, wait for the answer, or give up.
export function brokerRoutes(app: FastifyInstance, approvals: Approvals, alerts: Alerts,
  devices: Pick<Devices, "anySupports">): void {
  app.post<{ Body: CreateBody }>("/v1/approvals", {
    schema: {
      body: {
        type: "object",
        additionalProperties: false,
        required: ["request_id", "kind", "agent", "expires_at"],
        properties: {
          request_id: { type: "string", pattern: "^[A-Za-z0-9_-]{8,64}$" },
          kind: { type: "string", enum: ["sign_in", "api_call", "grant_change"] },
          agent: { type: "string", minLength: 1, maxLength: 64 },
          site: { type: "string", minLength: 1, maxLength: 253 },
          login_title: { type: ["string", "null"], maxLength: 200 },
          expires_at: { type: "string", format: "date-time" },
          longest: { type: "string", enum: ["once", "timed", "always"] },
          api_call: apiCallSchema,
          grant_change: grantChangeSchema,
        },
      },
    },
  }, async (req, reply) => {
    const b = req.body;
    if (!oneLine(b.agent)) return reply.code(400).send(bad(`agent ${PLAIN}`));
    const expires = Date.parse(b.expires_at);
    if (!(expires > Date.now() && expires <= Date.now() + MAX_TTL_MS)) {
      return reply.code(400).send({ code: "bad_request", message: "expires_at must be in the next hour." });
    }
    const extra = (["login_title", "longest", "api_call", "grant_change", "site"] as const).filter((k) => b[k] != null);
    const only = (...allowed: string[]) => extra.every((k) => allowed.includes(k));
    let fields: Pick<NewApproval, "site" | "login_title" | "longest" | "detail">;
    if (b.kind === "sign_in") {
      if (!only("site", "login_title")) return reply.code(400).send(bad("A sign_in request has only site and login_title."));
      if (b.site == null || !isHost(b.site)) {
        return reply.code(400).send(bad("site must be a host name or an IP address, such as example.com."));
      }
      if (b.login_title != null && !oneLine(b.login_title)) return reply.code(400).send(bad(`login_title ${PLAIN}`));
      // Host names ignore case, and a capital I reads as a small l on the phone.
      fields = { site: b.site.toLowerCase(), login_title: b.login_title ?? null };
    } else if (b.kind === "api_call") {
      if (!b.api_call || !b.longest || !only("site", "longest", "api_call")) {
        return reply.code(400).send(bad("An api_call request has site, longest and api_call, and nothing else."));
      }
      if (b.site == null || !isHost(b.site)) {
        return reply.code(400).send(bad("site must be the host the API is on: a host name or an IP address, with no port."));
      }
      const c = checkApiCall(b.api_call);
      if ("error" in c) return reply.code(400).send(bad(c.error));
      fields = { site: b.site.toLowerCase(), login_title: null, longest: b.longest, detail: JSON.stringify(c.value) };
    } else {
      if (!b.grant_change || !only("grant_change")) {
        return reply.code(400).send(bad("A grant_change request has grant_change and nothing else: the server works out the site."));
      }
      const g = checkGrantChange(b.grant_change);
      if ("error" in g) return reply.code(400).send(bad(g.error));
      // A change is approved or refused as it stands: there is nothing to allow for longer.
      fields = { site: grantChangeSite(g.value), login_title: null, longest: "once", detail: JSON.stringify(g.value) };
    }
    // Asking a phone that cannot show the request would only wait out the clock.
    if (b.kind !== "sign_in" && !approvals.get(b.request_id) && !devices.anySupports(b.kind)) {
      return reply.code(409).send({ code: "no_capable_device",
        message: "No paired phone has a version of the Vouch app that can show this request. Update the app." });
    }
    const r = approvals.create({ request_id: b.request_id, kind: b.kind, agent: b.agent,
      expires_at: new Date(expires).toISOString(), ...fields });
    if ("conflict" in r) {
      return reply.code(409).send({ code: "bad_request", message: "That request_id is already used by a different request." });
    }
    return reply.code(202).send(status(r.approval));
  });

  app.get<{ Params: { id: string }; Querystring: { wait?: number } }>("/v1/approvals/:id", {
    schema: {
      querystring: {
        type: "object",
        additionalProperties: false,
        properties: { wait: { type: "integer", minimum: 0, maximum: MAX_WAIT_S } },
      },
    },
  }, async (req, reply) => {
    const a = await approvals.wait(req.params.id, req.query.wait ?? 0);
    return a ? status(a) : reply.code(404).send(notFound);
  });

  app.post<{ Params: { id: string } }>("/v1/approvals/:id/cancel", async (req, reply) => {
    const a = approvals.cancel(req.params.id);
    if (!a) return reply.code(404).send(notFound);
    if (a.state !== "cancelled") {
      return reply.code(409).send({ code: "already_decided", message: `The approval is already ${a.state}.`, ...status(a) });
    }
    return reply.code(204).send();
  });

  // Tell the owner's phones that a grant changed. It asks nothing, and its words are the server's.
  app.post<{ Body: { notice_id: string; grant_change: Parameters<typeof checkGrantChange>[0] } }>("/v1/notices", {
    schema: {
      body: {
        type: "object",
        additionalProperties: false,
        required: ["notice_id", "grant_change"],
        properties: { notice_id: { type: "string", pattern: "^[A-Za-z0-9_-]{8,64}$" }, grant_change: grantChangeSchema },
      },
    },
  }, async (req, reply) => {
    const g = checkGrantChange(req.body.grant_change);
    if ("error" in g) return reply.code(400).send(bad(g.error));
    const r = alerts.create({ alert_id: req.body.notice_id, severity: "info", category: "notice", grant_change: g.value,
      ...noticeText(g.value) });
    if ("refused" in r) {
      return r.refused === "conflict"
        ? reply.code(409).send({ code: "bad_request", message: "That notice_id is already used by a different notice or alert." })
        : reply.code(429).send({ code: "rate_limited", message: "Too many notices in the last hour." });
    }
    return reply.code(202).send({ notice_id: r.alert.alert_id, created_at: r.alert.created_at });
  });

  // Tell the owner's phones about a problem. The push carries only the id.
  app.post<{ Body: NewAlert }>("/v1/alerts", {
    schema: {
      body: {
        type: "object",
        additionalProperties: false,
        required: ["alert_id", "severity", "title", "body"],
        properties: {
          alert_id: { type: "string", pattern: "^[A-Za-z0-9_-]{8,64}$" },
          severity: { type: "string", enum: ["info", "warning", "critical"] },
          title: { type: "string", minLength: 1, maxLength: 120 },
          body: { type: "string", minLength: 1, maxLength: 2000 },
        },
      },
    },
  }, async (req, reply) => {
    if (!oneLine(req.body.title)) return reply.code(400).send(bad(`title ${PLAIN}`));
    if (!lines(req.body.body)) {
      return reply.code(400).send(bad("body must be visible text. Line breaks are allowed; other control or invisible characters are not."));
    }
    const r = alerts.create(req.body);
    if ("refused" in r) {
      return r.refused === "conflict"
        ? reply.code(409).send({ code: "bad_request", message: "That alert_id is already used by a different alert." })
        : reply.code(429).send({ code: "rate_limited", message: "Too many alerts in the last hour." });
    }
    return reply.code(202).send({ alert_id: r.alert.alert_id, created_at: r.alert.created_at });
  });
}
