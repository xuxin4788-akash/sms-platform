#!/usr/bin/env bash
# Run with PostgreSQL 16 tools on PATH. Only the disposable local socket is used.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="${PWD}${PYTHONPATH:+:$PYTHONPATH}"
umask 077
tmp=$(mktemp -d)
unset PGSERVICE PGHOSTADDR PGOPTIONS PGSERVICEFILE
export PGHOST="$tmp" PGDATABASE=sms_platform PGUSER=sms_user PGPORT=56371
initdb -U sms_user -A trust -E UTF8 -D "$tmp/db" >/dev/null
pg_ctl -D "$tmp/db" -l "$tmp/log" -o "-k $tmp -h '' -p $PGPORT" start
trap 'pg_ctl -D "$tmp/db" stop && rm -rf -- "$tmp"' EXIT
createdb sms_platform
query() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
query <<'SQL'
CREATE ROLE sms_runtime LOGIN;
CREATE TABLE users (id INTEGER PRIMARY KEY);
INSERT INTO users VALUES (1);
SQL
for pass in 1 2; do query <deploy/install-staff.sql; done
expected_ver=$(python - <<'END'
import re
from pathlib import Path

sql = Path('deploy/install-staff.sql').read_text()
versions = re.findall(r"INSERT\s+INTO\s+module_migrations\s*\(module,\s*version[^)]*\)\s*VALUES\s*\('staff',\s*(\d+)", sql, re.I)
print(max(map(int, versions)))
END
)
[[ $(query -c "SELECT count(*), max(version) FROM module_migrations WHERE module='staff'") == "${expected_ver}|${expected_ver}" ]]
contract() {
    python -c 'from staff.schema import contract; print(contract())' |
        PGOPTIONS='-c default_transaction_read_only=on' query -U sms_runtime
}
contract
# Recreate the v9 boundary, then upgrade twice with real runtime privileges.
query -c "DROP TABLE staff_bind_requests; DELETE FROM module_migrations WHERE module='staff' AND version>=10"
[[ $(query -c "SELECT max(version) FROM module_migrations WHERE module='staff'") == 9 ]]
for pass in 1 2; do query <deploy/install-staff.sql; contract; done
query -c 'GRANT DELETE ON staff_bind_requests TO sms_runtime'
if contract 2>"$tmp/error"; then exit 1; fi
query -c 'REVOKE DELETE ON staff_bind_requests FROM sms_runtime; DROP INDEX staff_bind_req_account'
if contract 2>"$tmp/error"; then exit 1; fi
query <deploy/install-staff.sql
contract
# Emulate a v2 database that already contains a pending application.
query <<'SQL'
ALTER TABLE staff_profiles DROP COLUMN email, DROP COLUMN first_names, DROP COLUMN last_names,
 DROP COLUMN residence_state, DROP COLUMN power_backup, DROP COLUMN power_backup_other,
 DROP COLUMN age, DROP COLUMN avail_9_to_6, DROP COLUMN has_stable_internet,
 DROP COLUMN has_android, DROP COLUMN has_computer, ALTER COLUMN contact_phone DROP DEFAULT;
INSERT INTO staff_profiles(id,full_name,enabled,created_by,created_at,stage,revision,recruiter_id)
 VALUES ('early','Test',0,1,CURRENT_TIMESTAMP,'hr_review',4,1);
SQL
if contract 2>"$tmp/error"; then exit 1; fi
for pass in 1 2; do query <deploy/install-staff.sql; done
contract
[[ $(query -c "SELECT stage,revision,recruiter_id,email,age FROM staff_profiles WHERE id='early'") == 'hr_review|4|1||' ]]
# Exercise a v1 upgrade with real child references and existing numbers.
createdb fresh
query -d fresh -c 'CREATE TABLE users(id INTEGER PRIMARY KEY)'
# Switch the disposable databases, keeping the installer guard intact.
query -d postgres -c 'ALTER DATABASE sms_platform RENAME TO initial'
query -d postgres -c 'ALTER DATABASE fresh RENAME TO sms_platform'
query <<'SQL'
INSERT INTO users VALUES (1);
CREATE TABLE module_migrations(module TEXT,version INTEGER,applied_at timestamp DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(module,version));
INSERT INTO module_migrations(module,version) VALUES ('staff',1);
CREATE TABLE staff_profiles(id TEXT PRIMARY KEY,number TEXT NOT NULL UNIQUE,full_name TEXT NOT NULL,
 team_id INTEGER NOT NULL REFERENCES users(id),lead_id INTEGER REFERENCES users(id),
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),revision INTEGER NOT NULL DEFAULT 1,
 created_by INTEGER NOT NULL REFERENCES users(id),created_at TIMESTAMP NOT NULL);
INSERT INTO staff_profiles VALUES ('old','A','Old',1,NULL,1,7,1,CURRENT_TIMESTAMP);
CREATE TABLE staff_documents(profile_id TEXT REFERENCES staff_profiles(id),field TEXT,ciphertext TEXT,version TEXT,PRIMARY KEY(profile_id,field));
INSERT INTO staff_documents VALUES ('old','identity','fixture','v1');
SQL
for pass in 1 2; do query <deploy/install-staff.sql; done
contract
[[ $(query -c "SELECT stage,number,revision,ciphertext FROM staff_profiles JOIN staff_documents ON profile_id=id") == 'confirmed|A|7|fixture' ]]
query -d postgres -c 'ALTER DATABASE sms_platform RENAME TO upgraded'
query -d postgres -c 'ALTER DATABASE initial RENAME TO sms_platform'
query -c 'GRANT UPDATE ON staff_review_log TO sms_runtime'
if contract 2>"$tmp/error"; then exit 1; fi
query -c 'REVOKE UPDATE ON staff_review_log FROM sms_runtime'
query -c 'GRANT DELETE ON staff_profiles TO sms_runtime'
if contract 2>"$tmp/error"; then exit 1; fi
grep -q 'privilege mismatch' "$tmp/error"
query -c 'REVOKE DELETE ON staff_profiles FROM sms_runtime; DROP INDEX staff_slot'
if contract 2>"$tmp/error"; then exit 1; fi
grep -q 'Missing staff uniqueness' "$tmp/error"
query <deploy/install-staff.sql
contract
export STAFF_DOCUMENT_KEY=$(python -c 'import secrets;print(secrets.token_hex(32))')
query -U sms_runtime -c "INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at) VALUES ('p','T','Test',1,1,1,CURRENT_TIMESTAMP)"
query <<'SQL'
DELETE FROM module_migrations WHERE module='staff' AND version=11;
ALTER TABLE staff_duty_schedules DROP CONSTRAINT staff_duty_schedules_status_check, ADD CHECK(status IN ('duty','off'));
ALTER TABLE staff_duty_change_requests DROP CONSTRAINT staff_duty_change_requests_previous_status_check,
 DROP CONSTRAINT staff_duty_change_requests_requested_status_check,
 ADD CHECK(previous_status IN ('duty','off')), ADD CHECK(requested_status IN ('duty','off'));
INSERT INTO staff_duty_schedules VALUES(1,'p','2027-01-01','off',1,now());
INSERT INTO staff_duty_change_requests VALUES('req',1,'p',1,'2027-01-01',NULL,'duty','change','pending',1,now());
SQL
for pass in 1 2; do query <deploy/install-staff.sql; contract; done
[[ $(query -c "SELECT s.status,r.previous_status IS NULL,r.requested_status FROM staff_duty_schedules s JOIN staff_duty_change_requests r USING(profile_id)") == 'off|t|duty' ]]
query -U sms_runtime -c "UPDATE staff_duty_schedules SET status='absent'; UPDATE staff_duty_change_requests SET previous_status='absent',requested_status='absent'"
query -c 'GRANT TRUNCATE ON staff_duty_schedules TO sms_runtime'
if contract 2>"$tmp/error"; then exit 1; fi
query -c 'REVOKE TRUNCATE ON staff_duty_schedules FROM sms_runtime; ALTER TABLE staff_duty_schedules DROP CONSTRAINT staff_duty_schedules_status_check'
if contract 2>"$tmp/error"; then exit 1; fi
query <deploy/install-staff.sql
contract
python - <<'PY' | query -U sms_runtime -c 'COPY staff_documents(profile_id,field,ciphertext,version) FROM STDIN'
from io import BytesIO
from PIL import Image
from staff.crypto import cipher,encrypt
jpeg=BytesIO()
Image.new('RGB',(16,16)).save(jpeg,'JPEG')
for field in ('identity','portrait','front','back'):
    data=b'TEST-123' if field=='identity' else jpeg.getvalue()
    print('p',field,encrypt(cipher(),'p',field,data),'1',sep='\t')
PY
createdb restored
pg_dump -Fc | pg_restore --exit-on-error --no-owner --no-acl -d restored
restore_fields() {
    query -d restored -c 'COPY (SELECT profile_id,field,ciphertext FROM staff_documents) TO STDOUT'
}
restore_fields | python -B -m staff.crypto 4
if restore_fields | STAFF_DOCUMENT_KEY="" python -B -m staff.crypto 4 2>"$tmp/error"; then exit 1; fi
grep -q '证件恢复核查失败' "$tmp/error"
echo "Staff migration, runtime permissions and encrypted restore OK"
# Exercise the production guard with synthetic data only in this disposable cluster.
query <<'SQL'
CREATE TABLE email_config(provider text,is_active boolean);
INSERT INTO email_config VALUES ('ses',false);
CREATE TABLE email_records(status text,billed_micros bigint);
CREATE TABLE system_settings(key text,value text);
INSERT INTO system_settings VALUES ('sms_billing_rule_version','v6-approved-latin-160-spanish-cjk-70');
CREATE TABLE work_presence(beat bigint,exit_ms bigint);
CREATE TABLE sms_records(status text,scheduled_at timestamp);
CREATE TABLE access_grants(id int);
CREATE TABLE business_access(id int);
CREATE TABLE role_permissions(id int);
CREATE TABLE team_config(id int);
CREATE TABLE sms_billing_prices(id int);
CREATE TABLE mail_billing_baseline(id int);
ALTER TABLE users ADD role text, ADD is_active boolean, ADD deleted_at timestamp,
 ADD session_token text, ADD last_login_at text, ADD team_creator_id int, ADD permissions text, ADD daily_limit int;
SQL
query -v quiet=true <deploy/staff-snapshot.sql >/dev/null
blocked() {
    # Fixture and guard share a transaction which is rolled back on disconnect.
    if { echo "BEGIN; $1;"; sed '/^BEGIN ISOLATION/d' deploy/staff-snapshot.sql; } |
       query -v quiet=true >"$tmp/error" 2>&1; then exit 1; fi
    grep -qF "$2" "$tmp/error"
}
blocked "UPDATE users SET role='team_member',is_active=true,session_token='test',last_login_at=(now()+interval '1 day')::text" 'Staff session'
blocked "INSERT INTO work_presence VALUES (extract(epoch FROM now())*1000,NULL)" 'heartbeat active'
blocked "UPDATE email_config SET is_active=true" 'Mail must remain paused'
blocked "UPDATE system_settings SET value='wrong'" 'Unexpected billing fence'
blocked "INSERT INTO sms_records VALUES ('pending',NULL)" 'SMS pending'
blocked "INSERT INTO sms_records VALUES ('scheduled',now())" 'scheduled soon'
echo "Busy, mail and billing guards OK"
for pass in 1 2; do query <deploy/install-cases.sql; done
cases_contract() {
    python -c 'from cases.schema import contract; print(contract())' |
        PGOPTIONS='-c default_transaction_read_only=on' query -U sms_runtime
}
cases_contract
# Restore a v5 database with a live, undated bonus before upgrading twice.
query <<'SQL'
DROP TABLE case_bonus_day_overrides;
DROP TRIGGER case_rule_frozen ON case_rule_versions;
ALTER TABLE case_rule_versions DROP COLUMN effective_from;
CREATE TRIGGER case_rule_frozen BEFORE UPDATE OF id,team_id,client_id,version,kind,name,spec_json,created_by,created_at
 ON case_rule_versions FOR EACH ROW EXECUTE FUNCTION case_rule_immutable();
DELETE FROM module_migrations WHERE module='cases' AND version=6;
INSERT INTO case_rule_versions(id,team_id,kind,version,name,spec_json,is_active,created_by,created_at)
 VALUES ('v5',1,'bonus_tiers',2,'Before','{}',FALSE,1,CURRENT_TIMESTAMP);
SQL
for pass in 1 2; do query <deploy/install-cases.sql; cases_contract; done
[[ $(query -c "SELECT effective_from FROM case_rule_versions WHERE id='v5'") == '2000-01-01' ]]
query -c 'GRANT DELETE ON case_bonus_day_overrides TO sms_runtime'
if cases_contract 2>"$tmp/error"; then exit 1; fi
query -c 'REVOKE DELETE ON case_bonus_day_overrides FROM sms_runtime'
cases_contract
# Recreate v4 and verify the upgrade, grants and partial uniqueness contract.
query <<'SQL'
DROP TABLE case_daily_summaries;
ALTER TABLE case_import_batches DROP CONSTRAINT case_import_batches_kind_check,
 ADD CHECK(kind IN ('assignment','repayment'));
DELETE FROM module_migrations WHERE module='cases' AND version>=5;
SQL
for pass in 1 2; do query <deploy/install-cases.sql; cases_contract; done
query -c 'GRANT DELETE ON case_daily_summaries TO sms_runtime'
if cases_contract 2>"$tmp/error"; then exit 1; fi
query -c 'REVOKE DELETE ON case_daily_summaries FROM sms_runtime; DROP INDEX case_live_daily_summary'
if cases_contract 2>"$tmp/error"; then exit 1; fi
query <deploy/install-cases.sql
cases_contract
# Reproduce the v3 index on an existing database, including a live rule.
query <<'SQL'
DROP INDEX case_live_rule;
CREATE UNIQUE INDEX case_live_rule ON case_rule_versions(team_id,coalesce(client_id,''),kind) WHERE is_active;
INSERT INTO case_rule_versions(id,team_id,kind,version,name,spec_json,effective_from,is_active,created_by,created_at)
 VALUES ('historic',1,'bonus_tiers',1,'Historic','{}','2000-01-01',TRUE,1,CURRENT_TIMESTAMP);
SQL
if cases_contract 2>"$tmp/error"; then exit 1; fi
grep -q 'Invalid case_live_rule' "$tmp/error"
query -c "DELETE FROM module_migrations WHERE module='cases' AND version>=4"
query <deploy/install-payroll.sql
for pass in 1 2; do
    query <deploy/install-cases.sql
    cases_contract
    python -c 'from payroll.schema import contract; print(contract())' |
        PGOPTIONS='-c default_transaction_read_only=on' query -U sms_runtime
done
[[ $(query -c "SELECT count(*),max(version) FROM module_migrations WHERE module='cases'") == '6|6' ]]
[[ $(query -c "SELECT name,is_active FROM case_rule_versions WHERE id='historic'") == 'Historic|t' ]]
payroll_contract() {
    python -c 'from payroll.schema import contract; print(contract())' |
        PGOPTIONS='-c default_transaction_read_only=on' query -U sms_runtime
}
query <<'SQL'
DELETE FROM module_migrations WHERE module='payroll' AND version=4;
ALTER TABLE payroll_unbind_rulings DROP COLUMN custom_base_micros;
INSERT INTO payroll_unbind_rulings VALUES('half',1,'p','2027-01-01','half',1,now());
SQL
for pass in 1 2; do query <deploy/install-payroll.sql; payroll_contract; done
[[ $(query -c "SELECT ruling,custom_base_micros IS NULL FROM payroll_unbind_rulings") == 'half|t' ]]
query -U sms_runtime -c 'UPDATE payroll_unbind_rulings SET custom_base_micros=0'
for bad in 'custom_base_micros=-1' "ruling='full'"; do
    if query -U sms_runtime -c "UPDATE payroll_unbind_rulings SET $bad" 2>"$tmp/error"; then exit 1; fi
    grep -q 'check constraint' "$tmp/error"
done
query -c 'GRANT DELETE ON payroll_unbind_rulings TO sms_runtime'
if payroll_contract 2>"$tmp/error"; then exit 1; fi
query -c 'REVOKE DELETE ON payroll_unbind_rulings FROM sms_runtime; ALTER TABLE payroll_unbind_rulings DROP CONSTRAINT payroll_half_only'
if payroll_contract 2>"$tmp/error"; then exit 1; fi
query <deploy/install-payroll.sql
payroll_contract
echo "Cases v6 and payroll v4 runtime contracts OK"
for pass in 1 2; do query <deploy/install-desktop.sql; done
python -c 'from desktop_watch.schema import contract; print(contract())' |
    PGOPTIONS='-c default_transaction_read_only=on' query -U sms_runtime
contract
echo "Staff v11 and desktop v1 runtime contracts OK"
