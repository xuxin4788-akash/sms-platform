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
