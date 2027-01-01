-- Owner only. The read-only contract is also executed by sms_runtime.
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='5s';
SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_db'));
DO $requirements$
BEGIN
 IF COALESCE((SELECT max(version) FROM module_migrations WHERE module='staff'),0) NOT IN (9,10,11)
 THEN RAISE EXCEPTION 'Expected staff v9/v10/v11'; END IF;
END $requirements$;

-- BEGIN DESKTOP
CREATE TABLE IF NOT EXISTS desktop_sessions (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    portal_user_id INTEGER NOT NULL REFERENCES users(id),
    team_id INTEGER NOT NULL REFERENCES users(id),
    lead_id INTEGER REFERENCES users(id),
    token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64),
    device_id TEXT NOT NULL,
    app_version TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    last_seen_at TIMESTAMP NOT NULL,
    last_focus_state TEXT NOT NULL DEFAULT 'unknown',
    revoked_at TIMESTAMP,
    revoke_reason TEXT
);
CREATE INDEX IF NOT EXISTS desktop_profile_revoked ON desktop_sessions(profile_id, revoked_at);
CREATE INDEX IF NOT EXISTS desktop_portal_revoked ON desktop_sessions(portal_user_id, revoked_at);
CREATE INDEX IF NOT EXISTS desktop_team_seen ON desktop_sessions(team_id, last_seen_at);
CREATE TABLE IF NOT EXISTS desktop_activity_daily (
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id),
    lead_id INTEGER REFERENCES users(id),
    staff_number TEXT NOT NULL,
    active_sec INTEGER NOT NULL DEFAULT 0,
    idle_sec INTEGER NOT NULL DEFAULT 0,
    unfocused_sec INTEGER NOT NULL DEFAULT 0,
    max_idle_sec INTEGER NOT NULL DEFAULT 0,
    idle_5m_count INTEGER NOT NULL DEFAULT 0,
    idle_10m_count INTEGER NOT NULL DEFAULT 0,
    online_state TEXT NOT NULL,
    focused_state TEXT NOT NULL,
    app_version TEXT NOT NULL,
    first_seen_at TIMESTAMP NOT NULL,
    last_seen_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY(profile_id, work_date_ve)
);
CREATE INDEX IF NOT EXISTS desktop_activity_day ON desktop_activity_daily(work_date_ve, team_id, lead_id);
CREATE TABLE IF NOT EXISTS desktop_site_daily (
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    work_date_ve TEXT NOT NULL,
    host TEXT NOT NULL,
    path_group TEXT NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id),
    lead_id INTEGER REFERENCES users(id),
    visit_count INTEGER NOT NULL DEFAULT 0,
    stay_sec INTEGER NOT NULL DEFAULT 0,
    active_sec INTEGER NOT NULL DEFAULT 0,
    first_seen_at TIMESTAMP NOT NULL,
    last_seen_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY(profile_id, work_date_ve, host, path_group)
);
INSERT INTO module_migrations(module,version) VALUES ('desktop',1) ON CONFLICT(module,version) DO NOTHING;
-- END DESKTOP

REVOKE ALL ON desktop_sessions, desktop_activity_daily, desktop_site_daily FROM PUBLIC, sms_runtime;
GRANT SELECT, INSERT, UPDATE ON desktop_sessions, desktop_activity_daily, desktop_site_daily TO sms_runtime;

-- BEGIN DESKTOP CONTRACT
DO $contract$
DECLARE
 t text;
 spec record;
BEGIN
 IF (SELECT max(version) FROM module_migrations WHERE module='desktop') IS DISTINCT FROM 1
 OR COALESCE((SELECT max(version) FROM module_migrations WHERE module='staff'),0) NOT IN (9,10,11)
 THEN RAISE EXCEPTION 'Expected desktop v1 and staff v9/v10/v11'; END IF;
 FOR spec IN SELECT * FROM (VALUES
    ('desktop_sessions', 'id:text profile_id:text portal_user_id:int4 team_id:int4 lead_id:int4~ token_hash:text device_id:text app_version:text created_at:timestamp last_seen_at:timestamp last_focus_state:text revoked_at:timestamp~ revoke_reason:text~'),
    ('desktop_activity_daily', 'profile_id:text work_date_ve:text team_id:int4 lead_id:int4~ staff_number:text active_sec:int4 idle_sec:int4 unfocused_sec:int4 max_idle_sec:int4 idle_5m_count:int4 idle_10m_count:int4 online_state:text focused_state:text app_version:text first_seen_at:timestamp last_seen_at:timestamp updated_at:timestamp'),
    ('desktop_site_daily', 'profile_id:text work_date_ve:text host:text path_group:text team_id:int4 lead_id:int4~ visit_count:int4 stay_sec:int4 active_sec:int4 first_seen_at:timestamp last_seen_at:timestamp updated_at:timestamp')
 ) AS expected(tbl,cols) LOOP
    t := spec.tbl;
    IF EXISTS (SELECT unnest(string_to_array(spec.cols,' '))
               EXCEPT SELECT a.attname||':'||p.typname||CASE WHEN a.attnotnull THEN '' ELSE '~' END
               FROM pg_attribute a JOIN pg_type p ON p.oid=a.atttypid
               WHERE a.attrelid=t::regclass AND NOT a.attisdropped)
    THEN RAISE EXCEPTION 'Invalid columns on %',t; END IF;
    IF NOT has_table_privilege('sms_runtime',t,'SELECT')
       OR NOT has_table_privilege('sms_runtime',t,'INSERT')
       OR NOT has_table_privilege('sms_runtime',t,'UPDATE')
       OR has_table_privilege('sms_runtime',t,'DELETE,TRUNCATE,REFERENCES,TRIGGER,SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION')
       OR has_any_column_privilege('sms_runtime',t,'REFERENCES')
    THEN RAISE EXCEPTION 'Invalid privileges on %',t; END IF;
    IF EXISTS (
      SELECT 1 FROM unnest(ARRAY['profile_id','team_id','lead_id','portal_user_id']) col
      WHERE (col <> 'portal_user_id' OR t='desktop_sessions') AND NOT EXISTS (
        SELECT 1 FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid=c.conrelid AND c.conkey=ARRAY[a.attnum]
        JOIN pg_attribute b ON b.attrelid=c.confrelid AND c.confkey=ARRAY[b.attnum]
        WHERE c.conrelid=t::regclass AND c.contype='f' AND c.convalidated AND a.attname=col
          AND c.confrelid=(CASE WHEN col='profile_id' THEN 'staff_profiles' ELSE 'users' END)::regclass
          AND b.attname='id' AND c.confdeltype='a'))
    THEN RAISE EXCEPTION 'Invalid foreign keys on %',t; END IF;
 END LOOP;
 FOR spec IN SELECT * FROM (VALUES
    ('desktop_sessions','id','pk'),
    ('desktop_sessions','token_hash','unique'),
    ('desktop_sessions','profile_id revoked_at','index'),
    ('desktop_sessions','portal_user_id revoked_at','index'),
    ('desktop_sessions','team_id last_seen_at','index'),
    ('desktop_activity_daily','profile_id work_date_ve','pk'),
    ('desktop_activity_daily','work_date_ve team_id lead_id','index'),
    ('desktop_site_daily','profile_id work_date_ve host path_group','pk')
 ) AS expected(tbl,cols,kind) LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid=spec.tbl::regclass
      AND i.indisvalid AND i.indisready AND i.indimmediate AND i.indpred IS NULL
      AND i.indisunique=(spec.kind<>'index') AND i.indisprimary=(spec.kind='pk')
      AND ARRAY(SELECT pg_get_indexdef(i.indexrelid,n,true) FROM generate_series(1,i.indnkeyatts) n)
          =string_to_array(spec.cols,' '))
    THEN RAISE EXCEPTION 'Invalid index on % (%)',spec.tbl,spec.cols; END IF;
 END LOOP;
END $contract$;
-- END DESKTOP CONTRACT
COMMIT;
