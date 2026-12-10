"""SQLite: the request log, standing approvals and API grants. Never holds a username, a password or a key."""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from .grants import NAME, Grant, GrantError, check, rule_hash

log = logging.getLogger("credbroker")

# Append only: each entry runs once, in order, tracked by PRAGMA user_version.
MIGRATIONS = [
    """
    CREATE TABLE requests (
      request_id TEXT PRIMARY KEY,
      ts TEXT NOT NULL,
      agent TEXT NOT NULL,
      login_id TEXT,
      login_title TEXT,
      site TEXT NOT NULL,
      reason TEXT NOT NULL,
      decision TEXT CHECK (decision IN ('once', 'always', 'standing', 'deny', 'timeout')),
      notify_ms INTEGER,
      decide_ms INTEGER,
      fill_ms INTEGER,
      result TEXT
    );
    CREATE INDEX requests_agent_ts ON requests (agent, ts);
    CREATE TABLE standing_approvals (
      id INTEGER PRIMARY KEY,
      agent TEXT NOT NULL,
      login_id TEXT NOT NULL,
      login_title TEXT NOT NULL,
      granted_at TEXT NOT NULL,
      revoked_at TEXT,
      revoked_by TEXT
    );
    CREATE UNIQUE INDEX standing_active ON standing_approvals (agent, login_id) WHERE revoked_at IS NULL;
    """,
    # API grants. `secret` is a reference to a key (op://, vault://), never the key.
    """
    CREATE TABLE grants (
      name TEXT PRIMARY KEY,
      description TEXT,
      upstream TEXT NOT NULL,
      ca TEXT,
      secret TEXT NOT NULL,
      header TEXT,
      username TEXT,  -- unused: HTTP Basic authentication was removed. Kept so that a database needs no migration.
      allow_plain_http INTEGER NOT NULL DEFAULT 0 CHECK (allow_plain_http IN (0, 1)),
      agents TEXT NOT NULL,
      CHECK ((header IS NULL) != (username IS NULL))
    );
    CREATE TABLE grant_rules (
      grant_name TEXT NOT NULL REFERENCES grants (name) ON DELETE CASCADE,
      position INTEGER NOT NULL,
      name TEXT NOT NULL,
      match TEXT NOT NULL,
      longest TEXT NOT NULL CHECK (longest IN ('once', 'timed', 'always')),
      PRIMARY KEY (grant_name, position),
      UNIQUE (grant_name, name)
    );
    CREATE TABLE grant_changes (
      id INTEGER PRIMARY KEY,
      ts TEXT NOT NULL,
      actor TEXT NOT NULL,
      grant_name TEXT NOT NULL,
      change TEXT NOT NULL CHECK (change IN ('added', 'changed', 'removed')),
      before TEXT,
      after TEXT,
      CHECK ((before IS NULL) = (change = 'added') AND (after IS NULL) = (change = 'removed'))
    );
    CREATE INDEX grant_changes_name ON grant_changes (grant_name, id);
    """,
    """
    ALTER TABLE grants ADD COLUMN forward TEXT NOT NULL DEFAULT '[]';
    """,
    # API calls in the request log, and what the owner allowed for longer than one call. SQLite cannot
    # change a CHECK in place, so `requests` is rebuilt to take the `timed` answer. A path is kept
    # without its query. No header and no body is ever kept.
    """
    CREATE TABLE requests_new (
      request_id TEXT PRIMARY KEY,
      ts TEXT NOT NULL,
      agent TEXT NOT NULL,
      login_id TEXT,
      login_title TEXT,
      site TEXT NOT NULL,
      reason TEXT NOT NULL,
      decision TEXT CHECK (decision IN ('once', 'timed', 'always', 'standing', 'deny', 'timeout')),
      notify_ms INTEGER,
      decide_ms INTEGER,
      fill_ms INTEGER,
      result TEXT,
      kind TEXT NOT NULL DEFAULT 'sign_in' CHECK (kind IN ('sign_in', 'api_call')),
      api TEXT,
      rule TEXT,
      method TEXT,
      path TEXT,
      status INTEGER,
      CHECK ((kind = 'api_call') = (api IS NOT NULL AND rule IS NOT NULL AND method IS NOT NULL AND path IS NOT NULL))
    );
    INSERT INTO requests_new (request_id, ts, agent, login_id, login_title, site, reason, decision, notify_ms, decide_ms,
                              fill_ms, result)
      SELECT request_id, ts, agent, login_id, login_title, site, reason, decision, notify_ms, decide_ms, fill_ms, result
      FROM requests;
    DROP TABLE requests;
    ALTER TABLE requests_new RENAME TO requests;
    CREATE INDEX requests_agent_ts ON requests (agent, ts);
    CREATE TABLE api_approvals (
      id INTEGER PRIMARY KEY,
      agent TEXT NOT NULL,
      api TEXT NOT NULL,
      rule TEXT NOT NULL,
      rule_hash TEXT NOT NULL,
      kind TEXT NOT NULL CHECK (kind IN ('timed', 'always')),
      granted_at TEXT NOT NULL,
      expires_at TEXT,
      request_id TEXT,
      ended_at TEXT,
      ended_by TEXT,
      CHECK ((kind = 'timed') = (expires_at IS NOT NULL))
    );
    CREATE UNIQUE INDEX api_approvals_active ON api_approvals (agent, api, rule) WHERE ended_at IS NULL;
    """,
]

OUTCOME_FIELDS = {"login_id", "login_title", "decision", "notify_ms", "decide_ms", "fill_ms", "result", "status"}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Stale(Exception):
    """The grant is not what the caller last saw, so its change was not made."""


class Store:
    def __init__(self, path: Path | str, readonly: bool = False):
        """`readonly`: for a reader that is not the broker and may not write where the database is.
        The file is opened as it is: never created, never brought up to date."""
        if readonly:
            self._db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, isolation_level=None)
            self._db.row_factory = sqlite3.Row
            return
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            self._db.executescript(f"BEGIN; {sql}; PRAGMA user_version = {i}; COMMIT;")

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self._db.execute(sql, args).fetchall()

    # requests

    def start_request(self, agent: str, site: str, reason: str) -> str:
        request_id = secrets.token_hex(8)
        self._q("INSERT INTO requests (request_id, ts, agent, site, reason) VALUES (?, ?, ?, ?, ?)",
                (request_id, now(), agent, site, reason))
        return request_id

    def start_api_request(self, request_id: str, agent: str, site: str, reason: str, api: str, rule: str, method: str,
                          path: str) -> None:
        self._q("INSERT INTO requests (request_id, ts, agent, site, reason, kind, api, rule, method, path)"
                " VALUES (?, ?, ?, ?, ?, 'api_call', ?, ?, ?, ?)", (request_id, now(), agent, site, reason, api, rule, method, path))

    def update_request(self, request_id: str, **fields) -> None:
        if bad := set(fields) - OUTCOME_FIELDS:
            raise ValueError(f"not request outcome fields: {sorted(bad)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._q(f"UPDATE requests SET {cols} WHERE request_id = ?", (*fields.values(), request_id))  # noqa: S608 - column names checked against OUTCOME_FIELDS

    def recent_requests(self, limit: int = 200) -> list[dict]:
        """The request log, newest first."""
        return [dict(r) for r in self._q("SELECT * FROM requests ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,))]

    def get_request(self, request_id: str) -> dict | None:
        rows = self._q("SELECT * FROM requests WHERE request_id = ?", (request_id,))
        return dict(rows[0]) if rows else None

    # standing approvals

    def grant(self, agent: str, login_id: str, login_title: str) -> bool:
        """False if one is already active."""
        try:
            self._q("INSERT INTO standing_approvals (agent, login_id, login_title, granted_at)"
                    " VALUES (?, ?, ?, ?)", (agent, login_id, login_title, now()))
            return True
        except sqlite3.IntegrityError:
            return False

    def is_standing(self, agent: str, login_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM standing_approvals WHERE agent = ? AND login_id = ?"
                            " AND revoked_at IS NULL", (agent, login_id)))

    def approvals(self, agent: str | None = None) -> list[dict]:
        sql = "SELECT agent, login_id, login_title, granted_at FROM standing_approvals WHERE revoked_at IS NULL"
        rows = self._q(sql + " AND agent = ? ORDER BY id", (agent,)) if agent else self._q(sql + " ORDER BY id")
        return [dict(r) for r in rows]

    def revoke_missing(self, agent: str, present: set[str], by: str = "vault") -> list[str]:
        """Revoke this agent's standing approvals whose login is no longer in its vault."""
        gone = [r for r in self._q(
            "SELECT id, login_title, login_id FROM standing_approvals WHERE agent = ? AND revoked_at IS NULL", (agent,))
            if r["login_id"] not in present]
        for r in gone:
            self._q("UPDATE standing_approvals SET revoked_at = ?, revoked_by = ? WHERE id = ?", (now(), by, r["id"]))
        return [r["login_title"] for r in gone]

    def revoke(self, agent: str, login_id: str, by: str) -> bool:
        cur = self._db.execute("UPDATE standing_approvals SET revoked_at = ?, revoked_by = ?"
                               " WHERE agent = ? AND login_id = ? AND revoked_at IS NULL",
                               (now(), by, agent, login_id))
        return cur.rowcount > 0

    # API approvals: what the owner allowed from the phone for an hour, or until revoked

    def api_approval(self, agent: str, api: str, rule: str) -> dict | None:
        """The one in force for this agent, API and rule, if any. Whether it still holds is the caller's to check."""
        rows = self._q("SELECT * FROM api_approvals WHERE agent = ? AND api = ? AND rule = ? AND ended_at IS NULL", (agent, api, rule))
        return dict(rows[0]) if rows else None

    def allow_api(self, agent: str, api: str, rule: str, rule_hash: str, kind: str, expires_at: str | None,
                  request_id: str) -> None:
        """Record the owner's answer. It replaces whatever was in force for the same agent, API and rule."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._q("UPDATE api_approvals SET ended_at = ?, ended_by = 'replaced' WHERE agent = ? AND api = ? AND rule = ?"
                    " AND ended_at IS NULL", (now(), agent, api, rule))
            self._q("INSERT INTO api_approvals (agent, api, rule, rule_hash, kind, granted_at, expires_at, request_id)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (agent, api, rule, rule_hash, kind, now(), expires_at, request_id))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def end_api(self, agent: str, api: str, rule: str, by: str) -> bool:
        cur = self._db.execute("UPDATE api_approvals SET ended_at = ?, ended_by = ? WHERE agent = ? AND api = ? AND rule = ?"
                               " AND ended_at IS NULL", (now(), by, agent, api, rule))
        return cur.rowcount > 0

    def _end_changed(self, api: str | None = None) -> None:
        """End every approval whose rule is gone or no longer what was approved, or whose agent is off the grant."""
        active = (self._q("SELECT * FROM api_approvals WHERE ended_at IS NULL AND api = ?", (api,)) if api
                  else self._q("SELECT * FROM api_approvals WHERE ended_at IS NULL"))
        grants = {g.name: g for g in self._read_grants()} if active else {}
        for a in active:
            g = grants.get(a["api"])
            r = next((r for r in g.rules if r.name == a["rule"]), None) if g else None
            if r is None or a["agent"] not in g.agents or rule_hash(g, r) != a["rule_hash"]:
                self._q("UPDATE api_approvals SET ended_at = ?, ended_by = 'grant changed' WHERE id = ?", (now(), a["id"]))

    def api_approvals(self, agent: str | None = None, at: datetime | None = None) -> list[dict]:
        """Those in force now. One that ran out, or whose grant changed, is ended here and not listed."""
        at = at or datetime.now(UTC)
        self._end_changed()
        self._q("UPDATE api_approvals SET ended_at = ?, ended_by = 'expired' WHERE ended_at IS NULL AND expires_at IS NOT NULL"
                " AND expires_at <= ?", (now(), at.isoformat(timespec="seconds")))
        sql = "SELECT agent, api, rule, kind, granted_at, expires_at FROM api_approvals WHERE ended_at IS NULL"
        rows = self._q(sql + " AND agent = ? ORDER BY id", (agent,)) if agent else self._q(sql + " ORDER BY id")
        return [dict(r) for r in rows]

    # API grants

    _GRANTS = ("SELECT g.*, r.name AS rule_name, r.match AS rule_match, r.longest AS rule_longest"
               " FROM grants g LEFT JOIN grant_rules r ON r.grant_name = g.name")

    def _read_grants(self, where: str = "", args: tuple = ()) -> list[Grant]:
        """Grants with their rules, read in one statement so that a save in between cannot give one
        grant another's rules. Each is checked again as it is read: the database is a file, and a row
        that was edited by hand, or written by an older broker, is not trusted because it is there.
        One that does not pass is left out, as if it had been removed, and logged."""
        rows: dict[str, list[sqlite3.Row]] = {}
        for r in self._q(f"{self._GRANTS} {where} ORDER BY g.name, r.position", args):
            rows.setdefault(r["name"], []).append(r)
        out = []
        for name, group in rows.items():
            g = group[0]
            try:
                d = {"description": g["description"], "upstream": g["upstream"], "ca": g["ca"], "secret": g["secret"],
                     "agents": json.loads(g["agents"]), "forward": json.loads(g["forward"]) or None,
                     "allow_plain_http": bool(g["allow_plain_http"]),
                     "rules": [{"name": r["rule_name"], "match": json.loads(r["rule_match"]), "longest": r["rule_longest"]}
                               for r in group if r["rule_name"] is not None]}
                d["header"] = g["header"]
                # No lookup here: where a plain-http name points is checked when the call is made.
                out.append(check(name, {k: v for k, v in d.items() if v is not None}, lambda host: ["127.0.0.1"]))
            except (GrantError, ValueError, TypeError) as e:
                log.error("the stored grant %r is not valid and is not used: %s", name if NAME.fullmatch(str(name)) else "?", e)
        return out

    def api_grants(self) -> list[Grant]:
        return self._read_grants()

    def api_grant(self, name: str) -> Grant | None:
        found = self._read_grants("WHERE g.name = ?", (name,))
        return found[0] if found else None

    def save_api_grant(self, g: Grant, actor: str, was: Grant | None | type[Stale] = Stale) -> str | None:
        """Add or replace a grant that grants.check has passed. Returns 'added', 'changed', or None when nothing differs.
        With `was`, raises Stale and changes nothing unless the grant is still that one (None: not there)."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            before = self.api_grant(g.name)
            if was is not Stale and before != was:
                raise Stale(g.name)
            if before == g:
                self._db.execute("ROLLBACK")
                return None
            self._q("DELETE FROM grants WHERE name = ?", (g.name,))
            self._q("INSERT INTO grants (name, description, upstream, ca, secret, header, username, allow_plain_http, agents,"
                    " forward) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (g.name, g.description, g.upstream, g.ca, g.secret, g.header, None, int(g.allow_plain_http),
                     json.dumps(list(g.agents)), json.dumps(list(g.forward))))
            for i, r in enumerate(g.rules):
                self._q("INSERT INTO grant_rules (grant_name, position, name, match, longest) VALUES (?, ?, ?, ?, ?)",
                        (g.name, i, r.name, json.dumps(list(r.match)), r.longest))
            change = "changed" if before else "added"
            self._q("INSERT INTO grant_changes (ts, actor, grant_name, change, before, after) VALUES (?, ?, ?, ?, ?, ?)",
                    (now(), actor, g.name, change, json.dumps(before.as_dict()) if before else None, json.dumps(g.as_dict())))
            self._end_changed(g.name)  # with the change, not after it: an approval never outlives what was approved
            self._db.execute("COMMIT")
            return change
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def remove_api_grant(self, name: str, actor: str, was: Grant | None | type[Stale] = Stale) -> bool:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            before = self.api_grant(name)
            if was is not Stale and before != was:
                raise Stale(name)
            if before:
                self._q("DELETE FROM grants WHERE name = ?", (name,))
                self._q("INSERT INTO grant_changes (ts, actor, grant_name, change, before) VALUES (?, ?, ?, 'removed', ?)",
                        (now(), actor, name, json.dumps(before.as_dict())))
                self._end_changed(name)
            self._db.execute("COMMIT")
            return before is not None
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def api_grant_changes(self, name: str | None = None) -> list[dict]:
        """Every change, oldest first: who, when, and the grant before and after."""
        rows = (self._q("SELECT * FROM grant_changes WHERE grant_name = ? ORDER BY id", (name,)) if name
                else self._q("SELECT * FROM grant_changes ORDER BY id"))
        return [{"ts": r["ts"], "actor": r["actor"], "grant": r["grant_name"], "change": r["change"],
                 "before": json.loads(r["before"]) if r["before"] else None,
                 "after": json.loads(r["after"]) if r["after"] else None} for r in rows]
