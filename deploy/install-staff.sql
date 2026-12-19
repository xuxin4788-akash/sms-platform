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
CREATE TABLE IF NOT EXISTS staff_profiles (
    id TEXT PRIMARY KEY, number TEXT NOT NULL UNIQUE, full_name TEXT NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id), lead_id INTEGER REFERENCES users(id),
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL REFERENCES users(id), created_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_roster ON staff_profiles(team_id,lead_id);
CREATE TABLE IF NOT EXISTS staff_bindings (
    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    account_id INTEGER NOT NULL REFERENCES users(id), slot INTEGER NOT NULL CHECK(slot IN (1,2)),
    bound_by INTEGER NOT NULL REFERENCES users(id), started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP, ended_by INTEGER REFERENCES users(id), end_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_account ON staff_bindings(account_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS staff_slot ON staff_bindings(profile_id,slot) WHERE ended_at IS NULL;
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
-- END SHARED SCHEMA
GRANT SELECT ON module_migrations TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_documents TO sms_runtime;
GRANT INSERT ON staff_document_log TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_profiles,staff_bindings,staff_requests TO sms_runtime;
-- BEGIN STAFF CONTRACT
DO $contract$
DECLARE problem text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.module_migrations WHERE module='staff' AND version=1)
       OR EXISTS (SELECT 1 FROM public.module_migrations WHERE module='staff' AND version>1) THEN
        RAISE EXCEPTION 'Unexpected staff migration version';
    END IF;
    WITH expected(rel,cols,rights) AS (VALUES
        ('staff_profiles','id number full_name team_id lead_id enabled revision created_by created_at','SELECT INSERT UPDATE'),
        ('staff_bindings','id profile_id account_id slot bound_by started_at ended_at ended_by end_reason','SELECT INSERT UPDATE'),
        ('staff_requests','id binding_id requested_by requested_at decision decided_by decided_at','SELECT INSERT UPDATE'),
        ('staff_documents','profile_id field ciphertext version','SELECT INSERT UPDATE'),
        ('staff_document_log','profile_id actor operation field occurred_at','INSERT'),
        ('module_migrations','module version applied_at','SELECT')
    )
    SELECT rel INTO problem FROM expected e
    WHERE NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.oid=to_regclass('public.'||rel)
                      AND c.relkind='r' AND NOT c.relrowsecurity)
       OR EXISTS (SELECT FROM unnest(string_to_array(cols,' ')) col
                  WHERE NOT EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid=to_regclass('public.'||rel)
                      AND a.attname=col AND a.attnum>0 AND NOT a.attisdropped))
       OR EXISTS (SELECT FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) priv
                  WHERE has_table_privilege('sms_runtime',to_regclass('public.'||rel),priv)
                        IS DISTINCT FROM (priv=ANY(string_to_array(rights,' '))))
    LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION 'Staff table or runtime privilege mismatch: %',problem; END IF;

    WITH expected(rel,keys,pred) AS (VALUES
        ('staff_profiles',ARRAY['number'],''),
        ('staff_profiles',ARRAY['id'],''),
        ('staff_bindings',ARRAY['id'],''),
        ('staff_bindings',ARRAY['account_id'],'(ended_at IS NULL)'),
        ('staff_bindings',ARRAY['profile_id','slot'],'(ended_at IS NULL)'),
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
END $contract$;
-- END STAFF CONTRACT
COMMIT;
