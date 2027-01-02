-- Run with psql -X -v ON_ERROR_STOP=1 as owner, after staff v5/v6/v7/v8/v9/v10/v11.
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='5s';
SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_db'));
-- BEGIN CASES
CREATE TABLE IF NOT EXISTS case_clients (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
 code TEXT NOT NULL, name TEXT NOT NULL, country TEXT NOT NULL, currency TEXT NOT NULL,
 is_active BOOLEAN NOT NULL DEFAULT TRUE, created_by INTEGER NOT NULL REFERENCES users(id),
 created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL,
 UNIQUE(team_id,code), UNIQUE(team_id,id)
);
CREATE TABLE IF NOT EXISTS case_stages (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
 code TEXT NOT NULL, name TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
 is_active BOOLEAN NOT NULL DEFAULT TRUE, created_by INTEGER NOT NULL REFERENCES users(id),
 created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL,
 client_id TEXT, UNIQUE(team_id,id),
 CONSTRAINT case_stage_client_fk FOREIGN KEY(team_id,client_id) REFERENCES case_clients(team_id,id)
);
CREATE TABLE IF NOT EXISTS case_account_stages (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id),
 account_id INTEGER NOT NULL REFERENCES users(id), stage_id TEXT NOT NULL,
 started_at TIMESTAMP NOT NULL, ended_at TIMESTAMP, assigned_by INTEGER NOT NULL REFERENCES users(id),
 note TEXT DEFAULT '', created_at TIMESTAMP NOT NULL,
 CHECK(ended_at IS NULL OR ended_at>=started_at),
 FOREIGN KEY(team_id,stage_id) REFERENCES case_stages(team_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_live_account_stage ON case_account_stages(team_id,account_id) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS case_account_stage_hist ON case_account_stages(team_id,account_id,started_at);
CREATE TABLE IF NOT EXISTS case_rule_versions (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES users(id), client_id TEXT,
 kind TEXT NOT NULL CHECK(kind IN ('import_mapping','priority_scoring','bonus_tiers')),
 version INTEGER NOT NULL CHECK(version>0), name TEXT NOT NULL, spec_json TEXT NOT NULL,
 effective_from TEXT CONSTRAINT case_rule_effective_from_fmt
   CHECK(effective_from IS NULL OR effective_from ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
   CONSTRAINT case_rule_bonus_effective CHECK(kind <> 'bonus_tiers' OR effective_from IS NOT NULL),
 is_active BOOLEAN NOT NULL DEFAULT FALSE, created_by INTEGER NOT NULL REFERENCES users(id),
 created_at TIMESTAMP NOT NULL, UNIQUE(team_id,client_id,kind,version), UNIQUE(team_id,id),
 FOREIGN KEY(team_id,client_id) REFERENCES case_clients(team_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_general_version ON case_rule_versions(team_id,kind,version) WHERE client_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS case_live_rule ON case_rule_versions(team_id,coalesce(client_id,''),kind) WHERE is_active AND kind<>'bonus_tiers';
CREATE TABLE IF NOT EXISTS case_import_batches (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL, client_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('assignment','repayment','daily_summary')), rule_version_id TEXT NOT NULL,
 filename TEXT NOT NULL, file_sha256 TEXT NOT NULL, business_date TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('committed','voided')),
 total_rows INTEGER NOT NULL, valid_rows INTEGER NOT NULL, duplicate_rows INTEGER NOT NULL,
 error_rows INTEGER NOT NULL, unmatched_rows INTEGER NOT NULL, total_amount_micros BIGINT NOT NULL,
 created_by INTEGER NOT NULL REFERENCES users(id), created_at TIMESTAMP NOT NULL,
 voided_by INTEGER REFERENCES users(id), voided_at TIMESTAMP, void_reason TEXT,
 FOREIGN KEY(team_id,client_id) REFERENCES case_clients(team_id,id),
 FOREIGN KEY(team_id,rule_version_id) REFERENCES case_rule_versions(team_id,id),
 UNIQUE(team_id,id), UNIQUE(team_id,client_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_live_file ON case_import_batches(team_id,client_id,kind,file_sha256) WHERE status='committed';
CREATE INDEX IF NOT EXISTS case_history ON case_import_batches(team_id,created_at);
CREATE TABLE IF NOT EXISTS case_assignments (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL, client_id TEXT NOT NULL, batch_id TEXT NOT NULL,
 external_case_id TEXT NOT NULL, debtor_name TEXT, phone_tail TEXT, identity_hash TEXT,
 dpd INTEGER, bucket TEXT, principal_micros BIGINT, total_due_micros BIGINT,
 currency TEXT NOT NULL, assigned_date TEXT NOT NULL, due_date TEXT, raw_agent_ref TEXT,
 staff_profile_id TEXT REFERENCES staff_profiles(id), lead_id INTEGER, account_id INTEGER,
 status TEXT NOT NULL CHECK(status IN ('active','unmatched','voided')),
 created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL,
 FOREIGN KEY(team_id,client_id,batch_id) REFERENCES case_import_batches(team_id,client_id,id),
 UNIQUE(team_id,client_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_live_assignment ON case_assignments(team_id,client_id,external_case_id,assigned_date) WHERE status<>'voided';
CREATE INDEX IF NOT EXISTS case_assignment_batch ON case_assignments(batch_id);
CREATE INDEX IF NOT EXISTS case_assignment_staff ON case_assignments(team_id,staff_profile_id,assigned_date);
CREATE INDEX IF NOT EXISTS case_assignment_lead ON case_assignments(team_id,lead_id,assigned_date);
CREATE INDEX IF NOT EXISTS case_assignment_day ON case_assignments(team_id,client_id,assigned_date);
CREATE INDEX IF NOT EXISTS case_assignment_phone ON case_assignments(team_id,phone_tail);
CREATE TABLE IF NOT EXISTS case_repayments (
 id TEXT PRIMARY KEY, team_id INTEGER NOT NULL, client_id TEXT NOT NULL, batch_id TEXT NOT NULL,
 assignment_id TEXT, external_case_id TEXT NOT NULL, external_tx_id TEXT, dedup_key TEXT NOT NULL,
 paid_amount_micros BIGINT NOT NULL CHECK(paid_amount_micros>0), currency TEXT NOT NULL,
 paid_at_utc TIMESTAMP NOT NULL, paid_date_ve TEXT NOT NULL, raw_agent_ref TEXT,
 staff_profile_id TEXT REFERENCES staff_profiles(id), lead_id INTEGER, account_id INTEGER,
 match_status TEXT NOT NULL CHECK(match_status IN ('matched','unmatched_case','unmatched_staff','voided')),
 created_at TIMESTAMP NOT NULL,
 FOREIGN KEY(team_id,client_id,batch_id) REFERENCES case_import_batches(team_id,client_id,id),
 FOREIGN KEY(team_id,client_id,assignment_id) REFERENCES case_assignments(team_id,client_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_live_payment ON case_repayments(team_id,client_id,dedup_key) WHERE match_status<>'voided';
CREATE INDEX IF NOT EXISTS case_payment_batch ON case_repayments(batch_id);
CREATE INDEX IF NOT EXISTS case_payment_assignment ON case_repayments(assignment_id);
CREATE INDEX IF NOT EXISTS case_payment_day ON case_repayments(team_id,client_id,paid_date_ve);
CREATE INDEX IF NOT EXISTS case_payment_staff ON case_repayments(team_id,staff_profile_id,paid_date_ve);
CREATE INDEX IF NOT EXISTS case_payment_lead ON case_repayments(team_id,lead_id,paid_date_ve);
CREATE TABLE IF NOT EXISTS case_import_issues (
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, team_id INTEGER NOT NULL, row_num INTEGER NOT NULL,
 issue_code TEXT NOT NULL, external_case_id TEXT, raw_agent_ref TEXT, detail TEXT,
 resolved_at TIMESTAMP, resolved_by INTEGER REFERENCES users(id),
 FOREIGN KEY(team_id,batch_id) REFERENCES case_import_batches(team_id,id)
);
CREATE INDEX IF NOT EXISTS case_issues_batch ON case_import_issues(team_id,batch_id,row_num);
INSERT INTO module_migrations(module,version,applied_at) VALUES ('cases',1,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version,applied_at) VALUES ('cases',2,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version,applied_at) VALUES ('cases',3,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
INSERT INTO module_migrations(module,version,applied_at) VALUES ('cases',4,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
CREATE TABLE IF NOT EXISTS case_daily_summaries (
 id TEXT PRIMARY KEY NOT NULL,
 team_id INTEGER NOT NULL REFERENCES users(id),
 client_id TEXT NOT NULL REFERENCES case_clients(id),
 batch_id TEXT NOT NULL REFERENCES case_import_batches(id),
 work_date_ve TEXT NOT NULL CHECK(work_date_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
 department TEXT NOT NULL DEFAULT '',
 team_group TEXT NOT NULL DEFAULT '',
 raw_agent_ref TEXT NOT NULL CHECK(length(trim(raw_agent_ref)) > 0),
 bucket TEXT NOT NULL DEFAULT '',
 account_id INTEGER REFERENCES users(id),
 staff_profile_id TEXT REFERENCES staff_profiles(id),
 lead_id INTEGER REFERENCES users(id),
 assigned_count INTEGER NOT NULL DEFAULT 0 CHECK(assigned_count >= 0),
 assigned_amount_micros BIGINT NOT NULL DEFAULT 0 CHECK(assigned_amount_micros >= 0),
 followed_count INTEGER NOT NULL DEFAULT 0 CHECK(followed_count >= 0),
 collected_count INTEGER NOT NULL DEFAULT 0 CHECK(collected_count >= 0),
 collected_amount_micros BIGINT NOT NULL DEFAULT 0 CHECK(collected_amount_micros >= 0),
 extension_count INTEGER NOT NULL DEFAULT 0 CHECK(extension_count >= 0),
 extension_amount_micros BIGINT NOT NULL DEFAULT 0 CHECK(extension_amount_micros >= 0),
 effective_collected_count INTEGER NOT NULL DEFAULT 0 CHECK(effective_collected_count >= 0),
 effective_collected_amount_micros BIGINT NOT NULL DEFAULT 0 CHECK(effective_collected_amount_micros >= 0),
 include_extensions BOOLEAN NOT NULL DEFAULT FALSE,
 reported_rate_bps INTEGER CHECK(reported_rate_bps IS NULL OR (reported_rate_bps >= 0 AND reported_rate_bps <= 100000)),
 currency TEXT NOT NULL CHECK(length(currency) = 3),
 status TEXT NOT NULL CHECK(status IN ('matched', 'unmatched_staff', 'external', 'voided')),
 created_at TIMESTAMP NOT NULL,
 updated_at TIMESTAMP NOT NULL,
 FOREIGN KEY(team_id,client_id,batch_id) REFERENCES case_import_batches(team_id,client_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_live_daily_summary ON case_daily_summaries(team_id, client_id, work_date_ve, lower(raw_agent_ref), lower(bucket)) WHERE status<>'voided';
CREATE INDEX IF NOT EXISTS case_daily_summary_batch ON case_daily_summaries(team_id, batch_id);
CREATE INDEX IF NOT EXISTS case_daily_summary_day ON case_daily_summaries(team_id, client_id, work_date_ve) WHERE status<>'voided';
CREATE INDEX IF NOT EXISTS case_daily_summary_staff ON case_daily_summaries(team_id, staff_profile_id, work_date_ve) WHERE status='matched';
INSERT INTO module_migrations(module,version,applied_at) VALUES ('cases',5,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
CREATE TABLE IF NOT EXISTS case_bonus_day_overrides (
 id TEXT PRIMARY KEY NOT NULL,
 team_id INTEGER NOT NULL REFERENCES users(id),
 client_id TEXT NOT NULL,
 work_date_ve TEXT NOT NULL CHECK(work_date_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
 bucket TEXT NOT NULL DEFAULT '',
 reduction_bps INTEGER NOT NULL CHECK(reduction_bps > 0 AND reduction_bps <= 10000),
 reason TEXT NOT NULL DEFAULT '' CHECK(length(reason) <= 200),
 is_active BOOLEAN NOT NULL DEFAULT TRUE,
 created_by INTEGER NOT NULL REFERENCES users(id), created_at TIMESTAMP NOT NULL,
 updated_by INTEGER NOT NULL REFERENCES users(id), updated_at TIMESTAMP NOT NULL,
 FOREIGN KEY(team_id,client_id) REFERENCES case_clients(team_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS case_live_bonus_override ON case_bonus_day_overrides(team_id,client_id,work_date_ve,lower(bucket)) WHERE is_active;
CREATE INDEX IF NOT EXISTS case_bonus_override_day ON case_bonus_day_overrides(team_id,client_id,work_date_ve) WHERE is_active;
INSERT INTO module_migrations(module,version,applied_at) VALUES ('cases',6,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
-- END CASES
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_import_batches'::regclass
    AND conname='case_import_batches_kind_check' AND convalidated
    AND pg_get_expr(conbin,conrelid)=$expr$(kind = ANY (ARRAY['assignment'::text, 'repayment'::text, 'daily_summary'::text]))$expr$) THEN
   ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS case_import_batches_kind_check,
     ADD CONSTRAINT case_import_batches_kind_check CHECK(kind IN ('assignment','repayment','daily_summary'));
 END IF;
END $$;
DO $live_rule$
BEGIN
 IF EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('case_live_rule')
     AND pg_get_expr(indpred,indrelid) IS DISTINCT FROM '(is_active AND (kind <> ''bonus_tiers''::text))') THEN
   DROP INDEX IF EXISTS case_live_rule;
   CREATE UNIQUE INDEX IF NOT EXISTS case_live_rule ON case_rule_versions(team_id,coalesce(client_id,''),kind) WHERE is_active AND kind<>'bonus_tiers';
 END IF;
END $live_rule$;
ALTER TABLE case_rule_versions
 ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP,
 ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE case_rule_versions DROP CONSTRAINT IF EXISTS case_rule_active_unarchived,
 ADD CONSTRAINT case_rule_active_unarchived CHECK(NOT (is_active AND archived_at IS NOT NULL));
ALTER TABLE case_stages ADD COLUMN IF NOT EXISTS client_id TEXT;
ALTER TABLE case_stages DROP CONSTRAINT IF EXISTS case_stages_team_id_code_key;
DROP INDEX IF EXISTS case_stage_code_ci;
DO $upgrade$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_stages'::regclass AND conname='case_stage_client_fk') THEN
   ALTER TABLE case_stages ADD CONSTRAINT case_stage_client_fk FOREIGN KEY(team_id,client_id)
     REFERENCES case_clients(team_id,id);
 END IF;
END $upgrade$;
CREATE UNIQUE INDEX IF NOT EXISTS case_stage_client_code_ci ON case_stages(team_id,coalesce(client_id,''),lower(code));
ALTER TABLE case_rule_versions ADD COLUMN IF NOT EXISTS effective_from TEXT;
UPDATE case_rule_versions SET effective_from='2000-01-01' WHERE kind='bonus_tiers' AND effective_from IS NULL;
DO $dates$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_rule_versions'::regclass AND conname='case_rule_effective_from_fmt') THEN
   ALTER TABLE case_rule_versions ADD CONSTRAINT case_rule_effective_from_fmt
     CHECK(effective_from IS NULL OR effective_from ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$');
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_rule_versions'::regclass AND conname='case_rule_bonus_effective') THEN
   ALTER TABLE case_rule_versions ADD CONSTRAINT case_rule_bonus_effective
     CHECK(kind <> 'bonus_tiers' OR effective_from IS NOT NULL);
 END IF;
END $dates$;
CREATE INDEX IF NOT EXISTS case_rule_bonus_eff ON case_rule_versions(team_id,coalesce(client_id,''),effective_from)
 WHERE kind='bonus_tiers' AND is_active AND archived_at IS NULL;
CREATE OR REPLACE FUNCTION case_rule_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 RAISE EXCEPTION 'Append a new rule version';
END $$;
CREATE OR REPLACE TRIGGER case_rule_frozen BEFORE UPDATE OF id,team_id,client_id,version,kind,name,spec_json,effective_from,created_by,created_at
 ON case_rule_versions FOR EACH ROW EXECUTE FUNCTION case_rule_immutable();
REVOKE ALL ON case_stages,case_account_stages,case_clients,case_rule_versions,case_import_batches,case_assignments,case_repayments,case_import_issues,case_daily_summaries,case_bonus_day_overrides FROM PUBLIC,sms_runtime;
GRANT SELECT,INSERT,UPDATE ON case_stages,case_account_stages,case_clients,case_rule_versions,case_import_batches,case_assignments,case_repayments,case_import_issues,case_daily_summaries,case_bonus_day_overrides TO sms_runtime;
-- BEGIN CONTRACT
DO $$
DECLARE t text; idx text; spec record;
BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_import_batches'::regclass
    AND conname='case_import_batches_kind_check' AND convalidated
    AND pg_get_expr(conbin,conrelid)=$expr$(kind = ANY (ARRAY['assignment'::text, 'repayment'::text, 'daily_summary'::text]))$expr$) THEN
   RAISE EXCEPTION 'Invalid case import kinds';
 END IF;
 IF EXISTS (SELECT FROM (VALUES
    ('id','text'::regtype,true),
    ('team_id','integer'::regtype,true),
    ('client_id','text'::regtype,true),
    ('batch_id','text'::regtype,true),
    ('work_date_ve','text'::regtype,true),
    ('department','text'::regtype,true),
    ('team_group','text'::regtype,true),
    ('raw_agent_ref','text'::regtype,true),
    ('bucket','text'::regtype,true),
    ('account_id','integer'::regtype,false),
    ('staff_profile_id','text'::regtype,false),
    ('lead_id','integer'::regtype,false),
    ('assigned_count','integer'::regtype,true),
    ('assigned_amount_micros','bigint'::regtype,true),
    ('followed_count','integer'::regtype,true),
    ('collected_count','integer'::regtype,true),
    ('collected_amount_micros','bigint'::regtype,true),
    ('extension_count','integer'::regtype,true),
    ('extension_amount_micros','bigint'::regtype,true),
    ('effective_collected_count','integer'::regtype,true),
    ('effective_collected_amount_micros','bigint'::regtype,true),
    ('include_extensions','boolean'::regtype,true),
    ('reported_rate_bps','integer'::regtype,false),
    ('currency','text'::regtype,true),
    ('status','text'::regtype,true),
    ('created_at','timestamp'::regtype,true),
    ('updated_at','timestamp'::regtype,true)
 ) AS expected(col,typ,required) WHERE NOT EXISTS (
    SELECT FROM pg_attribute WHERE attrelid='case_daily_summaries'::regclass AND NOT attisdropped
    AND attname=col AND atttypid=typ AND attnotnull=required)) THEN
   RAISE EXCEPTION 'Invalid case_daily_summaries columns';
 END IF;
 IF EXISTS (SELECT FROM (VALUES
    ('case_live_daily_summary',true,'team_id,client_id,work_date_ve,lower(raw_agent_ref),lower(bucket)','(status <> ''voided''::text)'),
    ('case_daily_summary_batch',false,'team_id,batch_id',NULL),
    ('case_daily_summary_day',false,'team_id,client_id,work_date_ve','(status <> ''voided''::text)'),
    ('case_daily_summary_staff',false,'team_id,staff_profile_id,work_date_ve','(status = ''matched''::text)')
 ) AS expected(name,uniq,keys,predicate) WHERE NOT EXISTS (
    SELECT FROM pg_index WHERE indexrelid=to_regclass(expected.name) AND indrelid='case_daily_summaries'::regclass
    AND indisunique=uniq AND indisvalid AND indisready
    AND pg_get_expr(indpred,indrelid) IS NOT DISTINCT FROM predicate
    AND (SELECT string_agg(pg_get_indexdef(indexrelid,n,true),',' ORDER BY n)
         FROM generate_series(1,indnkeyatts) n)=keys)) THEN
   RAISE EXCEPTION 'Invalid daily summary indexes';
 END IF;
 IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='case_stages'::regclass
    AND attname='client_id' AND NOT attisdropped AND atttypid='text'::regtype)
    OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_stages'::regclass
      AND confrelid='case_clients'::regclass AND conname='case_stage_client_fk' AND convalidated
      AND pg_get_constraintdef(oid) LIKE 'FOREIGN KEY (team_id, client_id) REFERENCES %case_clients(team_id, id)')
    OR to_regclass('case_stage_code_ci') IS NOT NULL OR to_regclass('case_stages_team_id_code_key') IS NOT NULL
 THEN RAISE EXCEPTION 'Invalid cases stage ownership'; END IF;
 IF (SELECT count(*) FROM pg_attribute WHERE attrelid='case_rule_versions'::regclass
     AND NOT attisdropped AND NOT attnotnull AND ((attname='archived_at' AND atttypid='timestamp'::regtype)
     OR (attname='archived_by' AND atttypid='integer'::regtype)))<>2
    OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_rule_versions'::regclass
     AND convalidated AND pg_get_constraintdef(oid)='FOREIGN KEY (archived_by) REFERENCES users(id)')
    OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_rule_versions'::regclass AND convalidated
     AND conname='case_rule_active_unarchived' AND pg_get_expr(conbin,conrelid)='(NOT (is_active AND (archived_at IS NOT NULL)))') THEN
   RAISE EXCEPTION 'Invalid rule archive contract';
 END IF;
 IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='case_rule_versions'::regclass
    AND attname='effective_from' AND atttypid='text'::regtype AND NOT attnotnull AND NOT attisdropped)
 OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_rule_versions'::regclass AND convalidated
    AND conname='case_rule_effective_from_fmt' AND pg_get_expr(conbin,conrelid)=$e$((effective_from IS NULL) OR (effective_from ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'::text))$e$)
 OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_rule_versions'::regclass AND convalidated
    AND conname='case_rule_bonus_effective' AND pg_get_expr(conbin,conrelid)=$e$((kind <> 'bonus_tiers'::text) OR (effective_from IS NOT NULL))$e$)
 THEN RAISE EXCEPTION 'Invalid effective date contract'; END IF;
 IF (SELECT string_agg(attname||':'||atttypid::regtype::text,',' ORDER BY attnum)
     FROM pg_attribute WHERE attrelid='case_bonus_day_overrides'::regclass AND attnum>0 AND NOT attisdropped AND attnotnull)
    IS DISTINCT FROM 'id:text,team_id:integer,client_id:text,work_date_ve:text,bucket:text,reduction_bps:integer,reason:text,is_active:boolean,created_by:integer,created_at:timestamp without time zone,updated_by:integer,updated_at:timestamp without time zone'
 THEN RAISE EXCEPTION 'Invalid override columns'; END IF;
 FOREACH t IN ARRAY ARRAY['PRIMARY KEY (id)','FOREIGN KEY (team_id) REFERENCES users(id)',
    'FOREIGN KEY (team_id, client_id) REFERENCES case_clients(team_id, id)',
    'FOREIGN KEY (created_by) REFERENCES users(id)','FOREIGN KEY (updated_by) REFERENCES users(id)',
    'CHECK (((reduction_bps > 0) AND (reduction_bps <= 10000)))','CHECK ((length(reason) <= 200))',
    $e$CHECK ((work_date_ve ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'::text))$e$] LOOP
    IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='case_bonus_day_overrides'::regclass
      AND convalidated AND pg_get_constraintdef(oid)=t) THEN RAISE EXCEPTION 'Invalid override constraint %',t; END IF;
 END LOOP;
 FOR spec IN SELECT * FROM (VALUES
    ('case_rule_bonus_eff','case_rule_versions',false,'team_id,COALESCE(client_id, ''''::text),effective_from',
      $e$((kind = 'bonus_tiers'::text) AND is_active AND (archived_at IS NULL))$e$),
    ('case_live_bonus_override','case_bonus_day_overrides',true,'team_id,client_id,work_date_ve,lower(bucket)','is_active'),
    ('case_bonus_override_day','case_bonus_day_overrides',false,'team_id,client_id,work_date_ve','is_active')
 ) AS specs(n,tab,uniq,cols,pred) LOOP
    IF NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass(spec.n) AND indrelid=to_regclass(spec.tab)
       AND indisunique=spec.uniq AND indisvalid AND indisready AND pg_get_expr(indpred,indrelid)=spec.pred
       AND (SELECT string_agg(pg_get_indexdef(indexrelid,i,true),',' ORDER BY i) FROM generate_series(1,indnkeyatts) i)=spec.cols)
    THEN RAISE EXCEPTION 'Invalid bonus index %',spec.n; END IF;
 END LOOP;
 IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid='case_rule_versions'::regclass
     AND tgtype=19 AND pg_get_triggerdef(oid) LIKE '%UPDATE OF id, team_id, client_id, version, kind, name, spec_json, effective_from, created_by, created_at ON %'
     AND tgfoid='case_rule_immutable()'::regprocedure
     AND tgname='case_rule_frozen' AND tgenabled IN ('O','A')) THEN
   RAISE EXCEPTION 'Missing immutable rule trigger';
 END IF;
 IF NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('case_live_rule')
     AND indrelid='case_rule_versions'::regclass AND indisunique AND indisvalid AND indisready
     AND indnkeyatts=3 AND pg_get_indexdef(indexrelid,1,true)='team_id'
     AND pg_get_indexdef(indexrelid,2,true)='COALESCE(client_id, ''''::text)'
     AND pg_get_indexdef(indexrelid,3,true)='kind'
     AND pg_get_expr(indpred,indrelid)='(is_active AND (kind <> ''bonus_tiers''::text))') THEN
   RAISE EXCEPTION 'Invalid case_live_rule';
 END IF;
 FOREACH idx IN ARRAY ARRAY['case_live_account_stage','case_general_version','case_live_rule','case_live_file','case_live_assignment','case_live_payment'] LOOP
   IF NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid=to_regclass(idx)
     AND indisunique AND indisvalid AND indisready AND indpred IS NOT NULL) THEN
     RAISE EXCEPTION 'Invalid cases unique index %',idx;
   END IF;
 END LOOP;
 IF NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid=to_regclass('case_account_stage_hist')
     AND indrelid='case_account_stages'::regclass AND indisvalid AND indisready AND indpred IS NULL)
    OR NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid=to_regclass('case_stage_client_code_ci')
     AND indrelid='case_stages'::regclass AND indisvalid AND indisready AND indisunique
     AND indpred IS NULL AND indnkeyatts=3 AND pg_get_indexdef(indexrelid,1,true)='team_id'
     AND pg_get_indexdef(indexrelid,2,true)='COALESCE(client_id, ''''::text)'
     AND pg_get_indexdef(indexrelid,3,true)='lower(code)')
    OR NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid=to_regclass('case_live_account_stage')
     AND indrelid='case_account_stages'::regclass AND pg_get_expr(indpred,indrelid)='(ended_at IS NULL)'
     AND pg_get_indexdef(indexrelid,1,true)='team_id' AND pg_get_indexdef(indexrelid,2,true)='account_id'
     AND indnkeyatts=2) THEN
    RAISE EXCEPTION 'Invalid account stage indexes';
 END IF;
 IF COALESCE((SELECT max(version) FROM module_migrations WHERE module='staff'),0) NOT IN (5,6,7,8,9,10,11) THEN
   RAISE EXCEPTION 'Expected staff v5/v6/v7/v8/v9/v10/v11';
 END IF;
 IF (SELECT max(version) FROM module_migrations WHERE module='cases') IS DISTINCT FROM 6 THEN
   RAISE EXCEPTION 'Invalid cases version';
 END IF;
 IF has_schema_privilege('sms_runtime',current_schema(),'CREATE') OR has_database_privilege('sms_runtime',current_database(),'CREATE') THEN
    RAISE EXCEPTION 'Invalid cases permissions for schema or database';
 END IF;
 FOREACH t IN ARRAY ARRAY['case_stages','case_account_stages','case_clients','case_rule_versions','case_import_batches','case_assignments','case_repayments','case_import_issues','case_daily_summaries','case_bonus_day_overrides'] LOOP
  IF NOT has_table_privilege('sms_runtime',t,'SELECT') OR NOT has_table_privilege('sms_runtime',t,'INSERT')
     OR NOT has_table_privilege('sms_runtime',t,'UPDATE')
     OR has_table_privilege('sms_runtime',t,'DELETE,TRUNCATE,TRIGGER,REFERENCES')
     OR has_table_privilege('sms_runtime',t,'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION')
     OR has_any_column_privilege('sms_runtime',t,'REFERENCES,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION,SELECT WITH GRANT OPTION') THEN
    RAISE EXCEPTION 'Invalid cases permissions on %',t;
  END IF;
 END LOOP;
END $$;
-- END CONTRACT
COMMIT;
