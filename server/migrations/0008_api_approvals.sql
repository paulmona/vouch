-- API approvals. Two new request kinds (api_call, grant_change), a new answer
-- (timed, "Allow for 1 hour"), what each phone's app can show, and notices.
--
-- Adding a kind or a state means rebuilding approvals, because SQLite can't
-- change a CHECK constraint in place. As in 0006: request_fetches references
-- approvals with ON DELETE CASCADE, so park its rows while approvals is rebuilt.
CREATE TABLE request_fetches_parked AS SELECT * FROM request_fetches;
DROP TABLE request_fetches;

CREATE TABLE approvals_new (
  request_id   TEXT PRIMARY KEY,
  kind         TEXT NOT NULL CHECK (kind IN ('sign_in', 'web_login', 'sms_contact', 'api_call', 'grant_change')),
  agent        TEXT NOT NULL,
  site         TEXT NOT NULL,
  login_title  TEXT,
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  state        TEXT NOT NULL DEFAULT 'pending'
               CHECK (state IN ('pending', 'once', 'timed', 'always', 'deny', 'timeout', 'cancelled')),
  decided_at   TEXT,
  device_id    TEXT,
  push_sent_at TEXT,
  fetched_at   TEXT,
  sms_phone    TEXT,
  sms_name     TEXT,
  sms_reason   TEXT,
  -- Only for api_call and grant_change: the most the owner may grant (once,
  -- timed or always), and what the phone shows, as JSON in the contract's shape.
  longest      TEXT CHECK (longest IN ('once', 'timed', 'always')),
  detail       TEXT,
  CHECK ((kind = 'sms_contact') = (sms_phone IS NOT NULL AND sms_name IS NOT NULL AND sms_reason IS NOT NULL)),
  CHECK ((kind IN ('api_call', 'grant_change')) = (longest IS NOT NULL AND detail IS NOT NULL))
);
INSERT INTO approvals_new (request_id, kind, agent, site, login_title, created_at, expires_at, state,
                           decided_at, device_id, push_sent_at, fetched_at, sms_phone, sms_name, sms_reason)
  SELECT request_id, kind, agent, site, login_title, created_at, expires_at, state,
         decided_at, device_id, push_sent_at, fetched_at, sms_phone, sms_name, sms_reason FROM approvals;
DROP TABLE approvals;
ALTER TABLE approvals_new RENAME TO approvals;
CREATE INDEX approvals_pending ON approvals (expires_at) WHERE state = 'pending';

CREATE TABLE request_fetches (
  request_id  TEXT NOT NULL REFERENCES approvals (request_id) ON DELETE CASCADE,
  device_id   TEXT NOT NULL,
  fetched_at  TEXT NOT NULL,
  PRIMARY KEY (request_id, device_id)
);
INSERT INTO request_fetches SELECT request_id, device_id, fetched_at FROM request_fetches_parked;
DROP TABLE request_fetches_parked;

-- What this phone's app says it can show, as a comma-separated list
-- (api_call, grant_change, notice). An app from before this migration says
-- nothing and is never sent a kind it would fail to read.
ALTER TABLE devices ADD COLUMN supports TEXT NOT NULL DEFAULT '';

-- A notice tells the owner something happened and asks nothing: a grant was
-- added, changed or removed. It is stored and listed with alerts. detail is the
-- change, as JSON in the contract's shape.
ALTER TABLE alerts ADD COLUMN category TEXT NOT NULL DEFAULT 'alert' CHECK (category IN ('alert', 'notice'));
ALTER TABLE alerts ADD COLUMN detail TEXT;
