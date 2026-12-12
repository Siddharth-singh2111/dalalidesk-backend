-- DM approvals (Dec 2026): unlock / deletion / previous-year entry requests,
-- request notes, Trash, WhatsApp outbox, in-app notifications, users.whatsapp.
-- Idempotent: safe to run more than once. Run BEFORE deploying the backend.

BEGIN;

ALTER TABLE users ADD COLUMN IF NOT EXISTS whatsapp varchar(15);
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_whatsapp_digits') THEN
    ALTER TABLE users ADD CONSTRAINT users_whatsapp_digits CHECK (whatsapp IS NULL OR whatsapp ~ '^[0-9]{8,15}$');
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS app_settings (
  key         text PRIMARY KEY,
  value       text,
  updated_at  timestamptz NOT NULL DEFAULT now(),
  updated_by  bigint REFERENCES users(id)
);
INSERT INTO app_settings (key, value) VALUES
  ('notify_group', ''),             -- WhatsApp group JID for new requests + 9 pm summary
  ('notify_enabled', 'false'),      -- master switch for WhatsApp (outbox rows are only written when true)
  ('requester_whatsapp', 'true'),   -- WhatsApp on a decision (to decision_whatsapp, else the requester's own number)
  ('decision_whatsapp', ''),        -- one office number that gets EVERY staff decision (owner 2026-12-12)
  ('summary_pdf', 'true'),          -- 9 pm summary to the group
  ('frontend_base_url', '')         -- e.g. https://dm-agency-frontend.vercel.app
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS approval_requests (
  id              serial PRIMARY KEY,
  kind            text NOT NULL CHECK (kind IN ('unlock', 'delete', 'entry')),
  record_type     text NOT NULL CHECK (record_type IN ('register_entry', 'memo_entry', 'dalali_entry')),
  record_id       integer,
  requester_id    bigint NOT NULL REFERENCES users(id),
  reason_code     text CHECK (reason_code IS NULL OR reason_code IN
                    ('double_entry', 'incorrect_entry', 'mistake', 'bill_not_found', 'other')),
  reason          text CHECK (reason IS NULL OR length(reason) <= 1000),
  original_type   text CHECK (original_type IS NULL OR original_type IN ('register_entry', 'memo_entry', 'dalali_entry')),
  original_id     integer,
  payload         jsonb,
  summary         jsonb NOT NULL DEFAULT '{}'::jsonb,
  status          text NOT NULL DEFAULT 'pending' CHECK (status IN
                    ('pending', 'approved', 'rejected', 'failed', 'used', 'expired', 'withdrawn')),
  decided_by      bigint REFERENCES users(id),
  decided_at      timestamptz,
  decision_note   text CHECK (decision_note IS NULL OR length(decision_note) <= 1000),
  failure         text,
  expires_at      timestamptz,
  used_at         timestamptz,
  result_id       integer,          -- entry: the saved record id; delete: trash id
  created_at      timestamptz NOT NULL DEFAULT now(),
  CHECK ((kind = 'entry') = (payload IS NOT NULL)),
  CHECK (kind = 'entry' OR record_id IS NOT NULL),
  CHECK (reason_code IS DISTINCT FROM 'double_entry' OR original_id IS NOT NULL)
);
-- One waiting request per entry and kind (unlock / delete).
CREATE UNIQUE INDEX IF NOT EXISTS approval_requests_one_pending
  ON approval_requests (kind, record_type, record_id) WHERE status = 'pending' AND record_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS approval_requests_status ON approval_requests (status, created_at DESC);
CREATE INDEX IF NOT EXISTS approval_requests_requester ON approval_requests (requester_id, created_at DESC);
CREATE INDEX IF NOT EXISTS approval_requests_decided ON approval_requests (decided_at) WHERE decided_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS request_notes (
  id          serial PRIMARY KEY,
  request_id  integer NOT NULL REFERENCES approval_requests(id) ON DELETE CASCADE,
  author_id   bigint NOT NULL REFERENCES users(id),
  body        text NOT NULL CHECK (length(btrim(body)) BETWEEN 1 AND 1000),
  created_at  timestamptz NOT NULL DEFAULT now(),
  edited_at   timestamptz
);
CREATE INDEX IF NOT EXISTS request_notes_request ON request_notes (request_id, created_at);

CREATE TABLE IF NOT EXISTS trash (
  id           serial PRIMARY KEY,
  record_type  text NOT NULL,
  record_id    integer NOT NULL,
  label        text NOT NULL,
  summary      jsonb NOT NULL DEFAULT '{}'::jsonb,
  snapshot     jsonb NOT NULL,
  deleted_by   bigint REFERENCES users(id),
  deleted_at   timestamptz NOT NULL DEFAULT now(),
  request_id   integer REFERENCES approval_requests(id)
);
CREATE INDEX IF NOT EXISTS trash_deleted_at ON trash (deleted_at DESC);

CREATE TABLE IF NOT EXISTS notification_outbox (
  id             serial PRIMARY KEY,
  kind           text NOT NULL,                 -- new_request | decision | summary
  recipient      text NOT NULL CHECK (recipient ~ '^([0-9]{8,15}|[0-9]{5,24}(-[0-9]{5,24})?@g\.us)$'),
  body           text NOT NULL,
  media_name     text,
  media          bytea,
  dedupe_key     text UNIQUE,
  status         text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'cancelled')),
  attempts       integer NOT NULL DEFAULT 0,
  next_try_at    timestamptz NOT NULL DEFAULT now(),
  claimed_at     timestamptz,
  sent_at        timestamptz,
  last_error     text,
  request_id     integer REFERENCES approval_requests(id),
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notification_outbox_due ON notification_outbox (next_try_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS user_notifications (
  id          serial PRIMARY KEY,
  user_id     bigint NOT NULL REFERENCES users(id),
  request_id  integer REFERENCES approval_requests(id) ON DELETE CASCADE,
  kind        text NOT NULL,
  title       text NOT NULL,
  body        text,
  link        text,
  read_at     timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (request_id, kind, user_id)
);
CREATE INDEX IF NOT EXISTS user_notifications_user ON user_notifications (user_id, created_at DESC);

COMMIT;
