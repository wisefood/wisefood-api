-- The trail of privileged reads and changes: who looked at whose data, when.
--
-- Applied by hand like every other schema file here, and BEFORE the gateway
-- that writes it is rolled out: the console's conversation reads and exports
-- refuse to serve anything they cannot record here (they answer 503 until this
-- table exists). Every statement is idempotent, so re-running is safe.
--
-- Why a table of its own rather than `analytics.event` rows (the old way):
-- activity rows are consent-stripped, paused, switched off per app, dropped
-- when the recorder's queue is full and deleted after 365 days. The record of
-- an expert reading somebody's conversation must survive all five. In
-- particular it must not depend on the READER's analytics consent: an expert
-- who opted out used to vanish from their own audit trail.
--
-- Append-only by trigger: UPDATE is refused outright, and DELETE is refused
-- for anything younger than a year (the retention job removes rows after
-- ANALYTICS_AUDIT_RETENTION_DAYS, default 730). The application database role
-- owns the table, so this guards against the application, not against a DBA.

CREATE SCHEMA IF NOT EXISTS analytics;

CREATE TABLE IF NOT EXISTS analytics.privileged_access (
    id              BIGSERIAL PRIMARY KEY,
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- The Keycloak subject of the reader. Kept on erasure of a staff account:
    -- it is opaque once the account is gone, and it is the audit key.
    actor_id        VARCHAR(100),
    actor_roles     TEXT[],
    -- expert.conversation_read, expert.conversations_exported, admin.settings_changed, ...
    action          VARCHAR(64) NOT NULL,
    -- What was read: session, conversation, plan, feedback, setting, report.
    target_type     VARCHAR(32),
    target_id       VARCHAR(255),
    request_id      VARCHAR(64),
    -- Filters, counts, the setting's new value. Never the content read.
    props           JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS ix_privileged_access_time
    ON analytics.privileged_access (occurred_at DESC);
CREATE INDEX IF NOT EXISTS ix_privileged_access_actor
    ON analytics.privileged_access (actor_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS ix_privileged_access_target
    ON analytics.privileged_access (target_type, target_id);

CREATE OR REPLACE FUNCTION analytics.privileged_access_append_only()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'analytics.privileged_access is append-only';
    END IF;
    IF TG_OP = 'DELETE' AND OLD.occurred_at > now() - interval '365 days' THEN
        RAISE EXCEPTION 'analytics.privileged_access rows are kept for at least a year';
    END IF;
    RETURN OLD;
END;
$$;

DROP TRIGGER IF EXISTS privileged_access_append_only ON analytics.privileged_access;
CREATE TRIGGER privileged_access_append_only
    BEFORE UPDATE OR DELETE ON analytics.privileged_access
    FOR EACH ROW EXECUTE FUNCTION analytics.privileged_access_append_only();
