import type { DatabaseSync } from "node:sqlite";
import { storedGrantChange, type GrantChange } from "./detail.ts";
import type { Logger } from "./log.ts";

export type Severity = "info" | "warning" | "critical";
// A notice is stored with the alerts and asks nothing: it tells the owner a grant changed.
export type Category = "alert" | "notice";
export interface Alert {
  alert_id: string;
  severity: Severity;
  title: string;
  body: string;
  created_at: string;
  category: Category;
  grant_change?: GrantChange;
}
export type NewAlert = Pick<Alert, "alert_id" | "severity" | "title" | "body"> & Partial<Pick<Alert, "category" | "grant_change">>;

interface Row extends Omit<Alert, "grant_change"> { detail: string | null }
const COLUMNS = "alert_id, severity, title, body, created_at, category, detail";
const fromRow = ({ detail, ...a }: Row): Alert => detail === null ? a : { ...a, grant_change: storedGrantChange(detail) };

const RETENTION_MS = 30 * 24 * 3600 * 1000;
// A caller stuck in a loop must not bury the phone in notifications. Notices have
// their own allowance, so importing a file of grants can't use up the alerts.
const MAX_PER_HOUR: Record<Category, number> = { alert: 10, notice: 30 };

export class Alerts {
  readonly #db: DatabaseSync;
  readonly #log: Logger;
  readonly #now: () => number;
  created: (a: Alert) => void = () => {};

  constructor(db: DatabaseSync, log: Logger, now: () => number = Date.now) {
    this.#db = db;
    this.#log = log;
    this.#now = now;
  }

  // Repeating the same alert is safe (a retry); the same id with other text is refused.
  create(n: NewAlert): { alert: Alert } | { refused: "conflict" | "too_many" } {
    const category = n.category ?? "alert";
    const detail = n.grant_change ? JSON.stringify(n.grant_change) : null;
    const existing = this.#row(n.alert_id);
    if (existing) {
      const same = existing.severity === n.severity && existing.title === n.title && existing.body === n.body &&
        existing.category === category && existing.detail === detail;
      return same ? { alert: fromRow(existing) } : { refused: "conflict" };
    }
    const hourAgo = new Date(this.#now() - 3600 * 1000).toISOString();
    const recent = this.#db.prepare("SELECT count(*) AS n FROM alerts WHERE created_at > ? AND category = ?")
      .get(hourAgo, category) as { n: number };
    if (recent.n >= MAX_PER_HOUR[category]) {
      this.#log.warn({ alert_id: n.alert_id }, "alert_refused_too_many");
      return { refused: "too_many" };
    }
    const alert: Alert = { alert_id: n.alert_id, severity: n.severity, title: n.title, body: n.body,
      created_at: new Date(this.#now()).toISOString(), category, ...(n.grant_change ? { grant_change: n.grant_change } : {}) };
    this.#db.prepare(`INSERT INTO alerts (${COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)`)
      .run(alert.alert_id, alert.severity, alert.title, alert.body, alert.created_at, category, detail);
    // The text can name logins and files, so only the id, severity and category are logged.
    this.#log.info({ alert_id: alert.alert_id, severity: alert.severity, category }, "alert_created");
    this.created(alert);
    return { alert };
  }

  get(id: string): Alert | undefined {
    const row = this.#row(id);
    return row && fromRow(row);
  }

  #row(id: string): Row | undefined {
    return this.#db.prepare(`SELECT ${COLUMNS} FROM alerts WHERE alert_id = ?`).get(id) as Row | undefined;
  }

  // Newest first. Purging keeps this to the last 30 days; the cap is a backstop.
  recent(limit = 100): Alert[] {
    return (this.#db.prepare(`SELECT ${COLUMNS} FROM alerts ORDER BY created_at DESC, alert_id LIMIT ?`)
      .all(limit) as unknown as Row[]).map(fromRow);
  }

  purge(): void {
    this.#db.prepare("DELETE FROM alerts WHERE created_at < ?").run(new Date(this.#now() - RETENTION_MS).toISOString());
  }
}
