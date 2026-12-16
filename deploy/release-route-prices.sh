#!/bin/bash
set -Eeuo pipefail
trap 'rc=$?; echo "Release stopped at line $LINENO, exit $rc" >&2; exit "$rc"' ERR
umask 022
cd "$(dirname "$0")/.."
target=${1:?full commit required}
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
echo '2. Validate paused mail, existing rates and history fence. Add nullable snapshot fields.'
# Generate the private view with the same SQL as both test backends, without importing app.
sql=$(python3 -B - <<'PY'
import sms_billing
for name, kind in sms_billing.COLUMNS:
    print(f'ALTER TABLE sms_records ADD COLUMN IF NOT EXISTS {name} {kind};')
sms_billing.attempt_view(lambda sql: print(sql+';'), True, priced=True)
print('GRANT SELECT ON sms_billed_attempts TO sms_runtime;')
PY
)
{
    echo 'BEGIN;'
    cat deploy/route-price-guard.sql
    echo "$sql"
    echo 'COMMIT;'
} | psql_db
echo '3. Verify configuration before restarting application'
psql_db < deploy/verify-route-prices.sql
docker compose up -d --no-deps --no-build --pull never --force-recreate app
python3 deploy/runtime-db.py check
docker compose exec -T nginx nginx -t
docker compose exec -T nginx nginx -s reload
sleep 2
bash deploy/verify-release.sh "$target"
docker compose exec -T app python -B app.py audit-routes
psql_db < deploy/verify-route-prices.sql
docker compose ps
echo 'Release verified. No test SMS submitted.'
