-- kita-email schema (Postgres 14+)
--
-- __KITA_SCHEMA__ is a placeholder substituted at apply time
-- (see scripts/apply-schema.sh, env KITA_DB_SCHEMA, default "app").
-- Tables use kita-db's naming (kita_ prefix) so they sit beside it in "app".
-- Idempotent: safe to re-run.
--
-- Relationship to kita-db: app.kita_email_subscribers.bounce_time and
-- complaint_time describe a newsletter LIST. kita_email_suppressions below is
-- the per-address SEND gate for every email the product sends. They do not
-- conflict. To keep the list in step, pass an on_suppress hook to the
-- feedback handler that stamps kita_email_subscribers (see README).

CREATE SCHEMA IF NOT EXISTS __KITA_SCHEMA__;

-- ============================================================================
-- kita_email_sends: the sent-log. One row per idempotency key.
-- Claim-before-send: a row is inserted as 'sending' before the provider call.
-- A 'sent' row is never re-claimed, so a retry never double-sends.
-- ============================================================================
CREATE TABLE IF NOT EXISTS __KITA_SCHEMA__.kita_email_sends (
    idempotency_key      VARCHAR(255) PRIMARY KEY,   -- caller-chosen, e.g. "receipt:in_1Pz..."
    template             VARCHAR(100) NOT NULL,
    to_address           VARCHAR(320) NOT NULL,      -- lowercased
    status               VARCHAR(20)  NOT NULL DEFAULT 'sending',
    attempts             INTEGER      NOT NULL DEFAULT 1,
    provider             VARCHAR(50),                -- ses | outbox | <your provider>
    provider_message_id  VARCHAR(255),               -- SES MessageId; joins bounce/complaint feedback
    subject              TEXT,
    error                TEXT,                       -- last failure or suppression reason
    feedback             VARCHAR(20),                -- bounce | complaint (from SNS)
    feedback_at          TIMESTAMPTZ,
    claimed_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    finished_at          TIMESTAMPTZ,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT kita_email_sends_status_check
        CHECK (status IN ('sending', 'sent', 'failed', 'suppressed')),
    CONSTRAINT kita_email_sends_feedback_check
        CHECK (feedback IS NULL OR feedback IN ('bounce', 'complaint'))
);
CREATE INDEX IF NOT EXISTS idx_kita_email_sends_message_id
    ON __KITA_SCHEMA__.kita_email_sends (provider_message_id)
    WHERE provider_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_kita_email_sends_to
    ON __KITA_SCHEMA__.kita_email_sends (to_address, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kita_email_sends_status
    ON __KITA_SCHEMA__.kita_email_sends (status, claimed_at);

COMMENT ON TABLE __KITA_SCHEMA__.kita_email_sends IS
    'Transactional email sent-log. Claim-before-send on idempotency_key: sending -> sent | failed | suppressed. sent is terminal; failed/suppressed may be re-claimed; a sending claim older than KITA_EMAIL_CLAIM_TTL_SECONDS counts as crashed and may be re-claimed.';

-- ============================================================================
-- kita_email_suppressions: addresses the product must not send to.
-- Filled by the SES -> SNS bounce/complaint handler (and by hand: reason manual).
-- Worst reason wins: complaint > bounce > manual.
-- ============================================================================
CREATE TABLE IF NOT EXISTS __KITA_SCHEMA__.kita_email_suppressions (
    email              VARCHAR(320) PRIMARY KEY,     -- lowercased
    reason             VARCHAR(20)  NOT NULL,
    detail             TEXT,                         -- bounce subtype + diagnostic, or complaint type
    source_message_id  VARCHAR(255),                 -- provider message that triggered it
    event_count        INTEGER      NOT NULL DEFAULT 1,
    first_event_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    last_event_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT kita_email_suppressions_reason_check
        CHECK (reason IN ('bounce', 'complaint', 'manual'))
);

COMMENT ON TABLE __KITA_SCHEMA__.kita_email_suppressions IS
    'Per-address send gate. A send to a suppressed address is skipped and logged as status=suppressed in kita_email_sends.';

-- ============================================================================
-- Retention. Idempotency keys only need to outlive the caller's retry window.
-- Call from a scheduled job, e.g. SELECT app.kita_email_cleanup_sends(90);
-- ============================================================================
CREATE OR REPLACE FUNCTION __KITA_SCHEMA__.kita_email_cleanup_sends(retention_days integer DEFAULT 90)
RETURNS integer
LANGUAGE plpgsql
AS $$
DECLARE
    deleted_count integer;
BEGIN
    DELETE FROM __KITA_SCHEMA__.kita_email_sends
     WHERE created_at < now() - make_interval(days => retention_days)
       AND status <> 'sending';
    GET DIAGNOSTICS deleted_count = ROW_COUNT;
    RETURN deleted_count;
END;
$$;
