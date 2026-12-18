#!/usr/bin/env bash
# No requests to suppliers, no session changes or test writes.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
target=${1:?commit required}
test "$(git rev-parse HEAD)" = "$target"
bash deploy/verify-release.sh "$target"
for file in scripts/idle_intervals.py scripts/audit_overview_scope.py; do
    ref=$(git show "$target:$file" | sha256sum | cut -d' ' -f1)
    actual=$(docker compose exec -T app sha256sum "/app/$file" | cut -d' ' -f1)
    test "$ref" = "$actual"
done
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
SELECT count(*)=2 AS indexed FROM pg_indexes WHERE schemaname='public'
  AND indexname IN ('work_inbox_unread','work_event_open') \gset
\if :indexed
\echo '监控索引存在'
\else
SELECT 1/0;
\endif
SELECT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid='work_event'::regclass
    AND conname='work_event_kind_check' AND pg_get_constraintdef(oid) LIKE '%idle_notice%'
    AND pg_get_constraintdef(oid) LIKE '%idle_warning%') AS tiers_ready \gset
\if :tiers_ready
\echo '两级事件类型已支持'
\else
DO $$ BEGIN RAISE EXCEPTION 'Missing work_event tiers'; END $$;
\endif
SELECT team,kind,count(*) AS events,
       round(min(issued-anchor)/60000.0,2) AS min_minutes,
       count(*) FILTER (WHERE kind='idle_warning') AS new_formal_warnings
FROM work_event WHERE kind IN ('idle_notice','idle_warning') GROUP BY team,kind ORDER BY team,kind;
SELECT team, count(*) AS activity_marks FROM work_activity_mark
WHERE at_ms >= extract(epoch FROM now()-interval '24 hours')*1000 GROUP BY team;
SELECT phase,count(*) FROM work_watch GROUP BY phase;
SELECT kind,count(*) AS events,count(recovered) AS closed FROM work_event GROUP BY kind;
SELECT count(*) AS notifications,count(*) FILTER(WHERE seen IS NULL) AS unread FROM work_inbox;
SELECT country, max(through_utc) - interval '4 hours' AS coverage_ve FROM infinity_progress GROUP BY country;
SELECT count(*)=0 AS valid FROM work_event WHERE
  (kind IN ('idle','idle_notice') AND issued-anchor<360000) OR (kind='idle_warning' AND issued-anchor<780000) OR (kind='lost' AND issued-anchor<180000)
  OR (kind='lunch_late' AND issued-anchor<=4200000)
  OR recovered<anchor \gset
\if :valid
\echo '未发现提前预警或异常离线区间'
\else
SELECT 1/0;
\endif
ROLLBACK;
SQL
cmp deploy/sms-infinity.timer /etc/systemd/system/sms-infinity.timer
cmp deploy/sms-work-watch.service /etc/systemd/system/sms-work-watch.service
systemctl is-enabled sms-infinity.timer sms-work-watch.service
systemctl is-active sms-infinity.timer
systemctl is-active sms-work-watch.service
if systemctl is-active --quiet sms-work-watch.timer; then echo "旧定时器仍在运行"; exit 1; fi
systemctl list-timers sms-infinity.timer --no-pager
systemctl show sms-work-watch.service -p NRestarts -p ActiveEnterTimestamp
docker compose exec -T nginx grep -F 'combined if=$watch_log' /etc/nginx/conf.d/default.conf
test "$(docker inspect -f '{{.Image}}' sms-work-watch)" = "$(docker inspect -f '{{.Image}}' sms-platform-app)"
docker exec sms-work-watch python -B -c '
import os,time
age=time.time()-os.stat("/tmp/work-scan.ok").st_mtime
print("最近一次监控扫描距今秒数",round(age,1))
if not 0<=age<90: raise SystemExit("扫描超时")
'
docker compose exec -T app python -B -c '
import fcntl,os
with open(os.path.join(os.environ["WATCH_STATE_DIR"],"scanner.lock"),"rb") as f:
    try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: print("常驻监控已持有共享卷锁")
    else: raise SystemExit("监控未持锁")
'
docker inspect --format '应用日志轮换 {{json .HostConfig.LogConfig}}' sms-platform-app
docker compose ps
limits=$(docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.CpuShares}} {{.HostConfig.OomScoreAdj}}' sms-work-watch)
echo "监控容器 NanoCPUs / 内存字节 / CPU 权重 / OOM 调整值 $limits"
test "$limits" = "500000000 402653184 128 500"
