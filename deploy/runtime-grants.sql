-- Run as sms_user in the application DB only. No ownership transfer or default grants.
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'sms_platform' OR current_user <> 'sms_user' THEN
        RAISE EXCEPTION 'Unexpected database or operator';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='sms_runtime') THEN
        CREATE ROLE sms_runtime NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
        COMMENT ON ROLE sms_runtime IS 'sms-platform managed runtime v1';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles r WHERE rolname='sms_runtime'
       AND shobj_description(r.oid,'pg_authid')='sms-platform managed runtime v1'
       AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
       AND NOT has_schema_privilege(r.oid,'public','CREATE')
       AND NOT has_database_privilege(r.oid,current_database(),'CREATE')
       AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR roleid=r.oid)
       AND NOT EXISTS (SELECT FROM pg_class WHERE relowner=r.oid)) THEN
        RAISE EXCEPTION 'Unexpected runtime role, membership, ownership or CREATE privileges';
    END IF;
END $$;
GRANT CONNECT ON DATABASE sms_platform TO sms_runtime;
GRANT USAGE ON SCHEMA public TO sms_runtime;
SET LOCAL search_path=public;
-- Freeze the rate once for old sends. No rewrite or UPDATE of email history.
SET LOCAL lock_timeout='5s';
CREATE TABLE IF NOT EXISTS work_watch (
    uid INTEGER PRIMARY KEY REFERENCES users(id),
    team INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('working','break','off')),
    since_ms BIGINT NOT NULL,
    last_ms BIGINT NOT NULL,
    kind TEXT NOT NULL
);
GRANT SELECT, INSERT, UPDATE ON work_watch TO sms_runtime;
CREATE TABLE IF NOT EXISTS work_activity_mark (
    uid INTEGER NOT NULL, team INTEGER NOT NULL, shift_ms BIGINT NOT NULL,
    at_ms BIGINT NOT NULL, kind TEXT NOT NULL, phone_country TEXT NOT NULL,
    PRIMARY KEY(uid,team,shift_ms,at_ms,kind)
);
CREATE INDEX IF NOT EXISTS activity_mark_day ON work_activity_mark(at_ms,team,uid);
GRANT SELECT, INSERT ON work_activity_mark TO sms_runtime;
CREATE TABLE IF NOT EXISTS work_presence (
    uid INTEGER PRIMARY KEY REFERENCES users(id),
    team INTEGER NOT NULL, beat BIGINT NOT NULL, exit_ms BIGINT
);
CREATE TABLE IF NOT EXISTS work_event (
    eid TEXT PRIMARY KEY, uid INTEGER NOT NULL REFERENCES users(id), team INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('idle','idle_notice','idle_warning','logout','lost','replace','lunch','lunch_late')),
    anchor BIGINT NOT NULL, issued BIGINT NOT NULL, recovered BIGINT,
    UNIQUE(uid,team,kind,anchor)
);
CREATE INDEX IF NOT EXISTS work_event_range ON work_event(team,uid,issued);
CREATE TABLE IF NOT EXISTS work_inbox (
    agent INTEGER NOT NULL REFERENCES users(id), eid TEXT NOT NULL REFERENCES work_event(eid),
    seen BIGINT, PRIMARY KEY(agent,eid)
);
CREATE INDEX IF NOT EXISTS work_inbox_unread ON work_inbox(agent,eid) WHERE seen IS NULL;
CREATE INDEX IF NOT EXISTS work_event_open ON work_event(uid,team) WHERE recovered IS NULL AND kind IN ('lost','logout');
GRANT SELECT, INSERT, UPDATE ON work_presence,work_event,work_inbox TO sms_runtime;

CREATE TABLE IF NOT EXISTS extension_secrets (
    extension_id INTEGER PRIMARY KEY REFERENCES extensions(id) ON DELETE CASCADE,
    ciphertext TEXT NOT NULL);
GRANT SELECT, INSERT, UPDATE ON extension_secrets TO sms_runtime;
CREATE TABLE IF NOT EXISTS sms_channel_guard (
    channel_id INTEGER PRIMARY KEY, blocked_until TIMESTAMP NOT NULL, code INTEGER NOT NULL);
GRANT SELECT, INSERT, UPDATE ON sms_channel_guard TO sms_runtime;
CREATE TABLE IF NOT EXISTS sms_carrier_audit (
    record_id BIGINT NOT NULL, token TEXT NOT NULL, channel_id INTEGER NOT NULL,
    country TEXT NOT NULL, reserved_at TIMESTAMP NOT NULL, rate_micros BIGINT NOT NULL,
    local_parts INTEGER NOT NULL, carrier_parts INTEGER, outcome TEXT NOT NULL DEFAULT 'pending',
    code INTEGER, source TEXT, PRIMARY KEY(record_id,token)
);
CREATE INDEX IF NOT EXISTS sms_carrier_time ON sms_carrier_audit(reserved_at,channel_id);
GRANT SELECT, INSERT, UPDATE ON sms_carrier_audit TO sms_runtime;
ALTER TABLE sms_api_configs ADD COLUMN IF NOT EXISTS sms_format TEXT NOT NULL DEFAULT '00';
ALTER TABLE sms_api_configs ADD COLUMN IF NOT EXISTS sms_prefix TEXT NOT NULL DEFAULT '';
ALTER TABLE email_records ADD COLUMN IF NOT EXISTS billed_micros BIGINT;
CREATE TABLE IF NOT EXISTS mail_billing_baseline (
    id INTEGER PRIMARY KEY CHECK (id=1), micros BIGINT NOT NULL CHECK (micros>=0));
INSERT INTO mail_billing_baseline(id,micros)
    VALUES (1,CAST(ROUND(COALESCE((SELECT unit_price FROM email_config ORDER BY id LIMIT 1),0)*1000000) AS BIGINT))
    ON CONFLICT(id) DO NOTHING;
GRANT SELECT ON mail_billing_baseline TO sms_runtime;
-- BEGIN MAIL GUARD
CREATE TABLE IF NOT EXISTS email_feedback_events (
    event_key TEXT PRIMARY KEY, notice_id TEXT NOT NULL, ses_id TEXT NOT NULL,
    record_id BIGINT, email TEXT NOT NULL, kind TEXT NOT NULL, subtype TEXT NOT NULL,
    diagnostic TEXT NOT NULL, occurred TEXT NOT NULL, received_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS mail_feedback_id ON email_feedback_events(ses_id,email);
CREATE INDEX IF NOT EXISTS mail_feedback_time ON email_feedback_events(received_at);
CREATE TABLE IF NOT EXISTS email_recipient_blocks (
    email TEXT NOT NULL, reason TEXT NOT NULL, hits INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL, expires_at TIMESTAMP, PRIMARY KEY(email,reason)
);
CREATE TABLE IF NOT EXISTS email_guard_sync (
    scope TEXT PRIMARY KEY, checked_at TIMESTAMP NOT NULL, state TEXT NOT NULL, scanned INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS email_permissions (
    contact_id BIGINT PRIMARY KEY, email TEXT NOT NULL, borrower TEXT NOT NULL, loan TEXT NOT NULL,
    evidence TEXT NOT NULL, decision TEXT NOT NULL, checked_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS mail_permission_identity ON email_permissions(borrower,loan);
CREATE TABLE IF NOT EXISTS email_loan_holds (
    borrower TEXT NOT NULL, loan TEXT NOT NULL, held_at TIMESTAMP NOT NULL,
    PRIMARY KEY (borrower,loan)
);
CREATE TABLE IF NOT EXISTS email_dispatch (
    record_id BIGINT PRIMARY KEY, contact_id BIGINT, borrower TEXT NOT NULL, loan TEXT NOT NULL,
    fingerprint TEXT NOT NULL, evidence TEXT, valid_until TIMESTAMP, claim_at TIMESTAMP, retry_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS email_frequency (
    scope TEXT PRIMARY KEY, last_at TIMESTAMP NOT NULL, record_id BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS mail_dispatch_loan ON email_dispatch(borrower,loan);
CREATE INDEX IF NOT EXISTS mail_outbox_pending ON email_records(lower(recipient_email)) WHERE status='pending';
-- END MAIL GUARD
GRANT SELECT, INSERT ON email_feedback_events TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON email_recipient_blocks,email_dispatch,email_guard_sync,email_frequency TO sms_runtime;
GRANT SELECT ON email_permissions,email_loan_holds TO sms_runtime;
-- BEGIN INFINITY TABLES
CREATE TABLE IF NOT EXISTS infinity_bindings (
    observed_at TIMESTAMP PRIMARY KEY, bindings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS infinity_cdr (
    source TEXT NOT NULL, call_key TEXT NOT NULL, country TEXT NOT NULL,
    started_at TIMESTAMP NOT NULL, extension TEXT NOT NULL,
    answered INTEGER NOT NULL, seconds INTEGER NOT NULL, raw_json TEXT NOT NULL,
    binding TEXT NOT NULL, account_id INTEGER, account_name TEXT, team_id INTEGER, team_name TEXT,
    PRIMARY KEY (source,call_key)
);
CREATE INDEX IF NOT EXISTS infinity_cdr_time ON infinity_cdr(started_at,source,call_key);
CREATE TABLE IF NOT EXISTS infinity_progress (
    source TEXT PRIMARY KEY, country TEXT NOT NULL, first_start TIMESTAMP NOT NULL,
    through_utc TIMESTAMP NOT NULL
);
-- END INFINITY TABLES
GRANT SELECT, INSERT ON infinity_cdr, infinity_bindings TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON infinity_progress TO sms_runtime;
GRANT SELECT ON sms_attempts TO sms_runtime;
GRANT SELECT ON sms_billed_attempts TO sms_runtime;
GRANT SELECT, INSERT ON access_history, send_logs, explicit_menu TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON users, email_config, email_fixed_template, email_records,
    email_replies, email_jobs, system_settings, sms_config, short_links, team_config,
    voice_config, voice_records TO sms_runtime;
DO $$
BEGIN
    IF to_regclass('public.staff_documents') IS NOT NULL THEN
        GRANT SELECT, INSERT, UPDATE ON staff_documents TO sms_runtime;
        GRANT INSERT ON staff_document_log TO sms_runtime;
    END IF;
    IF to_regclass('public.staff_profiles') IS NOT NULL THEN
        GRANT SELECT, INSERT, UPDATE ON staff_profiles,staff_bindings,staff_requests TO sms_runtime;
    END IF;
END $$;
GRANT SELECT, INSERT, UPDATE, DELETE ON access_grants, business_access, user_categories,
    contact_groups, contacts, templates, sms_billing_prices, email_app_senders,
    email_suppressions, sms_records, stats_cache, sms_api_configs, role_permissions,
    voice_configs, extensions TO sms_runtime;
DO $$
DECLARE seq regclass;
BEGIN
    IF to_regclass('public.webphone_records') IS NOT NULL THEN
        GRANT SELECT ON public.webphone_records TO sms_runtime;
    END IF;
    IF to_regclass('public.webphone_billing_prices') IS NOT NULL THEN
        GRANT SELECT ON public.webphone_billing_prices TO sms_runtime;
    END IF;
    FOR seq IN SELECT s.oid::regclass FROM pg_class s
        JOIN pg_depend d ON d.objid=s.oid AND d.classid='pg_class'::regclass
        JOIN pg_class t ON t.oid=d.refobjid AND d.refclassid='pg_class'::regclass
        WHERE s.relkind='S' AND d.deptype IN ('a','i') AND t.relnamespace='public'::regnamespace
          AND has_table_privilege('sms_runtime', t.oid, 'INSERT')
    LOOP
        EXECUTE format('GRANT USAGE ON SEQUENCE %s TO sms_runtime',seq);
    END LOOP;
END $$;
-- Keep archived names and IDs intact. Inactive, non-archived logins stay reserved.
CREATE UNIQUE INDEX IF NOT EXISTS users_live_username ON users(username) WHERE deleted_at IS NULL;
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_username_key;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        WHERE i.indrelid='public.users'::regclass AND i.indexrelid='public.users_live_username'::regclass
          AND i.indisunique AND i.indisvalid AND i.indnkeyatts=1
          AND pg_get_indexdef(i.indexrelid,1,true)='username'
          AND pg_get_expr(i.indpred,i.indrelid)='(deleted_at IS NULL)'
    ) OR EXISTS (
        SELECT 1 FROM pg_index i WHERE i.indrelid='public.users'::regclass
          AND i.indisunique AND i.indpred IS NULL AND i.indnkeyatts=1
          AND pg_get_indexdef(i.indexrelid,1,true)='username'
    ) THEN
        RAISE EXCEPTION 'Unexpected username uniqueness rule. Review users indexes.';
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS email_sender_team_app ON email_app_senders(team_creator_id,lower(trim(app_name))) WHERE team_creator_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS email_sender_global_app ON email_app_senders(lower(trim(app_name))) WHERE team_creator_id IS NULL;
ALTER TABLE email_app_senders DROP CONSTRAINT IF EXISTS email_app_senders_app_name_key;
ALTER TABLE email_records ADD COLUMN IF NOT EXISTS sender_display_name TEXT;
COMMIT;
