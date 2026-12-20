#!/usr/bin/env bash
# Run this file from the pinned commit outside the live checkout. No background updater.
set -Eeuo pipefail
umask 022
fail() { echo "停止 $*" >&2; exit 1; }
guard() { python3 "$d/staff-guard.py" "$1" "$d"; }
db() { docker compose exec -T db psql -XqAt -v ON_ERROR_STOP=1 -U sms_user -d sms_platform "$@"; }
snapshot() { db -v quiet="$1" < "$d/staff-snapshot.sql" > "$d/$2"; }
grants() { docker exec "$app" python -B -m scripts.audit_lead_release --report > "$d/$1"; grep -Eq '^[a-f0-9]{64}$' "$d/$1"; }
image() { docker inspect -f '{{.Image}}' "$1"; }
hash() { sha256sum | cut -d' ' -f1; }
check_local() {
    git diff --quiet HEAD -- . ':(exclude)ses_feedback.py'
    git diff --cached --quiet
    test ! -L ses_feedback.py
    cmp ses_feedback.py "$d/ses_feedback.py"
    sha256sum --quiet -c "$d/config.sha"
}
idle() {
    local state
    state=$(systemctl show "$1" -p ActiveState --value)
    [[ $state == inactive || $state == failed ]] || fail "$1 $state"
}
preflight() {
    guard window
    idle sms-main-4h.service
    idle sms-verified-backup.service
    systemctl is-active --quiet sms-work-watch.service
    systemctl is-active --quiet sms-infinity.timer
    systemctl is-active --quiet sms-verified-backup.timer
    check_local
    test "$(git rev-parse HEAD)" = "$base"
    test "$(image "$app")" = "$old"
    test "$(image "$watch")" = "$old"
    guard pre
    snapshot true check
    cmp "$d/check" "$d/before"
}
web() {
    docker compose exec -T nginx curl --noproxy '*' --resolve pagoserve.com:443:127.0.0.1 -kfSs --max-time 10 "$@"
}
start_pair() {
    docker tag "$1" sms-platform-app:latest
    docker compose up -d --no-deps --no-build --pull never --force-recreate app
    systemctl restart sms-work-watch.service
    for i in {1..45}; do
        if docker exec "$app" python -B -c 'import urllib.request;urllib.request.urlopen("http://127.0.0.1:5000/login",timeout=3)' >/dev/null 2>&1; then break; fi
        sleep 1
    done
    docker compose exec -T nginx nginx -t
    docker compose exec -T nginx nginx -s reload
    sleep 2
    web https://pagoserve.com/login -o /dev/null
    for i in {1..50}; do
        if docker exec "$watch" test -f /tmp/work-scan.ok 2>/dev/null; then break; fi
        sleep 2
    done
    docker exec "$watch" test -f /tmp/work-scan.ok
    test "$(image "$app")" = "$1"
    test "$(image "$watch")" = "$1"
}
stop_pair() {
    systemctl stop sms-work-watch.service
    docker compose stop -t 40 app
}
resume_timer() {
    systemctl start sms-infinity.timer
    systemctl is-active --quiet sms-infinity.timer
}
rollback() {
    stop_pair
    current=$(git rev-parse HEAD)
    if [[ "$current" == "$target" ]]; then
        check_local
        git read-tree -m -u "$target" "$base"
        git update-ref HEAD "$base" "$target"
    else
        test "$current" = "$base"
        check_local
    fi
    guard restore
    start_pair "$old"
    resume_timer
    snapshot false rollback
    cmp "$d/before" "$d/rollback"
    grants rolled-grants
    cmp "$d/grants" "$d/rolled-grants"
    guard pre
    echo "旧版主应用与监控已恢复，保留新增表，未回写历史数据"
}
cleanup() {
    rc=$?
    trap - ERR EXIT
    trap '' INT TERM HUP
    if [[ $changed == yes ]]; then
        echo "启动回退，备份目录 $d" >&2
        trap 'resume_timer || true; echo "回退未完成，需立即核对容器及配置 $d" >&2' EXIT
        rollback
        trap - EXIT
    elif [[ $paused == yes ]]; then resume_timer; fi
    exit "$rc"
}
verify() {
    guard post
    bash deploy/check-db-modules.sh
    check_local
    for c in "$app" "$watch"; do
        docker exec -i "$c" sha256sum --quiet -c - < "$d/files"
    done
    for path in home privacy terms acceptable-use contact; do
        web "https://pagoserve.com/$path" -o /dev/null
    done
    for path in login panel; do
        web "https://pagoserve.com/$path" | grep -E 'js/app[.]js[?]v=[[:xdigit:]]{16}' >/dev/null
    done
    bash deploy/verify-work-watch.sh "$target"
    docker exec "$app" python -B -c '
from staff.crypto import cipher
import work_watch as w, mail_guard as m, ses_feedback as s
cipher()
assert all(map(callable,[s.process,s.verify,m.rate_limited,m.frequency_limits]))
assert (w.REMINDER_MS,w.WARNING_MS,w.VERIFY_MS,w.LUNCH_MS,w.INBOX_ROLE)==(180000,600000,180000,4200000,"data_agent")
print("证件密钥、邮件频率保护、SES 反馈及监控参数通过")'
    grants after-grants
    cmp "$d/grants" "$d/after-grants"
    snapshot false after
    cmp "$d/before" "$d/after"
    test "$(docker compose ps -q db)" = "$dbid"
    test "$(git rev-parse HEAD)" = "$target"
    echo "授权及邮件计费配置摘要一致，邮箱暂停，邮件统计如下"
    head -1 "$d/after"
}
main() {
    cd /opt/sms-platform
    unset COMPOSE_FILE COMPOSE_PROJECT_NAME STAFF_DOCUMENT_KEY SES_MX_FEEDBACK_TOPIC SES_FEEDBACK_TOPICS MAIL_REQUIRE_PERMISSION SES_INBOUND_TOPICS
    exec 9>>/run/sms-route-deploy.lock
    flock -n 9
    exec 8>>/run/sms-main-4h.lock
    flock -n 8
    target=$1
    base=$(git rev-parse HEAD)
    [[ $target =~ ^[a-f0-9]{40}$ && $(git branch --show-current) == main ]]
    [[ $base == d071b1bb8a4d371effe4ff82ebdce9a26c8a7a4e || $base == 06185c6b10132b905577009541908f062c915b33 ]] || fail "非预期基线 $base"
    git merge-base --is-ancestor "$base" "$target"
    git diff --quiet "$base" "$target" -- mail_guard.py ses_feedback.py sms_billing.py sms_numbers.py nginx/
    test -f docker-compose.override.yml
    test -f .env && test ! -L .env && test "$(stat -c %a .env)" = 600 || fail ".env"
    app=sms-platform-app
    watch=sms-work-watch
    old=$(image "$app")
    dbid=$(docker compose ps -q db)
    test "$old" = "$(docker image inspect -f '{{.Id}}' sms-platform-app:latest)"
    d=$(mktemp -d /opt/sms-platform-backup/staff-XXXXXXXX)
    echo "1. 版本及配置预检，备份目录 $d"
    for file in staff-guard.py staff-snapshot.sql install-staff.sql test-mail-image.sh; do
        git show "$target:deploy/$file" > "$d/$file"
    done
    guard window
    git show "$target:docker-compose.yml" > "$d/compose.yml"
    cp -p .env ses_feedback.py docker-compose.override.yml "$d/"
    sha256sum docker-compose.override.yml > "$d/config.sha"
    if [[ -f docker-compose.code.yml ]]; then
        cp -p docker-compose.code.yml "$d/"
        sha256sum docker-compose.code.yml >> "$d/config.sha"
    fi
    ses=$(hash <ses_feedback.py)
    [[ $ses == c54f607b42670f96f73d411b47c74e4aef2f02553209949c93741a9cb3494b08 || $ses == "$(git show "$base:ses_feedback.py" | hash)" ]] || fail "未知 SES 补丁"
    for c in "$app" "$watch"; do
        for f in ses_feedback.py mail_guard.py app.py work_watch.py; do
            docker exec "$c" cat "/app/$f" | cmp - "$f"
        done
    done
    if [[ $(db -c "SELECT to_regclass('public.staff_documents') IS NOT NULL") == t ]]; then
        test "$(db -c 'SELECT EXISTS(SELECT FROM staff_documents)')" = f || touch "$d/existing-docs"
    fi
    web https://pagoserve.com/home -o /dev/null
    web https://pagoserve.com/static/js/app.js -o /dev/null
    snapshot true before
    preflight
    python3 deploy/runtime-db.py check
    docker compose exec -T nginx nginx -t
    grants grants
    docker tag "$old" "sms-local:rollback-${d##*/}"
    echo "2. 隔离恢复备份，构建与测试候选版本"
    bash deploy/backup-verified.sh
    mkdir "$d/src"
    git archive "$target" | tar -xC "$d/src"
    cp "$d/ses_feedback.py" "$d/src/"
    (cd "$d/src"; sha256sum app.py watch/*.py staff/*.py database/*.py deploy/install-staff.sql access_policy.py account_grants.py business_policy.py mail_guard.py ses_feedback.py sms_billing.py work_watch.py templates/index.html static/js/{app,access,staff,labels}.js static/js/staff/*.js) | sed 's|  |  /app/|' > "$d/files"
    label=sms-local:staff-${d##*/}
    (cd "$d/src"; sha256sum core/assets.py auth/*.py settings/*.py contacts/*.py reports/*.py mailer/*.py voice/*.py sms/*.py static/js/core/*.js static/js/pages/*.js) | sed 's|  |  /app/|' >> "$d/files"
    docker build --label "org.opencontainers.image.revision=$target" --label "local.ses.sha256=$ses" -t "$label" "$d/src"
    id=$(docker image inspect -f '{{.Id}}' "$label")
    docker run --network none --rm -i "$id" sha256sum --quiet -c - < "$d/files"
    bash "$d/test-mail-image.sh" "$id" --staff > "$d/test.log" 2>&1 || fail "候选镜像测试失败 $d/test.log"
    tail -4 "$d/test.log"
    preflight
    echo "3. 仅安装档案模块，旧应用继续运行"
    if [[ $(db -c "SELECT to_regclass('public.module_migrations') IS NOT NULL") == t ]] &&
       [[ $(db -c "SELECT EXISTS(SELECT FROM module_migrations WHERE module='staff' AND version=2) AND EXISTS(SELECT FROM pg_attribute WHERE attrelid=to_regclass('public.staff_profiles') AND attname='email' AND NOT attisdropped)") == t ]]; then
        echo "已有档案 v2，仅只读校验结构及权限"
        {
            echo 'BEGIN READ ONLY;'
            sed -n '/^-- BEGIN STAFF CONTRACT$/,/^-- END STAFF CONTRACT$/p' "$d/install-staff.sql"
            echo 'ROLLBACK;'
        } | db
    else
        db < "$d/install-staff.sql"
    fi
    preflight
    changed=no
    paused=yes
    trap cleanup EXIT
    trap 'exit 1' INT TERM HUP
    systemctl stop sms-infinity.timer
    for i in {1..60}; do
        state=$(systemctl show sms-infinity.service -p ActiveState --value)
        [[ $state == inactive || $state == failed ]] && break
        sleep 1
    done
    idle sms-infinity.service
    guard window
    echo "4. 切换前端、主应用和监控"
    changed=yes
    stop_pair
    snapshot true drained
    cmp "$d/before" "$d/drained"
    guard apply
    git merge --ff-only "$target"
    chmod 755 static/js/staff static/js/core static/js/pages
    git ls-files -z static/js/staff/ static/js/core/ static/js/pages/ static/js/{access,app,labels,staff}.js | xargs -0 chmod 644
    check_local
    start_pair "$id"
    resume_timer
    paused=no
    echo "5. 生产只读验收"
    verify
    changed=no
    trap - EXIT INT TERM HUP
    echo "部署及验收通过 $target，镜像 $id，备份 $d"
    docker stats --no-stream "$app" "$watch" sms-platform-db
}
if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    trap 'echo "停止于第 $LINENO 行，退出码 $?" >&2' ERR
    main "$@"
fi
