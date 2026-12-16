#!/bin/bash
set -Eeuo pipefail
trap 'rc=$?; echo "Release stopped at line $LINENO, exit $rc" >&2; exit "$rc"' ERR
umask 022
cd "$(dirname "$0")/.."
target=${1:?full commit required}
case "${2:-}" in
    ""|--resume-after-schema) ;;
    *) echo 'Unknown release option' >&2; exit 2 ;;
esac
test "$(git rev-parse HEAD)" = "$target"
git diff --quiet HEAD --
exec 9>/run/sms-route-deploy.lock
flock -n 9
python3 deploy/runtime-db.py check
psql_db() {
    docker compose exec -T db psql -X -P pager=off -v ON_ERROR_STOP=1 -U sms_user -d sms_platform
}
echo '1. Build application only'
docker compose build app
if [[ ${2:-} == --resume-after-schema ]]; then
    echo '2. Schema already committed. Run read-only checks before switching app.'
else
echo '2. Validate paused mail, existing rates and history fence. Add nullable snapshot fields.'
# Generate both attempt views with the same SQL as both test backends, without importing app.
sql=$(python3 -B - <<'PY'
import sms_billing, sms_audit
for name, kind in sms_billing.COLUMNS:
    print(f'ALTER TABLE sms_records ADD COLUMN IF NOT EXISTS {name} {kind};')
print(sms_audit.GUARD+';')
print('GRANT SELECT, INSERT, UPDATE ON sms_channel_guard TO sms_runtime;')
sms_billing.install_views(lambda sql: print(sql+';'), True)
print('GRANT SELECT ON sms_attempts TO sms_runtime;')
print('GRANT SELECT ON sms_billed_attempts TO sms_runtime;')
PY
)
{
    echo 'BEGIN;'
    cat deploy/route-price-guard.sql
    echo "$sql"
    echo 'COMMIT;'
} | psql_db
fi
echo '3. Verify configuration before restarting application'
psql_db < deploy/verify-route-prices.sql
psql_db < deploy/verify-sms-charges.sql
docker compose up -d --no-deps --no-build --pull never --force-recreate app
python3 deploy/runtime-db.py check
docker compose exec -T nginx nginx -t
docker compose exec -T nginx nginx -s reload
sleep 2
bash deploy/verify-release.sh "$target"
docker compose exec -T app python -B app.py audit-routes
psql_db < deploy/verify-route-prices.sql
psql_db < deploy/verify-sms-charges.sql
docker compose ps
echo 'Release verified. No test SMS submitted.'
