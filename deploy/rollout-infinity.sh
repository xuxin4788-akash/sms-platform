#!/usr/bin/env bash
# Manual cutover only. The timer fetches CDRs, never code.
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."
test "$PWD" = /opt/sms-platform
test "$EUID" = 0
test "$(git rev-parse HEAD)" = "${1:?target commit required}"
systemd-analyze verify deploy/sms-infinity.{service,timer}
# Reuse the verified backup, runtime migration, paused SMTP and row-version checks.
bash deploy/rollout-mail-billing.sh "$1"
install -m 644 deploy/sms-infinity.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sms-infinity.timer
result=0
systemctl start sms-infinity.service || result=$?
systemctl is-active sms-infinity.timer
systemctl list-timers sms-infinity.timer --no-pager
journalctl -u sms-infinity.service --no-pager -n 16
docker compose exec -T db psql -X -U sms_user -d sms_platform -v ON_ERROR_STOP=1 <<'SQL'
BEGIN READ ONLY;
SELECT is_active,unit_price FROM email_config;
SELECT count(*) AS binding_snapshots FROM infinity_bindings;
SELECT country,first_start - interval '4 hours' AS first_ve,
       through_utc - interval '4 hours' AS through_ve FROM infinity_progress ORDER BY country;
SELECT country,count(*) AS calls,sum(answered) AS answered,sum(seconds) AS seconds,
       count(account_id) AS matched,count(*) FILTER (WHERE binding='unknown') AS no_history,
       count(*) FILTER (WHERE binding='conflict') AS review,
       count(*) FILTER (WHERE binding='unassigned') AS unassigned
FROM infinity_cdr GROUP BY country ORDER BY country;
ROLLBACK;
SQL
if (( result )); then
    echo "首次同步有失败，定时任务会重试，请核查失败国家，无需重新部署" >&2
    exit "$result"
fi
