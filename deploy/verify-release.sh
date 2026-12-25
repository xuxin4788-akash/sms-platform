#!/usr/bin/env bash
# Read-only checks for the standard production Compose project.
set -euo pipefail
cd "$(dirname "$0")/.."
fail() { echo "验收失败 $*" >&2; exit 1; }
head=$(git rev-parse HEAD)
git merge-base --is-ancestor "${1:-$head}" "$head" || fail "尚未部署目标提交"
echo "检查服务器提交 $head"
[[ -f .env && ! -L .env && $(stat -c '%a' .env) == 600 ]] || fail ".env 权限"
[[ ! -e ../"$(basename "$PWD")"-backup/pending-db-rotation ]] || fail "轮换未结束"
db=$(docker compose ps -q db)
[[ $(docker inspect -f '{{.State.Health.Status}}' "$db") == healthy ]] || fail "数据库未就绪"
[[ -z $(docker port "$db") ]] || fail "数据库存在对外端口"
# Enumerate package files from the release, so missing local files also fail verification.
modules=$(git ls-tree -r --name-only "$head" -- 'core/' 'watch/' 'users/' 'contacts/' 'auth/' 'settings/' 'reports/' 'mailer/' 'voice/' 'sms/' 'cases/' 'deploy/install-cases.sql' 'payroll/' 'deploy/install-payroll.sql' 'staff/' 'database/' 'static/js/staff/' 'deploy/install-staff.sql')
mapfile -t module_files <<< "$modules"
frontend=$(git ls-tree -r --name-only "$head" -- 'static/js/core/' 'static/js/pages/')
mapfile -t frontend_files <<< "$frontend"
for file in "${frontend_files[@]}" app.py cli.py worker.py account_grants.py static/js/staff.js "${module_files[@]}" work_watch.py watch_logging.py gunicorn.conf.py static/js/work-watch.js static/css/work-watch.css report_refresh.py extension_keys.py sms_numbers.py sms_audit.py sms_billing.py infinity_archive.py business_policy.py access_policy.py templates/index.html templates/staff-apply.html templates/capture.html static/css/staff.css static/js/{app,contact-entry,access,mobile,labels,language}.js static/css/style.css static/css/language.css; do
    ref=$(git show "$head:$file" | sha256sum | cut -d' ' -f1)
    [[ $(sha256sum "$file" | cut -d' ' -f1) == "$ref" ]] || fail "工作区 $file"
    service=app
    if [[ $file == static/* ]]; then service=nginx; fi
    actual=$(docker compose exec -T "$service" sha256sum "/app/$file" | cut -d' ' -f1)
    [[ $actual == "$ref" ]] || fail "$service $file"
    if [[ $service == nginx ]]; then
        # Loopback only. Check the served bytes even when the worker cannot read a bind mount.
        served=$(docker compose exec -T nginx curl --noproxy '*' -kfSs --max-time 10             "https://127.0.0.1/$file" | sha256sum | cut -d' ' -f1) || fail "Nginx 无法提供 $file"
        [[ $served == "$ref" ]] || fail "Nginx 响应内容 $file"
    fi
done
mode=$(docker compose exec -T app printenv ENABLE_IN_PROCESS_WORKERS)
if [[ $mode == 0 ]]; then
    systemctl is-active --quiet sms-worker.service || fail "后台任务服务未运行"
    web=$(docker compose ps -q app)
    [[ $(docker inspect -f '{{.Image}}' "$web") == "$(docker inspect -f '{{.Image}}' sms-platform-worker)" ]] || fail "后台任务镜像不一致"
    docker exec -i sms-platform-worker python -B - <<'PY'
import fcntl, os
from pathlib import Path
assert os.environ['SMS_DB_MODE'] == 'runtime' and os.environ['ENABLE_IN_PROCESS_WORKERS'] == '0'
with (Path(os.environ['WATCH_STATE_DIR'])/'background.lock').open() as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('后台进程独占锁正常')
    else:
        raise SystemExit('后台进程未持锁')
PY
elif [[ $mode != 1 ]] || systemctl is-active --quiet sms-worker.service; then
    fail "后台任务启动方式冲突"
else
    echo "兼容模式，后台任务仍由 Web 进程启动"
fi
docker compose exec -T nginx nginx -t
docker compose exec -T nginx nginx -T 2>/dev/null | grep -F -A 3 'location ^~ /api/staff/apply/' | grep -F 'client_max_body_size 12m;' >/dev/null || fail "招聘上传限制未生效"
docker compose exec -T nginx nginx -T 2>/dev/null | grep -F -A 3 'location ^~ /apply/' | grep -F 'access_log off;' >/dev/null || fail "填报页日志保护未生效"
docker compose exec -T nginx nginx -T 2>/dev/null | grep -F '/(api/staff/)?capture/ 0;' >/dev/null || fail "Nginx 缺少拍照链接日志保护"
docker compose exec -T nginx nginx -T 2>/dev/null | grep -F '/api/staff/apply/ 0;' >/dev/null || fail "Nginx 缺少邀请链接日志保护"
docker compose exec -T nginx curl --noproxy '*' -kfSs --max-time 10 https://127.0.0.1/panel | grep 'js/app.js' >/dev/null || fail "Nginx 登录页"
docker compose exec -T app python -B - <<'PY'
import os, urllib.request, psycopg2
with psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5) as conn:
    conn.set_session(readonly=True)
    with conn.cursor() as cur:
        cur.execute('SELECT current_user, rolsuper FROM pg_roles WHERE rolname=current_user')
        role, privileged = cur.fetchone()
        from staff.schema import contract
        cur.execute(contract())
        from cases.schema import contract as cases_contract
        cur.execute(cases_contract())
        from payroll.schema import contract as payroll_contract
        cur.execute(payroll_contract())
        print('工资逐日明细账 v3 契约通过')
        print("分案与回款 v2 权限、规则冻结及去重索引检查通过")
        print("员工档案 v5 版本、字段、权限及唯一约束通过")
        import extension_keys
        extension_keys.cipher()
        cur.execute("SELECT extension_id,ciphertext FROM extension_secrets")
        for ext_id, encrypted in cur:
            extension_keys.reveal(dict(id=ext_id,ciphertext=encrypted))
        print("分机密钥及已保存密码解密检查通过")
        cur.execute("SELECT carrier_parts,local_parts FROM sms_carrier_audit LIMIT 0")
        cur.execute('SELECT quota_country,billed_segments FROM sms_attempts LIMIT 0')
        cur.execute("SELECT billing_country,billing_micros FROM sms_billed_attempts LIMIT 0")
        cur.execute('SELECT subject_id,team_id,capability,resource FROM access_grants LIMIT 0')
        cur.execute('SELECT uid,settings FROM business_access LIMIT 0')
        cur.execute('SELECT call_key,account_id,team_id FROM infinity_cdr LIMIT 0')
        cur.execute('SELECT observed_at FROM infinity_bindings LIMIT 0')
        cur.execute('SELECT through_utc FROM infinity_progress LIMIT 0')
        cur.execute('SELECT billed_micros FROM email_records LIMIT 0')
        cur.execute('SELECT micros FROM mail_billing_baseline WHERE id=1')
        print('历史邮件固定参考单价 USD', cur.fetchone()[0] / 1000000)
        cur.execute('''SELECT count(*), count(*) FILTER (WHERE
            d.role IS DISTINCT FROM 'data_agent' OR m.role IS DISTINCT FROM 'team_member'
            OR t.role IS DISTINCT FROM 'team_admin' OR d.team_creator_id IS DISTINCT FROM a.team_id
            OR m.team_creator_id IS DISTINCT FROM a.team_id OR NOT d.is_active OR NOT m.is_active
            OR NOT t.is_active OR d.deleted_at IS NOT NULL OR m.deleted_at IS NOT NULL OR t.deleted_at IS NOT NULL)
            FROM access_grants a LEFT JOIN users d ON d.id=a.subject_id
            LEFT JOIN users m ON m.id::text=a.resource LEFT JOIN users t ON t.id=a.team_id
            WHERE a.capability LIKE 'read_%' ''')
        grants, invalid = cur.fetchone()
        print('Data Agent 授权项', grants, '归属或状态待复核', invalid)
        cur.execute('''SELECT count(*) FROM business_access b JOIN users u ON u.id=b.uid
            LEFT JOIN extensions e ON e.assigned_to=u.id AND e.extnumber=u.extnumber AND e.country=b.voice_country
            WHERE u.role='team_member' AND u.deleted_at IS NULL AND u.is_active
            AND b.voice_country IS NOT NULL AND e.id IS NULL''')
        missing = cur.fetchone()[0]
        print('已指定国家但分机绑定待复核', missing)
        if invalid or missing:
            print('注意：请在 Control operativo 复核以上配置，未修改数据。')
        print('应用数据库账户',role,'超级用户',privileged)
        if os.environ.get('SMS_DB_MODE') == 'runtime':
            if privileged or role != 'sms_runtime':
                raise SystemExit('运行账户不符合要求')
        elif role == 'sms_user':
            print('待完成：尚未切换受限账户')
        else:
            raise SystemExit('数据库账户不符合预期')
with urllib.request.urlopen('http://127.0.0.1:5000/panel',timeout=8) as response:
    html = response.read()
    if response.status != 200 or any(path not in html for path in
            (b'/static/js/app.js', b'/static/js/access.js', b'/static/css/style.css')):
        raise SystemExit('登录页检查失败')
PY
if [[ -f docker-compose.override.yml ]]; then python3 deploy/runtime-db.py check; fi
[[ $(git rev-parse HEAD) == "$head" ]] || fail "版本发生变化，请重新验收"
echo "版本、静态文件、数据库连接及登录页检查通过"
