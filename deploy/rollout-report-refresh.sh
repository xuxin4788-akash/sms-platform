#!/usr/bin/env bash
# Manual cutover for the existing, paused-mail Compose deployment.
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."
target=${1:?target commit required}
test "$PWD" = /opt/sms-platform
test "$EUID" = 0
test "$(git rev-parse HEAD)" = "$target"
git diff --quiet HEAD --
systemd-analyze verify deploy/sms-infinity.{service,timer}
systemctl is-active sms-infinity.timer
# Allow any in-flight sync to complete before replacing the container.
systemctl stop sms-infinity.timer
trap 'systemctl start sms-infinity.timer' EXIT
while [[ $(systemctl show sms-infinity.service -p ActiveState --value) =~ ^(activating|active|deactivating)$ ]]; do
    echo "等待正在执行的 Infinity 同步完成"
    sleep 5
done
bash deploy/rollout-sms-audit.sh "$target"
install -m 644 deploy/sms-infinity.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sms-infinity.timer
trap - EXIT
systemctl is-active sms-infinity.timer
systemctl show sms-infinity.timer -p TimersMonotonic
systemctl list-timers sms-infinity.timer --no-pager
docker compose exec -T db sh -ec 'psql -X -P pager=off -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
SELECT country, through_utc - interval '4 hours' AS through_ve,
       round(extract(epoch FROM (now() AT TIME ZONE 'UTC' - through_utc))/60,1) AS lag_minutes
FROM infinity_progress ORDER BY country;
SELECT provider,is_active,unit_price FROM email_config;
ROLLBACK;
SQL
