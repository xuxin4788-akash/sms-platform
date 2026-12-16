#!/usr/bin/env bash
# Manual release for the existing restricted PostgreSQL installation.
set -Eeuo pipefail
umask 022
cd "$(dirname "$0")/.."
target=${1:?target commit required}
test "$(git rev-parse HEAD)" = "$target"
test -f docker-compose.override.yml
db_read() {
    docker compose exec -T db sh -ec 'psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
}
snapshot() {
    db_read <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='30s';
SELECT 1 AS ok WHERE EXISTS(SELECT 1 FROM email_config)
 AND NOT EXISTS(SELECT 1 FROM email_config WHERE is_active IS DISTINCT FROM false)
 AND EXISTS(SELECT 1 FROM sms_api_configs WHERE id=1 AND is_active
    AND lower(domain)='sg-msg.infin8linx.com' AND length(trim(spid))>0 AND length(trim(api_pwd))>0
    AND length(trim(sender_name))>0 AND unit_price=0.004
    AND (lower(country)='mx' OR (coalesce(country,'')='' AND lower(name)='mexico'))
    AND sms_format='00' AND coalesce(sms_prefix,'')='')
\gset check_
SELECT md5(string_agg(id::text||'/'||xmin::text,',' ORDER BY id)) FROM sms_api_configs;
SELECT md5(string_agg(uid::text||'/'||xmin::text,',' ORDER BY uid)) FROM business_access;
SELECT md5(string_agg(country||'/'||xmin::text,',' ORDER BY country)) FROM sms_billing_prices;
SELECT md5(pg_get_viewdef('sms_attempts'::regclass));
ROLLBACK;
SQL
}
echo '核对邮箱暂停、墨西哥 00 前缀及配置版本'
before=$(snapshot)
test -n "$before"
# Persist one independent encryption key across image/container replacements.
test -z "${EXTENSION_KEY+x}"
test -f .env && test ! -L .env || exit 1
chmod 600 .env
if ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?EXTENSION_KEY[[:space:]]*=' .env; then
    test "$(db_read <<<"SELECT to_regclass('public.extension_secrets') IS NULL")" = t || {
        echo '分机密钥缺失，请先从安全备份恢复 .env 中的 EXTENSION_KEY'; exit 1;
    }
    python3 -c 'import secrets; print("\nEXTENSION_KEY="+secrets.token_hex(32))' >> .env
fi
docker compose config --format json | python3 -c 'import json,re,sys
if not re.fullmatch("[0-9a-f]{64}",json.load(sys.stdin)["services"]["app"]["environment"]["EXTENSION_KEY"]): sys.exit("分机密钥格式错误")'
SMS_BUILD_REPORT_INDEXES=0 bash deploy/rollout-mail-billing.sh "$target"
after=$(snapshot)
[[ "$before" == "$after" ]] || { echo '配置或计费视图发生变化，请复核，勿重复部署' >&2; exit 1; }
echo '短信通道、业务权限、国家价格和计费视图版本一致'
echo '主机时间同步状态'
ntp=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)
if [[ $ntp == yes ]]; then echo 'NTP 同步正常'; else echo '未确认 NTP 同步，请检查主机时钟'; fi
docker compose exec -T app python -B - <<'PY'
import os, psycopg2, sms_audit
from datetime import datetime
with psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5) as db:
    db.set_session(readonly=True)
    with db.cursor() as cur:
        cur.execute("""SELECT has_table_privilege(current_user,'sms_carrier_audit','SELECT'),
                has_table_privilege(current_user,'sms_carrier_audit','INSERT'),
                has_table_privilege(current_user,'sms_carrier_audit','UPDATE'),
                clock_timestamp() AT TIME ZONE 'UTC'""")
        read,insert,update,clock=cur.fetchone()
        if not (read and insert and update):
            raise RuntimeError("对账表授权不完整")
        delta=abs((datetime.utcnow()-clock).total_seconds())
        print('应用与数据库时差（秒）',round(delta,3))
        if delta>10:
            raise RuntimeError("时差超过 10 秒")
        cur.execute("SELECT id,name,is_active,domain,spid,api_pwd,sms_format FROM sms_api_configs ORDER BY id")
        for row in cur.fetchall():
            cfg=dict(zip([d.name for d in cur.description],row))
            print('通道',cfg['id'],cfg['name'],'格式',cfg['sms_format'],'配置齐全且启用',sms_audit.ready(cfg))
        cur.execute("""SELECT channel_id, count(*), count(carrier_parts),
            count(*) FILTER(WHERE local_parts<>carrier_parts) FROM sms_carrier_audit
            GROUP BY channel_id ORDER BY channel_id""")
        print('新对账记录（通道、任务、可比、不一致）',cur.fetchall())
PY
docker compose ps
echo '短信升级检查完成，未调用供应商'
