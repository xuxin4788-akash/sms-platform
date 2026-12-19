#!/usr/bin/env bash
# Run with PostgreSQL 16 tools on PATH. Only the disposable local socket is used.
set -euo pipefail
cd "$(dirname "$0")/.."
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
[[ $(query -c "SELECT count(*) FROM module_migrations WHERE module='staff'") == 1 ]]
contract() {
    python -c 'from staff.schema import contract; print(contract())' |
        PGOPTIONS='-c default_transaction_read_only=on' query -U sms_runtime
}
contract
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
