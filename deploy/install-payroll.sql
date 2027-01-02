-- Explicit owner install only. Check dependencies before creating any tables.
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='5s';
SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_db'));
DO $requirements$
BEGIN
 IF COALESCE((SELECT max(version) FROM module_migrations WHERE module='staff'),0) NOT IN (5,6,7,8,9,10,11)
 OR COALESCE((SELECT max(version) FROM module_migrations WHERE module='cases'),0) NOT IN (2,3,4,5,6)
 THEN RAISE EXCEPTION 'Expected staff v5/v6/v7/v8/v9/v10/v11 and cases v2/v3/v4/v5/v6'; END IF;
END $requirements$;
-- BEGIN PAYROLL
CREATE TABLE IF NOT EXISTS payroll_daily_rates (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    stage_id TEXT NOT NULL,
    country TEXT NOT NULL CHECK(country IN ('ve','bo')),
    currency TEXT NOT NULL CHECK((country='ve' AND currency='USDT') OR (country='bo' AND currency='BOB')),
    daily_base_micros BIGINT NOT NULL CHECK(daily_base_micros>=0),
    effective_from TEXT NOT NULL,
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    FOREIGN KEY(team_id, stage_id) REFERENCES case_stages(team_id, id),
    UNIQUE(team_id, stage_id, country, effective_from)
);
CREATE TABLE IF NOT EXISTS payroll_unbind_rulings (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL,
    ruling TEXT NOT NULL CHECK(ruling IN ('none','half','full')),
    ruled_by INTEGER NOT NULL REFERENCES users(id),
    ruled_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, profile_id, work_date_ve)
);
CREATE TABLE IF NOT EXISTS payroll_adjustments (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('allowance','deduction')),
    amount_micros BIGINT NOT NULL CHECK(amount_micros>0),
    country TEXT NOT NULL CHECK(country IN ('ve','bo')),
    currency TEXT NOT NULL CHECK((country='ve' AND currency='USDT') OR (country='bo' AND currency='BOB')),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 200),
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMP NOT NULL,
    voided_by INTEGER REFERENCES users(id),
    voided_at TIMESTAMP,
    CHECK((voided_by IS NULL) = (voided_at IS NULL))
);
CREATE INDEX IF NOT EXISTS payroll_adjustments_team ON payroll_adjustments(team_id, work_date_ve);
CREATE INDEX IF NOT EXISTS payroll_adjustments_profile ON payroll_adjustments(profile_id, work_date_ve);
INSERT INTO module_migrations(module,version,applied_at) VALUES ('payroll',1,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
-- BEGIN PAYROLL V2
CREATE TABLE IF NOT EXISTS payroll_daily_marks (
    team_id INTEGER NOT NULL REFERENCES users(id),
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL,
    attendance TEXT NOT NULL DEFAULT 'present' CHECK(attendance IN ('present','off','absent')),
    rank_type TEXT NOT NULL DEFAULT '' CHECK(rank_type IN ('','top1','top2')),
    rank_bonus_micros BIGINT NOT NULL DEFAULT 0 CHECK(rank_bonus_micros>=0 AND (rank_type<>'' OR rank_bonus_micros=0)),
    acta_halves INTEGER NOT NULL DEFAULT 0 CHECK(acta_halves>=0),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, profile_id, work_date_ve)
);
CREATE TABLE IF NOT EXISTS payroll_stage_settings (
    team_id INTEGER NOT NULL REFERENCES users(id),
    stage_id TEXT NOT NULL,
    country TEXT NOT NULL CHECK(country IN ('ve','bo')),
    top1_micros BIGINT NOT NULL DEFAULT 0 CHECK(top1_micros>=0),
    top2_micros BIGINT NOT NULL DEFAULT 0 CHECK(top2_micros>=0),
    points_weight_hundredths INTEGER NOT NULL DEFAULT 0 CHECK(points_weight_hundredths>=0),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, stage_id, country),
    FOREIGN KEY(team_id, stage_id) REFERENCES case_stages(team_id, id)
);
CREATE TABLE IF NOT EXISTS payroll_lead_configs (
    team_id INTEGER NOT NULL REFERENCES users(id),
    lead_id INTEGER NOT NULL REFERENCES users(id),
    country TEXT NOT NULL CHECK(country IN ('ve','bo')),
    cycle_type TEXT NOT NULL CHECK(cycle_type IN ('weekly','semimonthly')),
    effective_from TEXT NOT NULL,
    daily_points_target_hundredths INTEGER NOT NULL CHECK(daily_points_target_hundredths>0),
    period_base_micros BIGINT NOT NULL CHECK(period_base_micros>=0),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, lead_id, country, cycle_type, effective_from)
);
INSERT INTO module_migrations(module,version,applied_at) VALUES ('payroll',2,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
-- BEGIN PAYROLL V3
DO $upgrade$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='payroll_lead_configs'::regclass
                AND attname='pay_mode' AND NOT attisdropped) THEN
    ALTER TABLE payroll_lead_configs
      DROP CONSTRAINT IF EXISTS payroll_lead_configs_daily_points_target_hundredths_check,
      ADD COLUMN pay_mode TEXT NOT NULL DEFAULT 'points'
        CONSTRAINT payroll_lead_mode CHECK(pay_mode IN ('points','protected')),
      ADD CONSTRAINT payroll_lead_target CHECK(
        (pay_mode='points' AND daily_points_target_hundredths>0) OR
        (pay_mode='protected' AND daily_points_target_hundredths=0));
 END IF;
END $upgrade$;
-- BEGIN LEAD MARKS
CREATE TABLE IF NOT EXISTS payroll_lead_daily_marks (
    team_id INTEGER NOT NULL REFERENCES users(id),
    lead_id INTEGER NOT NULL REFERENCES users(id),
    work_date_ve TEXT NOT NULL,
    attendance TEXT NOT NULL DEFAULT 'present'
      CONSTRAINT payroll_lead_attendance CHECK(attendance IN ('present','half','off','absent')),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, lead_id, work_date_ve)
);
INSERT INTO module_migrations(module,version,applied_at) VALUES ('payroll',3,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
-- BEGIN PAYROLL V4
ALTER TABLE payroll_unbind_rulings ADD COLUMN IF NOT EXISTS custom_base_micros BIGINT;
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='payroll_unbind_rulings'::regclass AND conname='payroll_custom_base') THEN
   ALTER TABLE payroll_unbind_rulings ADD CONSTRAINT payroll_custom_base CHECK(custom_base_micros IS NULL OR custom_base_micros>=0);
 END IF;
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='payroll_unbind_rulings'::regclass AND conname='payroll_half_only') THEN
   ALTER TABLE payroll_unbind_rulings ADD CONSTRAINT payroll_half_only CHECK(ruling='half' OR custom_base_micros IS NULL);
 END IF;
END $$;
INSERT INTO module_migrations(module,version,applied_at) VALUES ('payroll',4,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
-- END PAYROLL
REVOKE ALL ON payroll_daily_rates, payroll_unbind_rulings, payroll_adjustments, payroll_daily_marks, payroll_stage_settings, payroll_lead_configs, payroll_lead_daily_marks FROM PUBLIC, sms_runtime;
GRANT SELECT, INSERT, UPDATE ON payroll_daily_rates, payroll_unbind_rulings, payroll_adjustments, payroll_daily_marks, payroll_stage_settings, payroll_lead_configs, payroll_lead_daily_marks TO sms_runtime;
-- BEGIN PAYROLL CONTRACT
DO $legacy$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_catalog.pg_tables WHERE schemaname=current_schema()
            AND tablename IN ('payroll_periods','payroll_entries','payroll_daily_items'))
 THEN RAISE EXCEPTION 'Database owner must first clean up legacy payroll v1 tables / 请数据库所有者先清理旧版 payroll v1 表';
 END IF;
END $legacy$;
DO $contract$
DECLARE r record; obj regclass; priv text;
BEGIN
 IF COALESCE((SELECT max(version) FROM module_migrations WHERE module='staff'),0) NOT IN (5,6,7,8,9,10,11)
 OR COALESCE((SELECT max(version) FROM module_migrations WHERE module='cases'),0) NOT IN (2,3,4,5,6)
 OR (SELECT max(version) FROM module_migrations WHERE module='payroll') IS DISTINCT FROM 4
 THEN RAISE EXCEPTION 'Invalid payroll dependencies or version'; END IF;
 IF has_schema_privilege('sms_runtime',current_schema(),'CREATE') OR has_database_privilege('sms_runtime',current_database(),'CREATE')
 THEN RAISE EXCEPTION 'Excess runtime privileges'; END IF;
 FOR r IN SELECT * FROM (VALUES
 ('payroll_daily_marks',
    ARRAY['team_id:integer!',
          'profile_id:text!',
          'work_date_ve:text!',
          'attendance:text!',
          'rank_type:text!',
          'rank_bonus_micros:bigint!',
          'acta_halves:integer!',
          'updated_by:integer!',
          'updated_at:timestamp without time zone!'],
    ARRAY['FOREIGN KEY (team_id) REFERENCES users(id)',
          'FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)',
          'FOREIGN KEY (updated_by) REFERENCES users(id)',
          'UNIQUE (team_id, profile_id, work_date_ve)']),
 ('payroll_stage_settings',
    ARRAY['team_id:integer!',
          'stage_id:text!',
          'country:text!',
          'top1_micros:bigint!',
          'top2_micros:bigint!',
          'points_weight_hundredths:integer!',
          'updated_by:integer!',
          'updated_at:timestamp without time zone!'],
    ARRAY['FOREIGN KEY (team_id) REFERENCES users(id)',
          'FOREIGN KEY (updated_by) REFERENCES users(id)',
          'UNIQUE (team_id, stage_id, country)',
          'FOREIGN KEY (team_id, stage_id) REFERENCES case_stages(team_id, id)']),
 ('payroll_lead_daily_marks',
    ARRAY['team_id:integer!', 'lead_id:integer!', 'work_date_ve:text!', 'attendance:text!',
          'updated_by:integer!', 'updated_at:timestamp without time zone!'],
    ARRAY['FOREIGN KEY (team_id) REFERENCES users(id)',
          'FOREIGN KEY (lead_id) REFERENCES users(id)',
          'FOREIGN KEY (updated_by) REFERENCES users(id)',
          'UNIQUE (team_id, lead_id, work_date_ve)']),
 ('payroll_lead_configs',
    ARRAY['team_id:integer!',
          'lead_id:integer!',
          'country:text!',
          'cycle_type:text!',
          'effective_from:text!',
          'daily_points_target_hundredths:integer!', 'pay_mode:text!',
          'period_base_micros:bigint!',
          'updated_by:integer!',
          'updated_at:timestamp without time zone!'],
    ARRAY['FOREIGN KEY (team_id) REFERENCES users(id)',
          'FOREIGN KEY (lead_id) REFERENCES users(id)',
          'FOREIGN KEY (updated_by) REFERENCES users(id)',
          'UNIQUE (team_id, lead_id, country, cycle_type, effective_from)']),
 ('payroll_daily_rates',
    ARRAY[
      'id:text!',
      'team_id:integer!',
      'stage_id:text!',
      'country:text!',
      'currency:text!',
      'daily_base_micros:bigint!',
      'effective_from:text!',
      'updated_by:integer!',
      'updated_at:timestamp without time zone!'],
    ARRAY[
      'PRIMARY KEY (id)',
      'FOREIGN KEY (team_id) REFERENCES users(id)',
      'FOREIGN KEY (updated_by) REFERENCES users(id)',
      'FOREIGN KEY (team_id, stage_id) REFERENCES case_stages(team_id, id)',
      'UNIQUE (team_id, stage_id, country, effective_from)']),
 ('payroll_unbind_rulings',
    ARRAY['id:text!', 'team_id:integer!', 'profile_id:text!', 'work_date_ve:text!',
          'ruling:text!', 'ruled_by:integer!', 'ruled_at:timestamp without time zone!', 'custom_base_micros:bigint'],
    ARRAY['PRIMARY KEY (id)', 'FOREIGN KEY (team_id) REFERENCES users(id)',
          'FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)',
          'FOREIGN KEY (ruled_by) REFERENCES users(id)', 'UNIQUE (team_id, profile_id, work_date_ve)']),
 ('payroll_adjustments',
    ARRAY['id:text!', 'team_id:integer!', 'profile_id:text!', 'work_date_ve:text!', 'kind:text!',
          'amount_micros:bigint!', 'country:text!', 'currency:text!', 'reason:text!', 'created_by:integer!',
          'created_at:timestamp without time zone!', 'voided_by:integer','voided_at:timestamp without time zone'],
    ARRAY['PRIMARY KEY (id)', 'FOREIGN KEY (team_id) REFERENCES users(id)',
          'FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)',
          'FOREIGN KEY (created_by) REFERENCES users(id)', 'FOREIGN KEY (voided_by) REFERENCES users(id)'])
 ) AS spec(tab,cols,keys) LOOP
   obj:=to_regclass(r.tab);
   IF obj IS NULL OR NOT r.cols <@ ARRAY(SELECT attname||':'||format_type(atttypid,atttypmod)||CASE WHEN attnotnull THEN '!' ELSE '' END
       FROM pg_attribute WHERE attrelid=obj AND attnum>0 AND NOT attisdropped)
   OR NOT r.keys <@ ARRAY(SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c
        LEFT JOIN pg_index i ON i.indexrelid=c.conindid WHERE conrelid=obj AND convalidated AND i.indisvalid AND i.indisready)
   THEN RAISE EXCEPTION 'Invalid payroll schema %',r.tab; END IF;
   FOREACH priv IN ARRAY ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER'] LOOP
     IF has_table_privilege('sms_runtime',obj,priv) <> (priv IN ('SELECT','INSERT','UPDATE'))
        OR has_table_privilege('sms_runtime',obj,priv||' WITH GRANT OPTION')
     THEN RAISE EXCEPTION 'Invalid payroll privileges %',r.tab; END IF;
   END LOOP;
   IF has_any_column_privilege('sms_runtime',obj,'REFERENCES')
      OR has_any_column_privilege('sms_runtime',obj,'SELECT WITH GRANT OPTION')
      OR has_any_column_privilege('sms_runtime',obj,'INSERT WITH GRANT OPTION')
      OR has_any_column_privilege('sms_runtime',obj,'UPDATE WITH GRANT OPTION')
      OR EXISTS (
      SELECT FROM pg_class t CROSS JOIN LATERAL aclexplode(t.relacl) a WHERE t.oid=obj AND a.grantee=0)
   THEN RAISE EXCEPTION 'Invalid public or column privileges'; END IF;
 END LOOP;
 FOR r IN SELECT * FROM (VALUES
   ('payroll_unbind_rulings','payroll_custom_base',
    $$CHECK (((custom_base_micros IS NULL) OR (custom_base_micros >= 0)))$$),
   ('payroll_unbind_rulings','payroll_half_only',
    $$CHECK (((ruling = 'half'::text) OR (custom_base_micros IS NULL)))$$),
   ('payroll_lead_configs','payroll_lead_mode',
    $$CHECK ((pay_mode = ANY (ARRAY['points'::text, 'protected'::text])))$$),
   ('payroll_lead_configs','payroll_lead_target',
    $$CHECK ((((pay_mode = 'points'::text) AND (daily_points_target_hundredths > 0)) OR ((pay_mode = 'protected'::text) AND (daily_points_target_hundredths = 0))))$$),
   ('payroll_lead_daily_marks','payroll_lead_attendance',
    $$CHECK ((attendance = ANY (ARRAY['present'::text, 'half'::text, 'off'::text, 'absent'::text])))$$)
 ) AS checks(tab,key,definition) LOOP
   IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=to_regclass(r.tab) AND conname=r.key
       AND convalidated AND pg_get_constraintdef(oid)=r.definition)
   THEN RAISE EXCEPTION 'Invalid payroll check %',r.key; END IF;
 END LOOP;
 IF EXISTS (SELECT FROM pg_constraint WHERE conrelid='payroll_lead_configs'::regclass
            AND pg_get_constraintdef(oid)='CHECK ((daily_points_target_hundredths > 0))')
 OR (SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() AND
     ((table_name='payroll_lead_configs' AND column_name='pay_mode' AND column_default=$$'points'::text$$)
      OR (table_name='payroll_lead_daily_marks' AND column_name='attendance' AND column_default=$$'present'::text$$))) <> 2
 THEN RAISE EXCEPTION 'Invalid payroll mode or defaults'; END IF;
 FOR r IN SELECT * FROM (VALUES ('team','team_id'),('profile','profile_id')) AS idx(suffix,col) LOOP
   IF NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('payroll_adjustments_'||r.suffix)
       AND indrelid='payroll_adjustments'::regclass AND indisvalid AND indisready AND indpred IS NULL
       AND pg_get_indexdef(indexrelid) LIKE ('% USING btree ('||r.col||', work_date_ve)'))
   THEN RAISE EXCEPTION 'Invalid payroll adjustment index %',r.suffix; END IF;
 END LOOP;
END $contract$;
-- END PAYROLL CONTRACT
COMMIT;
