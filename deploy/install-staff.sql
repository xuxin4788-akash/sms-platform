\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path=public;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='3s';
DO $$
BEGIN
    IF current_database() <> 'sms_platform' OR current_user <> 'sms_user' THEN
        RAISE EXCEPTION 'Unexpected database or operator';
    END IF;
END $$;
SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_db'));
-- BEGIN SHARED SCHEMA
CREATE TABLE IF NOT EXISTS module_migrations (
    module TEXT NOT NULL, version INTEGER NOT NULL,
    applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(module,version)
);
CREATE TABLE IF NOT EXISTS staff_invite_links (
    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, recruiter_id INTEGER NOT NULL REFERENCES users(id),
    country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo')),
    label TEXT, source TEXT, max_uses INTEGER NOT NULL DEFAULT 1 CHECK(max_uses>=0),
    used_count INTEGER NOT NULL DEFAULT 0 CHECK(used_count>=0), expires_at TIMESTAMP,
    revoked_at TIMESTAMP, created_at TIMESTAMP NOT NULL
);
CREATE TABLE IF NOT EXISTS staff_apply_rate (
    bucket INTEGER PRIMARY KEY, window_id BIGINT NOT NULL, hits INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS staff_lead_codes (
    lead_id INTEGER NOT NULL REFERENCES users(id), country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo')),
    code TEXT NOT NULL UNIQUE
    CHECK(length(code) BETWEEN 1 AND 8 AND upper(code)=code), next_seq INTEGER NOT NULL DEFAULT 1 CHECK(next_seq>=1),
    updated_by INTEGER NOT NULL REFERENCES users(id), updated_at TIMESTAMP NOT NULL, PRIMARY KEY(lead_id,country)
);
CREATE TABLE IF NOT EXISTS staff_sequences (
    seq_key TEXT PRIMARY KEY, next_val INTEGER NOT NULL DEFAULT 1 CHECK(next_val>=1)
);
-- BEGIN PG UPGRADE
DO $upgrade$
BEGIN
    ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0,1));
    ALTER TABLE staff_invite_links ADD COLUMN IF NOT EXISTS country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo'));
    ALTER TABLE staff_lead_codes ADD COLUMN IF NOT EXISTS country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo'));
    IF EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_lead_codes'::regclass
               AND contype='p' AND cardinality(conkey)=1) THEN
        ALTER TABLE staff_lead_codes DROP CONSTRAINT staff_lead_codes_pkey,
            DROP CONSTRAINT IF EXISTS staff_lead_codes_code_check,
            DROP CONSTRAINT IF EXISTS staff_code_chars, ADD PRIMARY KEY(lead_id,country);
    END IF;
    ALTER TABLE IF EXISTS staff_profiles ADD COLUMN IF NOT EXISTS country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo')),
        ADD COLUMN IF NOT EXISTS portal_user_id INTEGER REFERENCES users(id),
        ADD COLUMN IF NOT EXISTS payout_method TEXT NOT NULL DEFAULT 'binance_id',
        ADD COLUMN IF NOT EXISTS payout_account TEXT NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS payout_confirmed_at TIMESTAMP,
        ADD COLUMN IF NOT EXISTS resigned_at TIMESTAMP,
        ADD COLUMN IF NOT EXISTS resign_reason TEXT NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS resigned_by INTEGER REFERENCES users(id),
        ADD COLUMN IF NOT EXISTS portal_access_until TIMESTAMP;
    IF to_regclass('staff_profiles') IS NOT NULL AND NOT EXISTS (
        SELECT FROM pg_attribute WHERE attrelid=to_regclass('staff_profiles') AND attname='stage' AND NOT attisdropped
    ) THEN
        ALTER TABLE staff_profiles ALTER COLUMN number DROP NOT NULL, ALTER COLUMN team_id DROP NOT NULL,
            DROP CONSTRAINT IF EXISTS staff_profiles_number_key,
            ADD COLUMN stage TEXT NOT NULL DEFAULT 'confirmed',
            ADD COLUMN recruiter_id INTEGER REFERENCES users(id),
            ADD COLUMN invite_link_id TEXT REFERENCES staff_invite_links(id),
            ADD COLUMN training_number TEXT,
            ADD COLUMN phone_hash TEXT,
            ADD COLUMN identity_hash TEXT,
            ADD COLUMN contact_phone TEXT DEFAULT '',
            ADD COLUMN source TEXT,
            ADD COLUMN notes TEXT,
            ADD COLUMN updated_at TIMESTAMP,
            ADD COLUMN training_issued_at TIMESTAMP,
            ADD COLUMN confirmed_at TIMESTAMP,
            ADD COLUMN rejected_at TIMESTAMP,
            ADD COLUMN reject_reason TEXT,
            ADD CONSTRAINT staff_stage CHECK(stage IN ('hr_review','training_review','in_training','lead_review','final_review','confirmed','rejected')),
            ADD CONSTRAINT staff_confirmed CHECK(stage<>'confirmed' OR (number IS NOT NULL AND team_id IS NOT NULL)),
            ADD CONSTRAINT staff_disabled CHECK(stage='confirmed' OR enabled=0),
            ADD CONSTRAINT staff_trained CHECK(stage NOT IN ('in_training','lead_review','final_review') OR training_number IS NOT NULL);
    END IF;
    -- Also upgrade installations that already have the first v2 contract.
    IF to_regclass('staff_profiles') IS NOT NULL AND NOT EXISTS (
        SELECT FROM pg_attribute WHERE attrelid=to_regclass('staff_profiles') AND attname='email' AND NOT attisdropped
    ) THEN
        ALTER TABLE staff_profiles ALTER COLUMN contact_phone SET DEFAULT '',
            ADD COLUMN IF NOT EXISTS email TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS first_names TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS last_names TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS residence_state TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS power_backup TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS power_backup_other TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS age INTEGER CONSTRAINT staff_age CHECK(age BETWEEN 18 AND 80),
            ADD COLUMN IF NOT EXISTS avail_9_to_6 INTEGER CONSTRAINT staff_avail_9_to_6 CHECK(avail_9_to_6 IN (0,1)),
            ADD COLUMN IF NOT EXISTS has_stable_internet INTEGER CONSTRAINT staff_has_stable_internet CHECK(has_stable_internet IN (0,1)),
            ADD COLUMN IF NOT EXISTS has_android INTEGER CONSTRAINT staff_has_android CHECK(has_android IN (0,1)),
            ADD COLUMN IF NOT EXISTS has_computer INTEGER CONSTRAINT staff_has_computer CHECK(has_computer IN (0,1));
    END IF;
END $upgrade$;
-- END PG UPGRADE
CREATE TABLE IF NOT EXISTS staff_profiles (
    country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo')),
    portal_user_id INTEGER REFERENCES users(id),
    payout_method TEXT NOT NULL DEFAULT 'binance_id',
    payout_account TEXT NOT NULL DEFAULT '',
    payout_confirmed_at TIMESTAMP,
    resigned_at TIMESTAMP,
    resign_reason TEXT NOT NULL DEFAULT '',
    resigned_by INTEGER REFERENCES users(id),
    portal_access_until TIMESTAMP,
    id TEXT PRIMARY KEY, number TEXT, full_name TEXT NOT NULL,
    team_id INTEGER REFERENCES users(id), lead_id INTEGER REFERENCES users(id),
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL REFERENCES users(id), created_at TIMESTAMP NOT NULL,
    stage TEXT NOT NULL DEFAULT 'confirmed',
    recruiter_id INTEGER REFERENCES users(id), invite_link_id TEXT REFERENCES staff_invite_links(id),
    training_number TEXT, phone_hash TEXT, identity_hash TEXT, contact_phone TEXT DEFAULT '',
    source TEXT, notes TEXT, updated_at TIMESTAMP, training_issued_at TIMESTAMP,
    confirmed_at TIMESTAMP, rejected_at TIMESTAMP, reject_reason TEXT,
    email TEXT DEFAULT '',
    first_names TEXT DEFAULT '',
    last_names TEXT DEFAULT '',
    residence_state TEXT DEFAULT '',
    power_backup TEXT DEFAULT '',
    power_backup_other TEXT DEFAULT '',
    age INTEGER CONSTRAINT staff_age CHECK(age BETWEEN 18 AND 80),
    avail_9_to_6 INTEGER CONSTRAINT staff_avail_9_to_6 CHECK(avail_9_to_6 IN (0,1)),
    has_stable_internet INTEGER CONSTRAINT staff_has_stable_internet CHECK(has_stable_internet IN (0,1)),
    has_android INTEGER CONSTRAINT staff_has_android CHECK(has_android IN (0,1)),
    has_computer INTEGER CONSTRAINT staff_has_computer CHECK(has_computer IN (0,1)),
    CONSTRAINT staff_stage CHECK(stage IN ('hr_review','training_review','in_training','lead_review','final_review','confirmed','rejected')),
    CONSTRAINT staff_confirmed CHECK(stage<>'confirmed' OR (number IS NOT NULL AND team_id IS NOT NULL)),
    CONSTRAINT staff_disabled CHECK(stage='confirmed' OR enabled=0),
    CONSTRAINT staff_trained CHECK(stage NOT IN ('in_training','lead_review','final_review') OR training_number IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_number ON staff_profiles(number) WHERE number IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS staff_training ON staff_profiles(training_number) WHERE training_number IS NOT NULL;
CREATE INDEX IF NOT EXISTS staff_recruiter ON staff_profiles(recruiter_id);
CREATE INDEX IF NOT EXISTS staff_phone ON staff_profiles(phone_hash);
CREATE INDEX IF NOT EXISTS staff_identity ON staff_profiles(identity_hash);
CREATE TABLE IF NOT EXISTS staff_review_log (
    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES staff_profiles(id), from_stage TEXT,
    to_stage TEXT NOT NULL, action TEXT NOT NULL, actor INTEGER REFERENCES users(id), note TEXT,
    target_team_id INTEGER REFERENCES users(id), target_lead_id INTEGER REFERENCES users(id),
    issued_number TEXT, occurred_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_reviews ON staff_review_log(profile_id,occurred_at);
CREATE TABLE IF NOT EXISTS staff_blacklist (
    id TEXT PRIMARY KEY, phone_hash TEXT, identity_hash TEXT, full_name TEXT,
    source_profile_id TEXT REFERENCES staff_profiles(id), reason TEXT NOT NULL CHECK(length(trim(reason))>0),
    created_by INTEGER NOT NULL REFERENCES users(id), created_at TIMESTAMP NOT NULL,
    lifted_at TIMESTAMP, lifted_by INTEGER REFERENCES users(id), lift_reason TEXT,
    CHECK(phone_hash IS NOT NULL OR identity_hash IS NOT NULL),
    CHECK(lifted_at IS NULL OR (lifted_by IS NOT NULL AND lift_reason IS NOT NULL AND length(trim(lift_reason))>0))
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_block_phone ON staff_blacklist(phone_hash) WHERE phone_hash IS NOT NULL AND lifted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS staff_block_identity ON staff_blacklist(identity_hash) WHERE identity_hash IS NOT NULL AND lifted_at IS NULL;
CREATE TABLE IF NOT EXISTS staff_attachments (
    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    field TEXT NOT NULL CHECK(field IN ('resume','portrait','front','back')),
    storage TEXT NOT NULL CHECK(storage='oss'), object_key TEXT NOT NULL UNIQUE,
    mime TEXT NOT NULL, size_bytes BIGINT NOT NULL, sha256 TEXT NOT NULL, version TEXT NOT NULL,
    uploaded_by INTEGER REFERENCES users(id), uploaded_at TIMESTAMP NOT NULL,
    deleted_at TIMESTAMP, deleted_by INTEGER REFERENCES users(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_current_attachment ON staff_attachments(profile_id,field) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS staff_roster ON staff_profiles(team_id,lead_id);
CREATE TABLE IF NOT EXISTS staff_bindings (
    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    account_id INTEGER NOT NULL REFERENCES users(id), slot INTEGER NOT NULL CHECK(slot IN (1,2)),
    bound_by INTEGER NOT NULL REFERENCES users(id), started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP, ended_by INTEGER REFERENCES users(id), end_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_account ON staff_bindings(account_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS staff_slot ON staff_bindings(profile_id,slot) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS staff_bind_requests (
    id TEXT PRIMARY KEY NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    account_id INTEGER NOT NULL REFERENCES users(id),
    requested_by INTEGER NOT NULL REFERENCES users(id),
    requested_at TIMESTAMP NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    decision TEXT CHECK(decision IN ('approve','reject','expired','canceled')),
    decided_by INTEGER REFERENCES users(id),
    decided_at TIMESTAMP,
    CHECK ((decision IS NULL AND decided_by IS NULL AND decided_at IS NULL)
        OR (decision IS NOT NULL AND decided_at IS NOT NULL AND (decision<>'expired' OR decided_by IS NULL)))
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_bind_req_profile ON staff_bind_requests(profile_id) WHERE decision IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS staff_bind_req_account ON staff_bind_requests(account_id) WHERE decision IS NULL;
CREATE INDEX IF NOT EXISTS staff_bind_req_team_pending ON staff_bind_requests(team_id, expires_at) WHERE decision IS NULL;
CREATE TABLE IF NOT EXISTS staff_requests (
    id TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERENCES staff_bindings(id),
    requested_by INTEGER NOT NULL REFERENCES users(id), requested_at TIMESTAMP NOT NULL,
    decision TEXT CHECK(decision IN ('approve','reject','closed')),
    decided_by INTEGER REFERENCES users(id), decided_at TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_pending ON staff_requests(binding_id) WHERE decision IS NULL;
CREATE TABLE IF NOT EXISTS staff_documents (
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    field TEXT NOT NULL CHECK(field IN ('identity','portrait','front','back')),
    ciphertext TEXT NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY(profile_id,field)
);
CREATE TABLE IF NOT EXISTS staff_document_log (
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id), actor INTEGER NOT NULL REFERENCES users(id),
    operation TEXT NOT NULL, field TEXT NOT NULL, occurred_at TIMESTAMP NOT NULL
);
INSERT INTO module_migrations(module,version) VALUES ('staff',1) ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version) VALUES ('staff',2) ON CONFLICT(module,version) DO NOTHING;
CREATE UNIQUE INDEX IF NOT EXISTS staff_portal_user ON staff_profiles(portal_user_id) WHERE portal_user_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS staff_profile_corrections (
    id TEXT PRIMARY KEY NOT NULL, profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    team_id INTEGER NOT NULL REFERENCES users(id), requested_by INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK(status IN ('open','submitted','resolved','canceled','superseded')),
    fields_json TEXT NOT NULL, reason TEXT NOT NULL CHECK(length(trim(reason))>0),
    created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL,
    closed_at TIMESTAMP, closed_by INTEGER REFERENCES users(id), due_date_ve TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_correction_one_active ON staff_profile_corrections(profile_id) WHERE status IN ('open','submitted');
CREATE INDEX IF NOT EXISTS staff_correction_team ON staff_profile_corrections(team_id,status,created_at DESC);
CREATE TABLE IF NOT EXISTS staff_profile_change_requests (
    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    team_id INTEGER NOT NULL REFERENCES users(id), requested_by INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','canceled')),
    changes_json TEXT NOT NULL, previous_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    reviewed_by INTEGER REFERENCES users(id), review_note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL, reviewed_at TIMESTAMP,
    photo_object_key TEXT, photo_mime TEXT, photo_size_bytes BIGINT, photo_sha256 TEXT, photo_captured_at TIMESTAMP,
    request_kind TEXT NOT NULL DEFAULT 'self_change' CONSTRAINT staff_change_request_kind CHECK(request_kind IN ('self_change','first_complete','correction')),
    correction_id TEXT REFERENCES staff_profile_corrections(id),
    identity_ciphertext TEXT,
    identity_hash TEXT,
    previous_meta_json TEXT NOT NULL DEFAULT '{}',
    provisional_until_ve TEXT
);
CREATE TABLE IF NOT EXISTS staff_change_attachments (
    id TEXT PRIMARY KEY NOT NULL, request_id TEXT NOT NULL REFERENCES staff_profile_change_requests(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    field TEXT NOT NULL CHECK(field IN ('front','portrait','resume')),
    storage TEXT NOT NULL CHECK(storage='oss'), object_key TEXT NOT NULL UNIQUE,
    mime TEXT NOT NULL, size_bytes BIGINT NOT NULL, sha256 TEXT NOT NULL, version TEXT NOT NULL,
    uploaded_by INTEGER NOT NULL REFERENCES users(id), uploaded_at TIMESTAMP NOT NULL,
    promoted_at TIMESTAMP, deleted_at TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_change_attachment_field ON staff_change_attachments(request_id,field);
CREATE INDEX IF NOT EXISTS staff_change_attachment_profile ON staff_change_attachments(profile_id,uploaded_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS staff_change_one_pending ON staff_profile_change_requests(profile_id) WHERE status='pending';
CREATE INDEX IF NOT EXISTS staff_change_queue ON staff_profile_change_requests(team_id,status,created_at DESC);
INSERT INTO module_migrations(module,version) VALUES ('staff',3) ON CONFLICT(module,version) DO NOTHING;
CREATE TABLE IF NOT EXISTS staff_handover_log (
    id TEXT PRIMARY KEY NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id),
    lead_id INTEGER REFERENCES users(id),
    work_date_ve TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK(event_type IN ('same_day_assign','morning_unbind','no_checkin_unbind','approved_unbind','schedule_unbind')),
    account_id INTEGER NOT NULL REFERENCES users(id),
    from_profile_id TEXT REFERENCES staff_profiles(id),
    to_profile_id TEXT REFERENCES staff_profiles(id),
    actor_id INTEGER REFERENCES users(id),
    checked_in INTEGER CHECK(checked_in IN (0,1)),
    password_rotated INTEGER NOT NULL DEFAULT 0 CHECK(password_rotated IN (0,1)),
    note TEXT NOT NULL DEFAULT '',
    occurred_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_handover_team_day ON staff_handover_log(team_id,work_date_ve,occurred_at);
INSERT INTO module_migrations(module,version) VALUES ('staff',4) ON CONFLICT(module,version) DO NOTHING;
CREATE TABLE IF NOT EXISTS staff_capture_tokens (
    id TEXT PRIMARY KEY NOT NULL, token_hash TEXT NOT NULL UNIQUE,
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id), team_id INTEGER NOT NULL REFERENCES users(id),
    created_by INTEGER NOT NULL REFERENCES users(id), purpose TEXT NOT NULL CHECK(purpose IN ('payout_photo','portrait','front')),
    expires_at TIMESTAMP NOT NULL, used_at TIMESTAMP, object_key TEXT UNIQUE, mime TEXT,
    size_bytes BIGINT, sha256 TEXT, captured_at TIMESTAMP, created_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_capture_profile ON staff_capture_tokens(profile_id,created_at DESC);
INSERT INTO module_migrations(module,version) VALUES ('staff',5) ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version) VALUES ('staff',6) ON CONFLICT(module,version) DO NOTHING;
CREATE TABLE IF NOT EXISTS staff_duty_schedules (
    team_id INTEGER NOT NULL REFERENCES users(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL CHECK(work_date_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
    status TEXT NOT NULL CHECK(status IN ('duty','off','absent')),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY(team_id,profile_id,work_date_ve)
);
CREATE INDEX IF NOT EXISTS staff_duty_team_day ON staff_duty_schedules(team_id,work_date_ve);
CREATE TABLE IF NOT EXISTS staff_duty_change_requests (
    id TEXT PRIMARY KEY NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    lead_id INTEGER NOT NULL REFERENCES users(id),
    work_date_ve TEXT NOT NULL CHECK(work_date_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
    previous_status TEXT CHECK(previous_status IN ('duty','off','absent')),
    requested_status TEXT NOT NULL CHECK(requested_status IN ('duty','off','absent')),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 500),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected','canceled')),
    requested_by INTEGER NOT NULL REFERENCES users(id),
    requested_at TIMESTAMP NOT NULL,
    reviewed_by INTEGER REFERENCES users(id),
    reviewed_at TIMESTAMP,
    review_note TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_duty_one_pending ON staff_duty_change_requests(profile_id,work_date_ve) WHERE status='pending';
CREATE INDEX IF NOT EXISTS staff_duty_req_team ON staff_duty_change_requests(team_id,status,requested_at DESC);
INSERT INTO module_migrations(module,version) VALUES ('staff',7) ON CONFLICT(module,version) DO NOTHING;
CREATE TABLE IF NOT EXISTS staff_apply_capture_tokens (
    id TEXT PRIMARY KEY NOT NULL, token_hash TEXT NOT NULL UNIQUE, viewer_hash TEXT NOT NULL UNIQUE,
    invite_link_id TEXT NOT NULL REFERENCES staff_invite_links(id),
    purpose TEXT NOT NULL CHECK(purpose IN ('portrait','front')),
    expires_at TIMESTAMP NOT NULL, used_at TIMESTAMP, object_key TEXT UNIQUE, mime TEXT,
    size_bytes BIGINT, sha256 TEXT, version TEXT, captured_at TIMESTAMP, created_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_apply_capture_link ON staff_apply_capture_tokens(invite_link_id,created_at DESC);
INSERT INTO module_migrations(module,version) VALUES ('staff',8) ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version) VALUES ('staff',9) ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version) VALUES ('staff',10) ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version) VALUES ('staff',11) ON CONFLICT(module,version) DO NOTHING;
-- END SHARED SCHEMA
-- PG INVARIANTS
DO $$
DECLARE r record; cname text;
BEGIN
 FOR r IN SELECT * FROM (VALUES ('staff_duty_schedules','status'),
   ('staff_duty_change_requests','previous_status'),('staff_duty_change_requests','requested_status')) AS fields(tab,col)
 LOOP
   cname := r.tab || '_' || r.col || '_check';
   IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=to_regclass(r.tab) AND conname=cname
      AND convalidated AND pg_get_expr(conbin,conrelid)=format(
        $expr$(%I = ANY (ARRAY['duty'::text, 'off'::text, 'absent'::text]))$expr$,r.col)) THEN
     EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I, ADD CONSTRAINT %I CHECK(%I IN (''duty'',''off'',''absent''))',
                    r.tab,cname,cname,r.col);
   END IF;
 END LOOP;
END $$;
ALTER TABLE staff_profiles
    ADD COLUMN IF NOT EXISTS id_recheck_due_ve TEXT CONSTRAINT staff_recheck_date CHECK(id_recheck_due_ve IS NULL OR id_recheck_due_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
    ADD COLUMN IF NOT EXISTS id_recheck_note TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS id_recheck_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS id_recheck_set_at TIMESTAMP;
CREATE INDEX IF NOT EXISTS staff_recheck_due ON staff_profiles(id_recheck_due_ve,team_id) WHERE id_recheck_due_ve IS NOT NULL;
ALTER TABLE staff_profile_corrections ADD COLUMN IF NOT EXISTS due_date_ve TEXT;
ALTER TABLE staff_profile_change_requests ADD COLUMN IF NOT EXISTS provisional_until_ve TEXT;
ALTER TABLE staff_capture_tokens DROP CONSTRAINT IF EXISTS staff_capture_tokens_purpose_check,
    ADD CONSTRAINT staff_capture_tokens_purpose_check CHECK(purpose IN ('payout_photo','portrait','front'));
ALTER TABLE staff_profile_change_requests
    ADD COLUMN IF NOT EXISTS photo_object_key TEXT,
    ADD COLUMN IF NOT EXISTS photo_mime TEXT,
    ADD COLUMN IF NOT EXISTS photo_size_bytes BIGINT,
    ADD COLUMN IF NOT EXISTS photo_sha256 TEXT,
    ADD COLUMN IF NOT EXISTS photo_captured_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS request_kind TEXT NOT NULL DEFAULT 'self_change',
    ADD COLUMN IF NOT EXISTS correction_id TEXT REFERENCES staff_profile_corrections(id),
    ADD COLUMN IF NOT EXISTS identity_ciphertext TEXT,
    ADD COLUMN IF NOT EXISTS identity_hash TEXT,
    ADD COLUMN IF NOT EXISTS previous_meta_json TEXT NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS staff_change_identity_pending ON staff_profile_change_requests(identity_hash) WHERE status='pending' AND identity_hash IS NOT NULL;
DO $constraints$
BEGIN
    IF EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_handover_log'::regclass
               AND conname='staff_handover_log_event_type_check'
               AND pg_get_constraintdef(oid) NOT LIKE '%schedule_unbind%') THEN
        ALTER TABLE staff_handover_log DROP CONSTRAINT staff_handover_log_event_type_check,
            ADD CHECK(event_type IN ('same_day_assign','morning_unbind','no_checkin_unbind','approved_unbind','schedule_unbind'));
    END IF;
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_profile_change_requests'::regclass AND conname='staff_change_request_kind') THEN
        ALTER TABLE staff_profile_change_requests ADD CONSTRAINT staff_change_request_kind CHECK(request_kind IN ('self_change','first_complete','correction'));
    END IF;
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_lead_codes'::regclass AND conname='staff_code_chars') THEN
        ALTER TABLE staff_lead_codes ADD CONSTRAINT staff_code_chars CHECK(code ~ '^[A-Z0-9]{1,8}$');
    END IF;
END $constraints$;
CREATE OR REPLACE FUNCTION staff_keep_owner() RETURNS trigger LANGUAGE plpgsql AS $owner$
BEGIN
    IF OLD.recruiter_id IS DISTINCT FROM NEW.recruiter_id OR OLD.invite_link_id IS DISTINCT FROM NEW.invite_link_id THEN
        RAISE EXCEPTION 'Immutable recruitment attribution';
    END IF;
    RETURN NEW;
END $owner$;
CREATE OR REPLACE TRIGGER staff_keep_owner BEFORE UPDATE ON staff_profiles
FOR EACH ROW EXECUTE FUNCTION staff_keep_owner();
-- END PG INVARIANTS
REVOKE ALL ON staff_profile_corrections, staff_change_attachments FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_profile_corrections, staff_change_attachments TO sms_runtime;
REVOKE ALL ON staff_apply_capture_tokens FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_apply_capture_tokens TO sms_runtime;
REVOKE ALL ON staff_capture_tokens FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_capture_tokens TO sms_runtime;
REVOKE ALL ON staff_profile_change_requests FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_profile_change_requests TO sms_runtime;
GRANT SELECT, INSERT ON staff_review_log TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_invite_links,staff_lead_codes,staff_sequences,staff_blacklist,staff_attachments,staff_apply_rate TO sms_runtime;
GRANT SELECT ON module_migrations TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_documents TO sms_runtime;
GRANT INSERT ON staff_document_log TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_profiles,staff_bindings,staff_requests TO sms_runtime;
REVOKE ALL ON staff_handover_log FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT ON staff_handover_log TO sms_runtime;
REVOKE ALL ON staff_duty_schedules,staff_duty_change_requests FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_duty_schedules,staff_duty_change_requests TO sms_runtime;
REVOKE ALL ON staff_bind_requests FROM PUBLIC,sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_bind_requests TO sms_runtime;
-- BEGIN STAFF CONTRACT
DO $contract$
DECLARE problem text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.module_migrations WHERE module='staff' AND version=11)
       OR EXISTS (SELECT 1 FROM public.module_migrations WHERE module='staff' AND version>11) THEN
        RAISE EXCEPTION 'Unexpected staff migration version';
    END IF;
    IF (SELECT array_agg(attname::text||':'||format_type(atttypid,atttypmod)||
            CASE WHEN attnotnull THEN '!' ELSE '' END ORDER BY attnum)
          FROM pg_attribute WHERE attrelid='public.staff_apply_capture_tokens'::regclass
          AND attnum>0 AND NOT attisdropped) IS DISTINCT FROM ARRAY[
          'id:text!','token_hash:text!','viewer_hash:text!','invite_link_id:text!','purpose:text!',
          'expires_at:timestamp without time zone!','used_at:timestamp without time zone',
          'object_key:text','mime:text','size_bytes:bigint','sha256:text','version:text',
          'captured_at:timestamp without time zone','created_at:timestamp without time zone!']
       OR EXISTS (SELECT FROM unnest(ARRAY['PRIMARY KEY (id)','UNIQUE (token_hash)','UNIQUE (viewer_hash)',
           'UNIQUE (object_key)','FOREIGN KEY (invite_link_id) REFERENCES staff_invite_links(id)',
           'CHECK ((purpose = ANY (ARRAY[''portrait''::text, ''front''::text])))']) def
           WHERE NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.staff_apply_capture_tokens'::regclass
             AND convalidated AND pg_get_constraintdef(oid)=def))
       OR NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('public.staff_apply_capture_link')
           AND indrelid='public.staff_apply_capture_tokens'::regclass AND indisvalid AND indisready AND NOT indisunique
           AND indpred IS NULL AND indnatts=2 AND pg_get_indexdef(indexrelid) LIKE '% (invite_link_id, created_at DESC)')
       OR has_any_column_privilege('sms_runtime','public.staff_apply_capture_tokens','REFERENCES') THEN
        RAISE EXCEPTION 'Invalid public capture contract';
    END IF;
    IF (SELECT array_agg(attname::text||':'||format_type(atttypid,atttypmod)||
            CASE WHEN attnotnull THEN '!' ELSE '' END ORDER BY attnum)
          FROM pg_attribute WHERE attrelid='public.staff_capture_tokens'::regclass
          AND attnum>0 AND NOT attisdropped) IS DISTINCT FROM ARRAY[
          'id:text!','token_hash:text!','profile_id:text!','team_id:integer!','created_by:integer!',
          'purpose:text!','expires_at:timestamp without time zone!','used_at:timestamp without time zone',
          'object_key:text','mime:text','size_bytes:bigint','sha256:text','captured_at:timestamp without time zone',
          'created_at:timestamp without time zone!']
       OR EXISTS (SELECT FROM unnest(ARRAY['PRIMARY KEY (id)','UNIQUE (token_hash)','UNIQUE (object_key)',
           'FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)','FOREIGN KEY (team_id) REFERENCES users(id)',
           'FOREIGN KEY (created_by) REFERENCES users(id)','CHECK ((purpose = ANY (ARRAY[''payout_photo''::text, ''portrait''::text, ''front''::text])))']) def
           WHERE NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.staff_capture_tokens'::regclass
             AND convalidated AND pg_get_constraintdef(oid)=def))
       OR NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('public.staff_capture_profile')
           AND indrelid='public.staff_capture_tokens'::regclass AND indisvalid AND indisready AND NOT indisunique
           AND indpred IS NULL AND indnatts=2 AND pg_get_indexdef(indexrelid) LIKE '% (profile_id, created_at DESC)')
       OR EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.staff_profile_change_requests'::regclass
           AND attname IN ('photo_object_key','photo_mime','photo_size_bytes','photo_sha256','photo_captured_at')
           AND (attnotnull OR format_type(atttypid,atttypmod)<>CASE attname WHEN 'photo_size_bytes' THEN 'bigint'
                WHEN 'photo_captured_at' THEN 'timestamp without time zone' ELSE 'text' END))
       OR has_any_column_privilege('sms_runtime','public.staff_capture_tokens','REFERENCES') THEN
        RAISE EXCEPTION 'Invalid payout capture contract';
    END IF;
    IF (SELECT array_agg(attname::text||':'||format_type(atttypid,atttypmod)||
                CASE WHEN attnotnull THEN '!' ELSE '' END ORDER BY attnum)
          FROM pg_attribute WHERE attrelid='public.staff_handover_log'::regclass
          AND attnum>0 AND NOT attisdropped) IS DISTINCT FROM ARRAY[
          'id:text!','team_id:integer!','lead_id:integer','work_date_ve:text!','event_type:text!',
          'account_id:integer!','from_profile_id:text','to_profile_id:text','actor_id:integer',
          'checked_in:integer','password_rotated:integer!','note:text!','occurred_at:timestamp without time zone!']
       OR EXISTS (SELECT FROM unnest(ARRAY[
           'PRIMARY KEY (id)','FOREIGN KEY (team_id) REFERENCES users(id)',
           'FOREIGN KEY (lead_id) REFERENCES users(id)','FOREIGN KEY (account_id) REFERENCES users(id)',
           'FOREIGN KEY (actor_id) REFERENCES users(id)',
           'FOREIGN KEY (from_profile_id) REFERENCES staff_profiles(id)',
           'FOREIGN KEY (to_profile_id) REFERENCES staff_profiles(id)',
           'CHECK ((checked_in = ANY (ARRAY[0, 1])))',
           'CHECK ((password_rotated = ANY (ARRAY[0, 1])))',
           'CHECK ((event_type = ANY (ARRAY[''same_day_assign''::text, ''morning_unbind''::text, ''no_checkin_unbind''::text, ''approved_unbind''::text, ''schedule_unbind''::text])))'
           ]) def WHERE NOT EXISTS (SELECT FROM pg_constraint WHERE convalidated
           AND conrelid='public.staff_handover_log'::regclass AND pg_get_constraintdef(oid)=def))
       OR NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('public.staff_handover_team_day')
           AND indrelid='public.staff_handover_log'::regclass AND indisvalid AND indisready AND NOT indisunique
           AND indpred IS NULL AND indnatts=3 AND indkey::text='2 4 13' AND indnkeyatts=3)
       OR (SELECT count(*) FROM pg_attrdef WHERE adrelid='public.staff_handover_log'::regclass
           AND ((adnum=11 AND pg_get_expr(adbin,adrelid)='0')
             OR (adnum=12 AND pg_get_expr(adbin,adrelid)='''''::text'))) <> 2
       OR has_any_column_privilege('sms_runtime','public.staff_handover_log','UPDATE,REFERENCES')
       OR has_database_privilege('sms_runtime',current_database(),'CREATE') THEN
        RAISE EXCEPTION 'Invalid append-only staff handover contract';
    END IF;
    IF EXISTS (SELECT FROM (VALUES
        ('staff_duty_team_day','staff_duty_schedules',false,'(team_id, work_date_ve)',''),
        ('staff_duty_req_team','staff_duty_change_requests',false,'(team_id, status, requested_at DESC)',''),
        ('staff_duty_one_pending','staff_duty_change_requests',true,'(profile_id, work_date_ve)','(status = ''pending''::text)'),
        ('staff_correction_one_active','staff_profile_corrections',true,'(profile_id)','(status = ANY (ARRAY[''open''::text, ''submitted''::text]))'),
        ('staff_correction_team','staff_profile_corrections',false,'(team_id, status, created_at DESC)',''),
        ('staff_change_identity_pending','staff_profile_change_requests',false,'(identity_hash)','((status = ''pending''::text) AND (identity_hash IS NOT NULL))'),
        ('staff_change_attachment_field','staff_change_attachments',true,'(request_id, field)',''),
        ('staff_change_attachment_profile','staff_change_attachments',false,'(profile_id, uploaded_at DESC)','')
    ) e(idx,rel,uniq,keys,pred) WHERE NOT EXISTS (
        SELECT FROM pg_index WHERE indexrelid=to_regclass('public.'||idx) AND indrelid=to_regclass('public.'||rel)
        AND indisvalid AND indisready AND indisunique=uniq AND indimmediate
        AND split_part(pg_get_indexdef(indexrelid),' WHERE ',1) LIKE '%'||keys
        AND coalesce(pg_get_expr(indpred,indrelid),'')=pred))
    OR EXISTS (SELECT FROM (VALUES
        ('staff_profile_change_requests','FOREIGN KEY (correction_id) REFERENCES staff_profile_corrections(id)'),
        ('staff_profile_change_requests','CHECK ((request_kind = ANY (ARRAY[''self_change''::text, ''first_complete''::text, ''correction''::text])))'),
        ('staff_duty_schedules','CHECK ((work_date_ve ~ ''^[0-9]{4}-[0-9]{2}-[0-9]{2}$''::text))'),
        ('staff_duty_schedules','CHECK ((status = ANY (ARRAY[''duty''::text, ''off''::text, ''absent''::text])))'),
        ('staff_duty_schedules','PRIMARY KEY (team_id, profile_id, work_date_ve)'),
        ('staff_duty_schedules','FOREIGN KEY (team_id) REFERENCES users(id)'),
        ('staff_duty_schedules','FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)'),
        ('staff_duty_schedules','FOREIGN KEY (updated_by) REFERENCES users(id)'),
        ('staff_duty_change_requests','CHECK ((work_date_ve ~ ''^[0-9]{4}-[0-9]{2}-[0-9]{2}$''::text))'),
        ('staff_duty_change_requests','CHECK ((previous_status = ANY (ARRAY[''duty''::text, ''off''::text, ''absent''::text])))'),
        ('staff_duty_change_requests','CHECK ((requested_status = ANY (ARRAY[''duty''::text, ''off''::text, ''absent''::text])))'),
        ('staff_duty_change_requests','CHECK (((length(TRIM(BOTH FROM reason)) >= 1) AND (length(TRIM(BOTH FROM reason)) <= 500)))'),
        ('staff_duty_change_requests','CHECK ((status = ANY (ARRAY[''pending''::text, ''approved''::text, ''rejected''::text, ''canceled''::text])))'),
        ('staff_duty_change_requests','PRIMARY KEY (id)'),
        ('staff_duty_change_requests','FOREIGN KEY (team_id) REFERENCES users(id)'),
        ('staff_duty_change_requests','FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)'),
        ('staff_duty_change_requests','FOREIGN KEY (lead_id) REFERENCES users(id)'),
        ('staff_duty_change_requests','FOREIGN KEY (requested_by) REFERENCES users(id)'),
        ('staff_duty_change_requests','FOREIGN KEY (reviewed_by) REFERENCES users(id)'),
        ('staff_profile_corrections','PRIMARY KEY (id)'),
        ('staff_profile_corrections','FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)'),
        ('staff_profile_corrections','FOREIGN KEY (team_id) REFERENCES users(id)'),
        ('staff_profile_corrections','FOREIGN KEY (requested_by) REFERENCES users(id)'),
        ('staff_profile_corrections','FOREIGN KEY (closed_by) REFERENCES users(id)'),
        ('staff_profile_corrections','CHECK ((status = ANY (ARRAY[''open''::text, ''submitted''::text, ''resolved''::text, ''canceled''::text, ''superseded''::text])))'),
        ('staff_profile_corrections','CHECK ((length(TRIM(BOTH FROM reason)) > 0))'),
        ('staff_change_attachments','PRIMARY KEY (id)'),
        ('staff_change_attachments','UNIQUE (object_key)'),
        ('staff_change_attachments','CHECK ((storage = ''oss''::text))'),
        ('staff_change_attachments','CHECK ((field = ANY (ARRAY[''front''::text, ''portrait''::text, ''resume''::text])))'),
        ('staff_change_attachments','FOREIGN KEY (request_id) REFERENCES staff_profile_change_requests(id)'),
        ('staff_change_attachments','FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)'),
        ('staff_change_attachments','FOREIGN KEY (uploaded_by) REFERENCES users(id)')
    ) e(rel,def) WHERE NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=to_regclass('public.'||rel)
        AND convalidated AND pg_get_constraintdef(oid)=def))
    OR EXISTS (SELECT FROM pg_attribute WHERE attnum>0 AND NOT attisdropped AND (
        attrelid IN ('public.staff_duty_schedules'::regclass,'public.staff_duty_change_requests'::regclass,
                     'public.staff_profile_corrections'::regclass,'public.staff_change_attachments'::regclass)
        OR (attrelid='public.staff_profile_change_requests'::regclass AND attname IN
        ('request_kind','correction_id','identity_ciphertext','identity_hash','previous_meta_json','provisional_until_ve')))
        AND (attnotnull<>(attname NOT IN ('previous_status','reviewed_by','reviewed_at','closed_at','closed_by','due_date_ve','provisional_until_ve','deleted_at','promoted_at','correction_id','identity_ciphertext','identity_hash'))
        OR format_type(atttypid,atttypmod)<>CASE WHEN attname IN ('team_id','lead_id','updated_by','reviewed_by','requested_by','closed_by','uploaded_by') THEN 'integer'
        WHEN right(attname,3)='_at' THEN 'timestamp without time zone' WHEN attname='size_bytes' THEN 'bigint' ELSE 'text' END))
    OR (SELECT count(*) FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid=d.adrelid AND a.attnum=d.adnum
        WHERE adrelid='public.staff_duty_change_requests'::regclass AND
        ((attname='status' AND pg_get_expr(adbin,adrelid)='''pending''::text')
        OR (attname='review_note' AND pg_get_expr(adbin,adrelid)='''''::text')))<>2
    OR (SELECT count(*) FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid=d.adrelid AND a.attnum=d.adnum
        WHERE adrelid='public.staff_profile_change_requests'::regclass AND
        ((attname='request_kind' AND pg_get_expr(adbin,adrelid)='''self_change''::text')
        OR (attname='previous_meta_json' AND pg_get_expr(adbin,adrelid)='''{}''::text')))<>2 THEN
        RAISE EXCEPTION 'Invalid staff v11 duty or correction contract';
    END IF;
    IF (SELECT count(*) FROM pg_attribute WHERE attrelid='public.staff_profiles'::regclass AND NOT attisdropped
        AND attnotnull=(attname='id_recheck_note') AND
        ((attname IN ('id_recheck_due_ve','id_recheck_note') AND atttypid='text'::regtype)
        OR (attname='id_recheck_by' AND atttypid='integer'::regtype)
        OR (attname='id_recheck_set_at' AND atttypid='timestamp'::regtype)))<>4
       OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.staff_profiles'::regclass AND convalidated
        AND pg_get_constraintdef(oid)='FOREIGN KEY (id_recheck_by) REFERENCES users(id)')
       OR NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('public.staff_recheck_due')
        AND indrelid='public.staff_profiles'::regclass AND indisvalid AND indisready AND indnkeyatts=2
        AND pg_get_indexdef(indexrelid,1,true)='id_recheck_due_ve' AND pg_get_indexdef(indexrelid,2,true)='team_id'
        AND pg_get_expr(indpred,indrelid)='(id_recheck_due_ve IS NOT NULL)')
       OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.staff_profiles'::regclass AND convalidated
        AND conname='staff_recheck_date' AND pg_get_expr(conbin,conrelid)=$date$((id_recheck_due_ve IS NULL) OR (id_recheck_due_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'::text))$date$)
       OR NOT EXISTS (SELECT FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid=d.adrelid AND a.attnum=d.adnum
        WHERE adrelid='public.staff_profiles'::regclass AND attname='id_recheck_note' AND pg_get_expr(adbin,adrelid)='''''::text') THEN
        RAISE EXCEPTION 'Invalid staff recheck contract';
    END IF;
    WITH expected(rel,cols,rights) AS (VALUES
        ('staff_profile_corrections','id profile_id team_id requested_by status fields_json reason created_at updated_at closed_at closed_by due_date_ve','SELECT INSERT UPDATE'),
        ('staff_duty_schedules','team_id profile_id work_date_ve status updated_by updated_at','SELECT INSERT UPDATE'),
        ('staff_duty_change_requests','id team_id profile_id lead_id work_date_ve previous_status requested_status reason status requested_by requested_at reviewed_by reviewed_at review_note','SELECT INSERT UPDATE'),
        ('staff_change_attachments','id request_id profile_id field storage object_key mime size_bytes sha256 version uploaded_by uploaded_at promoted_at deleted_at','SELECT INSERT UPDATE'),
        ('staff_apply_capture_tokens','id token_hash viewer_hash invite_link_id purpose expires_at used_at object_key mime size_bytes sha256 version captured_at created_at','SELECT INSERT UPDATE'),
        ('staff_capture_tokens','id token_hash profile_id team_id created_by purpose expires_at used_at object_key mime size_bytes sha256 captured_at created_at','SELECT INSERT UPDATE'),
        ('staff_handover_log','id team_id lead_id work_date_ve event_type account_id from_profile_id to_profile_id actor_id checked_in password_rotated note occurred_at','SELECT INSERT'),
        ('staff_review_log','id profile_id from_stage to_stage action actor note target_team_id target_lead_id issued_number occurred_at','SELECT INSERT'),
        ('staff_apply_rate','bucket window_id hits','SELECT INSERT UPDATE'),
        ('staff_invite_links','id country token_hash recruiter_id label source max_uses used_count expires_at revoked_at created_at','SELECT INSERT UPDATE'),
        ('staff_profile_change_requests','id profile_id team_id requested_by status changes_json previous_json note reviewed_by review_note created_at reviewed_at photo_object_key photo_mime photo_size_bytes photo_sha256 photo_captured_at request_kind correction_id identity_ciphertext identity_hash previous_meta_json provisional_until_ve','SELECT INSERT UPDATE'),
        ('staff_lead_codes','lead_id country code next_seq updated_by updated_at','SELECT INSERT UPDATE'),
        ('staff_sequences','seq_key next_val','SELECT INSERT UPDATE'),
        ('staff_blacklist','id phone_hash identity_hash full_name source_profile_id reason created_by created_at lifted_at lifted_by lift_reason','SELECT INSERT UPDATE'),
        ('staff_attachments','id profile_id field storage object_key mime size_bytes sha256 version uploaded_by uploaded_at deleted_at deleted_by','SELECT INSERT UPDATE'),
        ('staff_profiles','id country portal_user_id payout_method payout_account payout_confirmed_at resigned_at resign_reason resigned_by portal_access_until number full_name team_id lead_id enabled revision created_by created_at stage recruiter_id invite_link_id training_number phone_hash identity_hash contact_phone source notes updated_at training_issued_at confirmed_at rejected_at reject_reason email first_names last_names residence_state power_backup power_backup_other age avail_9_to_6 has_stable_internet has_android has_computer id_recheck_due_ve id_recheck_note id_recheck_by id_recheck_set_at','SELECT INSERT UPDATE'),
        ('staff_bindings','id profile_id account_id slot bound_by started_at ended_at ended_by end_reason','SELECT INSERT UPDATE'),
        ('staff_bind_requests','id team_id profile_id account_id requested_by requested_at expires_at decision decided_by decided_at','SELECT INSERT UPDATE'),
        ('staff_requests','id binding_id requested_by requested_at decision decided_by decided_at','SELECT INSERT UPDATE'),
        ('staff_documents','profile_id field ciphertext version','SELECT INSERT UPDATE'),
        ('staff_document_log','profile_id actor operation field occurred_at','INSERT'),
        ('module_migrations','module version applied_at','SELECT')
    )
    SELECT rel INTO problem FROM expected e
    WHERE NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.oid=to_regclass('public.'||rel)
                      AND c.relkind='r' AND NOT c.relrowsecurity)
       OR has_any_column_privilege('sms_runtime',to_regclass('public.'||rel),'REFERENCES')
       OR EXISTS (SELECT FROM unnest(string_to_array(cols,' ')) col
                  WHERE NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid=to_regclass('public.'||rel)
                      AND a.attname=col AND a.attnum>0 AND NOT a.attisdropped))
       OR EXISTS (SELECT FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) priv
                  WHERE has_table_privilege('sms_runtime',to_regclass('public.'||rel),priv)
                        IS DISTINCT FROM (priv=ANY(string_to_array(rights,' ')))
                     OR has_table_privilege('sms_runtime',to_regclass('public.'||rel),priv||' WITH GRANT OPTION'))
    LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION 'Staff table or runtime privilege mismatch: %',problem; END IF;

    IF has_schema_privilege('sms_runtime','public','CREATE') OR NOT EXISTS (
        SELECT FROM pg_attribute WHERE attrelid='public.users'::regclass AND attname='must_change_password' AND attnotnull AND NOT attisdropped)
       OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.staff_lead_codes'::regclass AND contype='p'
           AND pg_get_constraintdef(oid)='PRIMARY KEY (lead_id, country)') THEN
        RAISE EXCEPTION 'Invalid staff v11 runtime or portal contract';
    END IF;
    IF (SELECT count(*) FROM pg_constraint WHERE conrelid='public.staff_profiles'::regclass
        AND convalidated AND contype='c' AND conname IN ('staff_stage','staff_confirmed','staff_disabled','staff_trained',
            'staff_age','staff_avail_9_to_6','staff_has_stable_internet','staff_has_android','staff_has_computer')) <> 9
       OR EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.staff_profiles'::regclass
                  AND attname IN ('team_id','number') AND attnotnull)
       OR EXISTS (SELECT FROM unnest(ARRAY['staff_phone','staff_identity','staff_recruiter','staff_reviews','staff_change_queue']) idx
           WHERE NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('public.'||idx)
                             AND indisvalid AND NOT indisunique)) THEN
        RAISE EXCEPTION 'Invalid onboarding constraints or indexes';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='public.staff_profiles'::regclass
                   AND tgname='staff_keep_owner' AND tgenabled IN ('O','A'))
       OR EXISTS (SELECT FROM pg_index i JOIN pg_attribute a ON a.attrelid=i.indrelid
                  AND a.attnum=ANY(i.indkey) WHERE i.indrelid='public.staff_profiles'::regclass
                  AND i.indisunique AND a.attname IN ('phone_hash','identity_hash')) THEN
        RAISE EXCEPTION 'Invalid recruiter or rehire contract';
    END IF;
    WITH expected(rel,keys,pred) AS (VALUES
        ('staff_profiles',ARRAY['portal_user_id'],'(portal_user_id IS NOT NULL)'),
        ('staff_profile_change_requests',ARRAY['profile_id'],'(status = ''pending''::text)'),
        ('staff_profiles',ARRAY['number'],'(number IS NOT NULL)'),
        ('staff_profiles',ARRAY['training_number'],'(training_number IS NOT NULL)'),
        ('staff_invite_links',ARRAY['token_hash'],''),
        ('staff_lead_codes',ARRAY['code'],''),
        ('staff_attachments',ARRAY['object_key'],''),
        ('staff_attachments',ARRAY['profile_id','field'],'(deleted_at IS NULL)'),
        ('staff_blacklist',ARRAY['phone_hash'],'((phone_hash IS NOT NULL) AND (lifted_at IS NULL))'),
        ('staff_blacklist',ARRAY['identity_hash'],'((identity_hash IS NOT NULL) AND (lifted_at IS NULL))'),
        ('staff_profiles',ARRAY['id'],''),
        ('staff_bindings',ARRAY['id'],''),
        ('staff_bindings',ARRAY['account_id'],'(ended_at IS NULL)'),
        ('staff_bindings',ARRAY['profile_id','slot'],'(ended_at IS NULL)'),
        ('staff_bind_requests',ARRAY['id'],''),
        ('staff_bind_requests',ARRAY['profile_id'],'(decision IS NULL)'),
        ('staff_bind_requests',ARRAY['account_id'],'(decision IS NULL)'),
        ('staff_requests',ARRAY['id'],''),
        ('staff_requests',ARRAY['binding_id'],'(decision IS NULL)'),
        ('staff_documents',ARRAY['profile_id','field'],'')
    )
    SELECT rel INTO problem FROM expected e WHERE NOT EXISTS (
        SELECT FROM pg_index i WHERE i.indrelid=to_regclass('public.'||rel)
          AND i.indisunique AND i.indisvalid AND i.indisready AND i.indimmediate
          AND coalesce(pg_get_expr(i.indpred,i.indrelid),'')=pred
          AND ARRAY(SELECT pg_get_indexdef(i.indexrelid,n,true) FROM generate_series(1,i.indnkeyatts) n)=keys
    ) LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION 'Missing staff uniqueness protection: %',problem; END IF;
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.staff_bindings'::regclass
        AND contype='c' AND convalidated AND pg_get_expr(conbin,conrelid)='(slot = ANY (ARRAY[1, 2]))') THEN
        RAISE EXCEPTION 'Missing two account limit';
    END IF;
    IF (SELECT array_agg(attname::text||':'||format_type(atttypid,atttypmod)||
            CASE WHEN attnotnull THEN '!' ELSE '' END ORDER BY attnum)
        FROM pg_attribute WHERE attrelid='public.staff_bind_requests'::regclass AND attnum>0 AND NOT attisdropped)
        IS DISTINCT FROM ARRAY['id:text!','team_id:integer!','profile_id:text!','account_id:integer!','requested_by:integer!',
            'requested_at:timestamp without time zone!','expires_at:timestamp without time zone!','decision:text',
            'decided_by:integer','decided_at:timestamp without time zone']
        OR EXISTS (SELECT FROM (VALUES
            ('staff_bind_req_profile',ARRAY['profile_id'],true),
            ('staff_bind_req_account',ARRAY['account_id'],true),
            ('staff_bind_req_team_pending',ARRAY['team_id','expires_at'],false)
        ) e(idx,cols,uniq) WHERE NOT EXISTS (
            SELECT FROM pg_index i WHERE i.indexrelid=to_regclass('public.'||idx)
            AND i.indrelid='public.staff_bind_requests'::regclass AND i.indisvalid AND i.indisready
            AND i.indisunique=uniq AND i.indimmediate AND pg_get_expr(i.indpred,i.indrelid)='(decision IS NULL)'
            AND ARRAY(SELECT pg_get_indexdef(i.indexrelid,n,true) FROM generate_series(1,i.indnkeyatts) n)=cols))
        OR has_any_column_privilege('sms_runtime','public.staff_bind_requests',
            'REFERENCES,SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION')
    THEN RAISE EXCEPTION 'Invalid staff v11 binding approval contract'; END IF;
END $contract$;
-- END STAFF CONTRACT
COMMIT;
