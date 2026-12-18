#!/usr/bin/env bash
# Foreground release from the unified production baseline. No migrations.
set -Eeuo pipefail
umask 022
cd /opt/sms-platform
unset COMPOSE_FILE SES_FEEDBACK_TOPICS MAIL_REQUIRE_PERMISSION SES_INBOUND_TOPICS
target=${1:?full commit required}
base=$(git rev-parse HEAD)
live=sms-platform-app
watch=sms-work-watch
trap 'echo "发布停止，第 $LINENO 行，退出码 $?" >&2' ERR
exec 9>>/run/sms-route-deploy.lock
flock -n 9
test "$(git branch --show-current)" = main
test "$base" = 17336b6b53a134c779951fec3adb16ccb668c9c2 || test "$base" = "$target"
test "$(git rev-parse "$target^{commit}")" = "$target"
git merge-base --is-ancestor "$base" "$target"
git diff --quiet HEAD --
git diff --cached --quiet
old=$(docker inspect -f '{{.Image}}' "$live")
test "$old" = "$(docker inspect -f '{{.Image}}' "$watch")"
test "$old" = "$(docker image inspect -f '{{.Id}}' sms-platform-app:latest)"
test "$(stat -c %a .env)" = 600
d=$(mktemp -d /opt/sms-platform-backup/overview-XXXXXXXX)
echo "验收记录 $d"
for file in .env docker-compose.override.yml docker-compose.code.yml; do
    if test -f "$file"; then sha256sum "$file"; fi
done > "$d/config.sha"
mail() {
docker compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U sms_user -d sms_platform <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='90s';
SELECT count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config \gset
\if :paused
SELECT count(*),count(*) FILTER(WHERE status='sent'),count(*) FILTER(WHERE status='pending'),count(*) FILTER(WHERE status='failed'),count(*) FILTER(WHERE status='suppressed'),count(billed_micros) FROM email_records;
\else
SELECT 1/0;
\endif
ROLLBACK;
SQL
}
grants() { docker exec -i "$live" python -B - --report < scripts/audit_lead_release.py; }
config_check() {
    sha256sum --quiet -c "$d/config.sha"
    python3 - <<'PY'
import json,subprocess,sys
def read(*x):
    return json.loads(subprocess.check_output(x))
app=read('docker','compose','config','--format','json')['services']['app']
if app.get('image','sms-platform-app') not in ('sms-platform-app','sms-platform-app:latest'):
    sys.exit('非标准镜像配置')
expected=app['environment']
if expected.get('SMS_DB_MODE')!='runtime':
    sys.exit('数据库模式异常')
for c in read('docker','inspect','sms-platform-app','sms-work-watch'):
    env=dict(x.split('=',1) for x in c['Config']['Env'])
    keys=set(expected)|{k for k in env if k.startswith(('AWS_','SES_','MAIL_','EMAIL_'))}
    if any((env.get(k) or '')!=(expected.get(k) or '') for k in keys):
        sys.exit('容器环境与 Compose 不一致')
    if {m['Destination'] for m in c['Mounts']}!={'/app/logs'}:
        sys.exit('挂载不一致')
PY
}
echo '===== 1. 配置、计费版本及授权预检 ====='
config_check
docker compose exec -T nginx nginx -t
systemctl is-active sms-work-watch.service sms-infinity.timer
version=$(docker compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U sms_user -d sms_platform <<'SQL'
BEGIN READ ONLY;
SELECT value FROM system_settings WHERE key='sms_billing_rule_version';
ROLLBACK;
SQL
)
test "$version" = v6-approved-latin-160-spanish-cjk-70
m=$(mail)
test "$m" = '451122|386408|0|62284|2430|0'
g=$(grants)
[[ "$g" =~ ^[a-f0-9]{64}$ ]]
echo "$g $m" | tee "$d/before"
echo '===== 2. 仅用目标提交构建，隔离数据库回归 ====='
image="sms-local:overview-$target"
git archive "$target" | docker build --label "org.opencontainers.image.revision=$target" -t "$image" -
id=$(docker image inspect -f '{{.Id}}' "$image")
for f in app.py mail_guard.py ses_feedback.py work_watch.py scripts/idle_intervals.py access_policy.py static/js/{app,access,language}.js templates/{landing,index}.html; do
    git show "$target:$f" | sha256sum | sed "s|  -$|  /app/$f|"
done > "$d/files"
docker run --network none --rm -i "$id" sha256sum -c - < "$d/files"
git show "$target:deploy/test-mail-image.sh" > "$d/test.sh"
bash "$d/test.sh" "$id" 2>&1 | tee "$d/tests.log"
config_check
test "$(mail)" = "$m"
test "$(grants)" = "$g"
test "$(git rev-parse HEAD)" = "$base"
git diff --quiet HEAD --
git diff --cached --quiet
test "$(docker inspect -f '{{.Image}}' "$live")" = "$old"
docker tag "$old" "sms-local:before-${d##*/}"
ready() {
    for i in {1..40}; do
        if docker exec "$live" python -B -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/panel',timeout=3)" >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    return 1
}
reload_web() {
    ready
    docker compose exec -T nginx nginx -s reload
    sleep 2
}
watch_ready() {
    for i in {1..50}; do
        if docker exec "$watch" test -f /tmp/work-scan.ok 2>/dev/null; then return 0; fi
        sleep 2
    done
    return 1
}
activate() {
    docker tag "$1" sms-platform-app:latest
    docker compose up -d --no-deps --no-build --pull never --force-recreate app
    reload_web
    systemctl restart sms-work-watch.service
    watch_ready
}
restore() {
    trap - EXIT ERR
    trap '' INT TERM HUP
    echo "验收未通过，尝试回退代码和容器，保留诊断目录 $d" >&2
    if [[ $(git rev-parse HEAD) == "$target" && "$target" != "$base" ]]; then
        git diff --quiet HEAD -- && git diff --cached --quiet &&
            git read-tree -m -u "$target" "$base" &&
            git update-ref HEAD "$base" "$target" || echo "代码已变动，需要人工检查" >&2
    fi
    activate "$old"
    docker inspect -f '{{.Name}} {{.Image}} {{.State.Status}}' "$live" "$watch"
    mail
    exit 1
}
echo '===== 3. 前台切换主应用及监控 ====='
git merge --ff-only "$target"
trap restore EXIT
trap 'exit 1' INT TERM HUP
activate "$id"
config_check
for c in "$live" "$watch"; do
    test "$(docker inspect -f '{{.Image}}' "$c")" = "$id"
    docker exec -i "$c" sha256sum -c - < "$d/files"
done
echo '===== 4. 通过 Nginx 检查首页、登录和旧入口 ====='
web() {
    docker compose exec -T nginx curl --noproxy '*' --resolve pagoserve.com:443:127.0.0.1 -kfSs --max-time 12 "$@"
}
test "$(web -o /dev/null -w '%{http_code} %{redirect_url}' https://pagoserve.com/)" = '302 https://pagoserve.com/home'
web https://pagoserve.com/home | grep -F 'lang="es" data-public-home'
for path in login panel; do
    web "https://pagoserve.com/$path" | grep -F 'js/app.js?v=login33'
done
echo '===== 5. 报表、Excel、监控、权限和邮件复核 ====='
bash deploy/verify-work-watch.sh "$target"
after=$(grants)
last=$(mail)
echo "$after $last" | tee "$d/after"
cmp "$d/before" "$d/after"
trap - EXIT INT TERM HUP
git log -1 --oneline
docker stats --no-stream "$live" "$watch" sms-platform-db
echo "验收通过 $target，邮箱暂停，授权摘要及邮件计数一致"
