#!/usr/bin/env bash
# Manual release for the reviewed production teams only.
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."
test "$PWD" = /opt/sms-platform
test "$(git rev-parse HEAD)" = "${1:?target commit required}"
git diff --quiet HEAD --
database() {
    docker compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U sms_user -d sms_platform "$@"
}
protected_settings() {
    database <<'SQL'
BEGIN READ ONLY;
SELECT md5(string_agg(b.uid || '/' || b.settings, ',' ORDER BY b.uid))
FROM business_access b WHERE b.uid IN (2,17)
HAVING count(*)=2;
ROLLBACK;
SQL
}
before=$(protected_settings)
test -n "$before"
# Existing release path checks paused mail, restores a backup in isolation,
# tests the image, rebuilds app and compares email row versions.
bash deploy/rollout-mail-billing.sh "$1"
database -1 -f - < deploy/restore-team-caps.sql
test "$(protected_settings)" = "$before" || { echo 'AG-MX / AK-MX 配置发生变化，请复核'; exit 1; }
echo 'AG-MX / AK-MX 配置未变'
docker compose exec -T app python -B app.py audit-routes |
    grep -E '^(READ ONLY|team |team/sms|Members checked|review team|quota team/member (121|165) )'
