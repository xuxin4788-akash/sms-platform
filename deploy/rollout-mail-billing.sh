#!/usr/bin/env bash
# One-time manual cutover for the paused, zero-rate runtime installation.
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."
test -f docker-compose.override.yml
test "$(git rev-parse HEAD)" = "${1:?target commit required}"

mail_state() {
    docker compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U sms_user -d sms_platform <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout='120s';
SELECT id, xmin, updated_at FROM email_config
WHERE id=(SELECT min(id) FROM email_config) AND is_active IS FALSE AND unit_price=0
AND NOT EXISTS (SELECT 1 FROM email_records WHERE status='pending')
\gset cfg_
SELECT :'cfg_id', :'cfg_xmin', :'cfg_updated_at', count(*), count(*) FILTER (WHERE status='sent'),
       md5(string_agg(id::text || '/' || xmin::text, ',' ORDER BY id))
FROM email_records;
ROLLBACK;
SQL
}
echo "检查 SMTP 暂停、当前零价和无待发记录，任一条件不满足即停止"
before=$(mail_state)
test -n "$before"
echo "部署前 配置ID|配置版本|更新时间UTC|邮件总数|成功数|记录版本摘要"
echo "$before"
bash deploy/finish-rollout.sh "$1"
after=$(mail_state)
echo "部署后 $after"
[[ "$before" == "$after" ]] || { echo "邮件记录或配置发生变化，请复核，勿重复部署" >&2; exit 1; }
docker compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U sms_user -d sms_platform <<'SQL'
BEGIN READ ONLY;
SELECT micros FROM mail_billing_baseline WHERE id=1 AND micros=0
AND NOT EXISTS (SELECT 1 FROM email_records WHERE billed_micros IS NOT NULL)
\gset baseline_
ROLLBACK;
SQL
echo "SMTP 仍暂停，历史参考价为零，邮件记录版本未变，无历史单价回填"
