-- Explicit owner install only. Check dependencies before creating any tables.
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='5s';
SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_db'));
DO $requirements$
BEGIN
 IF (SELECT max(version) FROM module_migrations WHERE module='staff') IS DISTINCT FROM 3
 OR (SELECT max(version) FROM module_migrations WHERE module='cases') IS DISTINCT FROM 2
 THEN RAISE EXCEPTION 'Expected staff v3 and cases v2'; END IF;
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
CREATE TABLE IF NOT EXISTS payroll_fx_rates (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    from_currency TEXT NOT NULL,
    to_currency TEXT NOT NULL CHECK(to_currency IN ('USDT','BOB')),
    rate_micros BIGINT NOT NULL CHECK(rate_micros>0),
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, from_currency, to_currency)
);
CREATE TABLE IF NOT EXISTS payroll_periods (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    cycle_type TEXT NOT NULL CHECK(cycle_type IN ('weekly','semimonthly')),
    period_key TEXT NOT NULL,
    date_from TEXT NOT NULL,
    date_to TEXT NOT NULL CHECK(date_from<=date_to),
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    UNIQUE(team_id, cycle_type, date_from, date_to),
    UNIQUE(team_id, id)
);
CREATE TABLE IF NOT EXISTS payroll_entries (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    period_id TEXT NOT NULL,
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    lead_id INTEGER REFERENCES users(id),
    country TEXT NOT NULL CHECK(country IN ('ve','bo')),
    currency TEXT NOT NULL CHECK((country='ve' AND currency='USDT') OR (country='bo' AND currency='BOB')),
    payable_days_halves INTEGER NOT NULL DEFAULT 0 CHECK(payable_days_halves>=0),
    base_total_micros BIGINT NOT NULL DEFAULT 0 CHECK(base_total_micros>=0),
    bonus_total_micros BIGINT NOT NULL DEFAULT 0 CHECK(bonus_total_micros>=0),
    allowance_micros BIGINT NOT NULL DEFAULT 0 CHECK(allowance_micros>=0),
    deduction_micros BIGINT NOT NULL DEFAULT 0 CHECK(deduction_micros>=0),
    net_total_micros BIGINT NOT NULL DEFAULT 0 CHECK(net_total_micros>=0),
    pending_unbind_count INTEGER NOT NULL DEFAULT 0 CHECK(pending_unbind_count>=0),
    missing_fx INTEGER NOT NULL DEFAULT 0 CHECK(missing_fx IN (0,1)),
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','verified','paid')),
    note TEXT NOT NULL DEFAULT '',
    verified_by INTEGER REFERENCES users(id),
    verified_at TIMESTAMP,
    paid_by INTEGER REFERENCES users(id),
    paid_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    FOREIGN KEY(team_id, period_id) REFERENCES payroll_periods(team_id, id),
    UNIQUE(period_id, profile_id),
    UNIQUE(team_id, id)
);
CREATE TABLE IF NOT EXISTS payroll_daily_items (
    id TEXT PRIMARY KEY,
    team_id INTEGER NOT NULL REFERENCES users(id),
    entry_id TEXT NOT NULL,
    period_id TEXT NOT NULL,
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL,
    bound INTEGER NOT NULL DEFAULT 0 CHECK(bound IN (0,1)),
    account_username TEXT NOT NULL DEFAULT '',
    client_code TEXT NOT NULL DEFAULT '',
    stage_id TEXT,
    stage_code TEXT NOT NULL DEFAULT '',
    unbound_today INTEGER NOT NULL DEFAULT 0 CHECK(unbound_today IN (0,1)),
    unbind_time_ve TEXT NOT NULL DEFAULT '',
    unbind_ruling TEXT NOT NULL DEFAULT 'none' CHECK(unbind_ruling IN ('none','half','full','pending')),
    rate_micros BIGINT NOT NULL DEFAULT 0 CHECK(rate_micros>=0),
    base_micros BIGINT NOT NULL DEFAULT 0 CHECK(base_micros>=0),
    bonus_micros BIGINT NOT NULL DEFAULT 0 CHECK(bonus_micros>=0),
    bonus_detail_json TEXT NOT NULL DEFAULT '[]',
    ruled_by INTEGER REFERENCES users(id),
    ruled_at TIMESTAMP,
    updated_at TIMESTAMP NOT NULL,
    FOREIGN KEY(team_id, entry_id) REFERENCES payroll_entries(team_id, id),
    UNIQUE(entry_id, work_date_ve)
);
CREATE INDEX IF NOT EXISTS payroll_entries_profile ON payroll_entries(profile_id, created_at DESC);
INSERT INTO module_migrations(module,version,applied_at) VALUES ('payroll',1,CURRENT_TIMESTAMP)
 ON CONFLICT(module,version) DO NOTHING;
-- END PAYROLL
REVOKE ALL ON payroll_daily_rates, payroll_fx_rates, payroll_periods, payroll_entries, payroll_daily_items FROM PUBLIC, sms_runtime;
GRANT SELECT, INSERT, UPDATE ON payroll_daily_rates, payroll_fx_rates, payroll_periods, payroll_entries, payroll_daily_items TO sms_runtime;
-- BEGIN PAYROLL CONTRACT
DO $contract$
DECLARE r record; obj regclass; priv text;
BEGIN
 IF (SELECT max(version) FROM module_migrations WHERE module='staff') IS DISTINCT FROM 3
 OR (SELECT max(version) FROM module_migrations WHERE module='cases') IS DISTINCT FROM 2
 OR (SELECT max(version) FROM module_migrations WHERE module='payroll') IS DISTINCT FROM 1
 THEN RAISE EXCEPTION 'Invalid payroll dependencies or version'; END IF;
 IF has_schema_privilege('sms_runtime',current_schema(),'CREATE') OR has_database_privilege('sms_runtime',current_database(),'CREATE')
 THEN RAISE EXCEPTION 'Excess runtime privileges'; END IF;
 FOR r IN SELECT * FROM (VALUES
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
 ('payroll_fx_rates',
    ARRAY[
      'id:text!',
      'team_id:integer!',
      'from_currency:text!',
      'to_currency:text!',
      'rate_micros:bigint!',
      'updated_by:integer!',
      'updated_at:timestamp without time zone!'],
    ARRAY[
      'PRIMARY KEY (id)',
      'FOREIGN KEY (team_id) REFERENCES users(id)',
      'FOREIGN KEY (updated_by) REFERENCES users(id)',
      'UNIQUE (team_id, from_currency, to_currency)']),
 ('payroll_periods',
    ARRAY[
      'id:text!',
      'team_id:integer!',
      'cycle_type:text!',
      'period_key:text!',
      'date_from:text!',
      'date_to:text!',
      'created_by:integer!',
      'created_at:timestamp without time zone!',
      'updated_at:timestamp without time zone!'],
    ARRAY[
      'PRIMARY KEY (id)',
      'FOREIGN KEY (team_id) REFERENCES users(id)',
      'FOREIGN KEY (created_by) REFERENCES users(id)',
      'UNIQUE (team_id, cycle_type, date_from, date_to)',
      'UNIQUE (team_id, id)']),
 ('payroll_entries',
    ARRAY[
      'id:text!',
      'team_id:integer!',
      'period_id:text!',
      'profile_id:text!',
      'lead_id:integer',
      'country:text!',
      'currency:text!',
      'payable_days_halves:integer!',
      'base_total_micros:bigint!',
      'bonus_total_micros:bigint!',
      'allowance_micros:bigint!',
      'deduction_micros:bigint!',
      'net_total_micros:bigint!',
      'pending_unbind_count:integer!',
      'missing_fx:integer!',
      'status:text!',
      'note:text!',
      'verified_by:integer',
      'verified_at:timestamp without time zone',
      'paid_by:integer',
      'paid_at:timestamp without time zone',
      'created_at:timestamp without time zone!',
      'updated_at:timestamp without time zone!'],
    ARRAY[
      'PRIMARY KEY (id)',
      'FOREIGN KEY (team_id) REFERENCES users(id)',
      'FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)',
      'FOREIGN KEY (lead_id) REFERENCES users(id)',
      'FOREIGN KEY (verified_by) REFERENCES users(id)',
      'FOREIGN KEY (paid_by) REFERENCES users(id)',
      'FOREIGN KEY (team_id, period_id) REFERENCES payroll_periods(team_id, id)',
      'UNIQUE (period_id, profile_id)',
      'UNIQUE (team_id, id)']),
 ('payroll_daily_items',
    ARRAY[
      'id:text!',
      'team_id:integer!',
      'entry_id:text!',
      'period_id:text!',
      'profile_id:text!',
      'work_date_ve:text!',
      'bound:integer!',
      'account_username:text!',
      'client_code:text!',
      'stage_id:text',
      'stage_code:text!',
      'unbound_today:integer!',
      'unbind_time_ve:text!',
      'unbind_ruling:text!',
      'rate_micros:bigint!',
      'base_micros:bigint!',
      'bonus_micros:bigint!',
      'bonus_detail_json:text!',
      'ruled_by:integer',
      'ruled_at:timestamp without time zone',
      'updated_at:timestamp without time zone!'],
    ARRAY[
      'PRIMARY KEY (id)',
      'FOREIGN KEY (team_id) REFERENCES users(id)',
      'FOREIGN KEY (profile_id) REFERENCES staff_profiles(id)',
      'FOREIGN KEY (ruled_by) REFERENCES users(id)',
      'FOREIGN KEY (team_id, entry_id) REFERENCES payroll_entries(team_id, id)',
      'UNIQUE (entry_id, work_date_ve)'])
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
 IF NOT EXISTS (SELECT FROM pg_index WHERE indexrelid=to_regclass('payroll_entries_profile')
     AND indrelid='payroll_entries'::regclass AND indisvalid AND indisready AND indpred IS NULL
     AND pg_get_indexdef(indexrelid) LIKE '% USING btree (profile_id, created_at DESC)')
 THEN RAISE EXCEPTION 'Invalid payroll profile index'; END IF;
END $contract$;
-- END PAYROLL CONTRACT
COMMIT;
