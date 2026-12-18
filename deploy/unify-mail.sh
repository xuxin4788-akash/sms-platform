#!/usr/bin/env bash
# Foreground only. No migrations, email sends, host credential uploads or SQL writes.
set -Eeuo pipefail
umask 077
cd /opt/sms-platform
unset COMPOSE_FILE SES_FEEDBACK_TOPICS MAIL_REQUIRE_PERMISSION SES_INBOUND_TOPICS
exec 9>>/run/sms-route-deploy.lock
flock -n 9
base=${1:?reviewed tooling commit}
snapshot=${2:?absolute backup path}
extra=${3:?previous app override}
case "$snapshot" in /opt/sms-platform-backup/mail-unify-*) ;; *) exit 2;; esac
test "$(git branch --show-current)" = main
test "$(stat -c %a .env)" = 600
test ! -L .env
test -f "$extra"
test -f docker-compose.code.yml
d=$(mktemp -d /opt/sms-platform-backup/mail-release-XXXXXXXX)
echo "备份和诊断目录 $d"
trap 'echo "停止于第 $LINENO 行，尚未通过最终验收" >&2' ERR
remote() { git ls-remote origin refs/heads/main | cut -f1; }
live=sms-platform-app
watch=sms-work-watch
old=(docker compose -f docker-compose.yml -f docker-compose.override.yml -f "$extra" -f docker-compose.code.yml)
files=(.env.example app.py deploy/SES-GUARD.md docker-compose.yml mail_guard.py ses_feedback.py static/js/app.js templates/index.html tests/test_ses_policy.py tests/test_email_frequency.js tests/test_email_frequency_policy.py)
core=(app.py mail_guard.py ses_feedback.py static/js/app.js templates/index.html)
verify_source() {
    local f
    for f in "${files[@]}" .env docker-compose.override.yml docker-compose.code.yml; do
        test -f "$f"
        test ! -L "$f"
        cmp -s "$snapshot/$f" "$f" || { echo "备份后发生变更 $f"; return 1; }
    done
    for f in "${core[@]}"; do
        docker exec "$live" cat "/app/$f" | cmp -s - "$f"
    done
}
verify_source
git diff --cached --quiet
head=$(git rev-parse HEAD)
upstream=$(remote)
if [[ "$head" != "$base" ]]; then
    test "$(git rev-parse HEAD^)" = "$base"
    test "$upstream" = "$head"
else
    test "$upstream" = "$base"
fi
cp --parents .env docker-compose.override.yml docker-compose.code.yml "$d/"
cp "$extra" "$d/old.json"
a=$(docker inspect -f '{{.Image}}' "$live")
w=$(docker inspect -f '{{.Image}}' "$watch")
prior=$(docker image inspect -f '{{.Id}}' sms-platform-app:latest)
docker tag "$a" "sms-local:web-${d##*/}"
docker tag "$w" "sms-local:watch-${d##*/}"
docker tag "$prior" "sms-local:previous-${d##*/}"
printf '%s\n' "$a" "$w" "$prior" > "$d/ids"
echo '===== 1. 环境与回退检查 ====='
"${old[@]}" config -q
bash deploy/run-work-watch.sh check
python3 deploy/runtime-db.py check
docker exec -i "$live" python -B - <<'PY'
import psycopg2,os
c=psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=4)
c.set_session(readonly=True)
with c.cursor() as q:
    q.execute('SELECT scope,last_at,record_id FROM email_frequency LIMIT 0')
    q.execute('SELECT claim_at,retry_at FROM email_dispatch LIMIT 0')
    for name in ('email_frequency','email_dispatch','email_feedback_events'):
        q.execute("SELECT has_table_privilege(%s,'SELECT'),has_table_privilege(%s,'INSERT'),has_table_privilege(%s,'UPDATE')",(name,)*3)
        rights=q.fetchone()
        if not all(rights[:2]) or (name!='email_feedback_events' and not rights[2]):
            raise SystemExit('邮件运行权限不足 '+name)
c.rollback()
c.close()
PY
docker compose exec -T nginx nginx -t
systemctl is-active sms-work-watch.service
python3 - "$extra" <<'PY'
import json,subprocess,sys
def read(*args):
    return json.loads(subprocess.check_output(args))
def svc(*args):
    return read('docker','compose',*args,'config','--format','json')['services']['app']
a=read('docker','inspect','sms-platform-app')[0]
live=dict(s.split('=',1) for s in a['Config']['Env'])
std=svc()
old=svc('-f','docker-compose.yml','-f','docker-compose.override.yml','-f',sys.argv[1],'-f','docker-compose.code.yml')
if read('docker','image','inspect',old['image'])[0]['Id']!=a['Image']:
    sys.exit('回退镜像不同')
if std.get('image','sms-platform-app') not in ('sms-platform-app','sms-platform-app:latest') or {v['target'] for v in std['volumes']}!={'/app/logs'}:
    sys.exit('标准镜像或挂载不符')
for s in (std,old):
    env=s['environment']
    keys=set(env)|{k for k in live if k.startswith(('AWS_','SES_','MAIL_','EMAIL_'))}
    diff=sorted(k for k in keys if (live.get(k) or '')!=(env.get(k) or ''))
    if diff: sys.exit('配置不同 '+str(diff))
    if env.get('SMS_DB_MODE')!='runtime' or env.get('MAIL_REQUIRE_PERMISSION','').lower() not in ('true','1','yes','on') or not all(env.get(k) for k in ('SES_FEEDBACK_TOPICS','SES_INBOUND_TOPICS','SES_CONFIGURATION_SET')):
        sys.exit('环境保护条件不满足')
PY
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
m=$(mail)
test "$m" = '451122|386408|0|62284|2430|0'
g=$(grants)
[[ "$g" =~ ^[a-f0-9]{64}$ ]]
echo "$g $m" | tee "$d/before"
echo '===== 2. 仅封装核对过的 11 个文件 ====='
export GIT_INDEX_FILE="$d/index"
git read-tree "$base"
git add -- "${files[@]}"
tree=$(git write-tree)
unset GIT_INDEX_FILE
git diff --name-only "$base" "$tree" | sort > "$d/changed"
printf '%s\n' "${files[@]}" | sort | cmp - "$d/changed"
git diff --stat "$base" "$tree"
python3 - "$base" "$tree" <<'PY'
import json, re, subprocess, sys
def out(*cmd):
    return subprocess.check_output(cmd)
patch=out('git','diff','--no-ext-diff','--no-textconv',sys.argv[1],sys.argv[2]).decode()
added='\n'.join(line[1:] for line in patch.splitlines() if line.startswith('+') and not line.startswith('+++ '))
env=json.loads(out('docker','compose','config','--format','json'))['services']['app']['environment']
for k,v in env.items():
    if v and len(v)>=12 and re.search('SECRET|PASSWORD|DATABASE_URL|_KEY|TOPICS|TOKEN',k) and v in added:
        sys.exit('配置值出现在待推送代码中，停止 '+k)
if 'Binary files ' in patch or re.search(r'(?:AKIA|ASIA)[A-Z0-9]{16}|BEGIN [A-Z ]*PRIVATE KEY|(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}|postgres(?:ql)?://[^/\s:]+:[^$\s/@]+@',added):
    sys.exit('待推送内容需人工复核')
PY
GIT_INDEX_FILE="$d/index" git diff --quiet "$tree" --
if [[ "$head" == "$base" ]]; then
    target=$(git -c user.name='SMS Release' -c user.email='release@localhost' commit-tree "$tree" -p "$base" -m 'Preserve deployed email frequency controls, reply verification and offline tests')
else
    test "$(git rev-parse HEAD^{tree})" = "$tree"
    target=$head
fi
echo "$target" > "$d/target"
image="sms-local:mail-$target"
git archive "$target" | docker build --label "org.opencontainers.image.revision=$target" -t "$image" -
id=$(docker image inspect -f '{{.Id}}' "$image")
for f in "${core[@]}" requirements.txt access_policy.py business_policy.py sms_billing.py sms_numbers.py infinity_archive.py work_watch.py watch_logging.py static/js/access.js static/js/work-watch.js scripts/idle_intervals.py; do
    git show "$target:$f" | sha256sum | sed "s|  -$|  /app/$f|"
done > "$d/files"
docker run --network none --rm -i "$id" sha256sum -c - < "$d/files"
echo '===== 3. 隔离前端、SQLite 和 PostgreSQL 测试 ====='
bash deploy/test-mail-image.sh "$id" 2>&1 | tee "$d/tests.log"
verify_source
GIT_INDEX_FILE="$d/index" git diff --quiet "$tree" --
test "$(git rev-parse HEAD)" = "$head"
git diff --cached --quiet
test "$(mail)" = "$m"
test "$(grants)" = "$g"
echo '===== 4. 测试通过，快进推送 main ====='
if [[ "$head" == "$base" ]]; then
    test "$(remote)" = "$base"
    git format-patch -1 --stdout "$target" > "$d/tested.patch"
    echo "已测试的源码补丁（仅供无推送权限时使用） $d/tested.patch"
    git push origin "$target:refs/heads/main"
    git update-ref refs/heads/main "$target" "$base"
    git read-tree "$target"
fi
test "$(remote)" = "$target"
git diff --quiet HEAD --
verify_source
test "$(mail)" = "$m"
echo '===== 5. 统一切换，保留回退配置 ====='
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
restore() {
    trap - EXIT
    trap '' INT TERM HUP
    set +e
    echo "切换或验收失败，尝试恢复运行容器。Git 提交保留。备份 $d" >&2
    docker tag "$w" sms-platform-app:latest
    "${old[@]}" up -d --no-deps --no-build --pull never --force-recreate app
    ready && docker compose exec -T nginx nginx -s reload
    systemctl restart sms-work-watch.service
    watch_ready
    docker inspect -f '{{.Name}} {{.Image}} {{.State.Status}}' "$live" "$watch"
    mail
    exit 1
}
trap restore EXIT
trap 'exit 1' INT TERM HUP
docker tag "$id" sms-platform-app:latest
docker compose up -d --no-deps --no-build --pull never --force-recreate app
reload_web
systemctl restart sms-work-watch.service
watch_ready
echo '===== 6. 运行镜像、配置、扫描、报表及历史摘要 ====='
for c in "$live" "$watch"; do
    test "$(docker inspect -f '{{.Image}}' "$c")" = "$id"
    docker exec -i "$c" sha256sum -c - < "$d/files"
    docker exec "$c" python -B -c 'import boto3,mail_guard,ses_feedback; assert callable(mail_guard.frequency_limits) and callable(mail_guard.rate_limited)'
done
python3 - <<'PY'
import json,subprocess,sys
def read(*x):
    return json.loads(subprocess.check_output(x))
expected=read('docker','compose','config','--format','json')['services']['app']['environment']
for c in read('docker','inspect','sms-platform-app','sms-work-watch'):
    env=dict(x.split('=',1) for x in c['Config']['Env'])
    if any((env.get(k) or '')!=(v or '') for k,v in expected.items()):
        sys.exit('容器配置不同')
    if {m['Destination'] for m in c['Mounts']}!={'/app/logs'}:
        sys.exit('容器挂载不符')
    print(c['Name'],c['Image'],'环境及挂载通过')
PY
bash deploy/verify-work-watch.sh "$target"
after=$(grants)
last=$(mail)
echo "$after $last" | tee "$d/after"
cmp "$d/before" "$d/after"
trap - EXIT INT TERM HUP
echo '===== 7. 最终版本及资源 ====='
test "$(remote)" = "$target"
git log -1 --oneline
docker stats --no-stream "$live" "$watch" sms-platform-db
echo "统一验收通过 $target，邮箱暂停，授权和邮件计数一致"
