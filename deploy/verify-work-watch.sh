#!/usr/bin/env bash
# No requests to suppliers, no session changes or test writes.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
target=${1:?commit required}
test "$(git rev-parse HEAD)" = "$target"
bash deploy/verify-release.sh "$target"
docker compose exec -T app python -B - --report < scripts/audit_lead_release.py
docker compose exec -T db psql -X -P pager=off -v ON_ERROR_STOP=1 -U sms_user -d sms_platform <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='30s';
SELECT current_setting('transaction_read_only'), CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS now_ve;
SELECT count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config \gset
\if :paused
\echo '邮箱暂停'
\else
SELECT 1/0;
\endif
SELECT phase,count(*) FROM work_watch GROUP BY phase;
SELECT kind,count(*) AS events,count(recovered) AS closed FROM work_event GROUP BY kind;
SELECT count(*) AS notifications,count(*) FILTER(WHERE seen IS NULL) AS unread FROM work_inbox;
SELECT country, max(through_utc) - interval '4 hours' AS coverage_ve FROM infinity_progress GROUP BY country;
SELECT count(*)=0 AS valid FROM work_event WHERE
  (kind='idle' AND issued-anchor<360000) OR (kind='lost' AND issued-anchor<180000)
  OR recovered<anchor \gset
\if :valid
\echo '未发现提前预警或异常离线区间'
\else
SELECT 1/0;
\endif
ROLLBACK;
SQL
for timer in sms-infinity sms-work-watch; do
    cmp "deploy/$timer.timer" "/etc/systemd/system/$timer.timer"
    systemctl is-enabled "$timer.timer"
    systemctl is-active "$timer.timer"
    systemctl show "$timer.service" -p Result -p ExecMainStatus -p ExecMainExitTimestamp
done
cmp deploy/sms-work-watch.service /etc/systemd/system/sms-work-watch.service
systemctl list-timers sms-{work-watch,infinity}.timer --no-pager
docker compose ps
