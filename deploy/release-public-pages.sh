#!/usr/bin/env bash
# Run from the production host. Only Nginx serves these public pages.
set -Eeuo pipefail
umask 022
cd /opt/sms-platform
exec 9>>/run/sms-route-deploy.lock
flock -n 9 || { echo '部署锁被占用'; exit 1; }
base=431b76342d40ad0cbd66dccb46c7e078dbae7e45
previous=93eb4db789c5579f6bb862f053f7eab2a70c945b
target=${1:?target commit}
tpl=nginx/templates/default.conf.template
ng(){ docker exec sms-platform-nginx "$@" </dev/null; }
http(){ ng curl --noproxy '*' --resolve pagoserve.com:443:127.0.0.1 -fsS --max-time 12 "$@"; }
mail(){
    docker exec sms-platform-app python -I -B -c '
import os,sys,psycopg2
db=psycopg2.connect(os.environ["DATABASE_URL"],connect_timeout=6,options="-c default_transaction_read_only=on -c statement_timeout=12000 -c lock_timeout=1500")
c=db.cursor()
c.execute("SELECT current_setting(\x27transaction_read_only\x27),count(*),count(*) FILTER(WHERE is_active IS FALSE) FROM email_config")
ro,n,off=c.fetchone()
if ro!="on" or n==0 or n!=off:sys.exit(2)
c.execute("SELECT count(*), count(*) FILTER(WHERE status=\x27sent\x27), count(*) FILTER(WHERE status=\x27pending\x27) FROM email_records")
r=c.fetchone()
db.rollback()
if r[2]:sys.exit(3)
print(*r)' </dev/null 2>/dev/null
}
verify(){
    local path
    test "$(http -o /dev/null -w '%{http_code} %{redirect_url}' https://pagoserve.com/)" = '302 https://pagoserve.com/home' || return 1
    ng grep -Fq 'limit_conn public_home 10;' /etc/nginx/conf.d/default.conf || return 1
    for path in home/ static/pagoserve/home.html; do
        test "$(http -o /dev/null -w '%{http_code} %{redirect_url}' "https://pagoserve.com/$path")" = '302 https://pagoserve.com/home' || return 1
    done
    for path in login panel; do
        http "https://pagoserve.com/$path" | grep -F 'js/app.js' >/dev/null || return 1
    done
    for path in home privacy terms acceptable-use contact; do
        http "https://pagoserve.com/$path" | cmp -s - "static/pagoserve/$path.html" || return 1
    done
    for path in portal.css saved-link.js; do
        http "https://pagoserve.com/static/pagoserve/$path?v=1" | cmp -s - "static/pagoserve/$path" || return 1
    done
}
recover(){
    local code=$?
    trap - ERR INT TERM
    echo "验收未通过，恢复原网站配置 $backup"
    install -m 644 "$backup/template" "$tpl"
    docker exec -i sms-platform-nginx sh -ec 'cat >/etc/nginx/conf.d/.pg-restore && mv /etc/nginx/conf.d/.pg-restore /etc/nginx/conf.d/default.conf' <"$backup/nginx.conf"
    ng nginx -t && ng nginx -s reload || { echo '回退异常，检查备份'; exit 2; }
    echo '原配置已恢复。Git 可能已前移，保留回退模板及备份，勿强制覆盖。'
    exit "${code:-1}"
}
trap 'echo "发布停止，行号 $LINENO" >&2' ERR
test "$(git branch --show-current)" = main
test "$(git rev-parse "$target^{commit}")" = "$target"
test "$(git rev-parse "$target^")" = "$previous"
git diff --quiet "$base" "$target" -- . ':(exclude)static/pagoserve/*' ':(exclude)nginx/templates/default.conf.template' ':(exclude)deploy/check-public-pages.py' ':(exclude)deploy/test-home-limit.py' ':(exclude)deploy/release-public-pages.sh'
git diff --cached --quiet
git diff --quiet HEAD -- "$tpl" static/pagoserve
ng sh -ec 'test "$DOMAIN" = pagoserve.com; envsubst "\$DOMAIN" </etc/nginx/templates/default.conf.template | cmp - /etc/nginx/conf.d/default.conf'
ng nginx -t
identity(){
    docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.State.Running}}' sms-platform-app sms-platform-db sms-work-watch
}
workers=$(identity)
test "$(grep -c ' true$' <<<"$workers")" = 3
for entry in login panel; do
    http "https://pagoserve.com/$entry" | grep -F 'js/app.js' >/dev/null
done
before=$(mail)
echo "邮箱已暂停，总量/已发送/待发送 $before"
if [[ $(git rev-parse HEAD) == "$target" ]]; then
    verify
    echo '已部署并通过验收'
    exit 0
fi
case "$(git rev-parse HEAD)" in
    "$base") test ! -e static/pagoserve ;;
    "$previous") test -d static/pagoserve ;;
    *) echo '生产版本未匹配，未切换'; exit 1 ;;
esac
backup=$(mktemp -d /opt/sms-platform-backup/public-XXXXXXXX)
echo "备份 $backup"
cp "$tpl" "$backup/template"
ng cat /etc/nginx/conf.d/default.conf >"$backup/nginx.conf"
ng cat /etc/nginx/templates/default.conf.template | cmp - "$tpl"
trap recover ERR
trap 'false' INT TERM
git merge --ff-only "$target"
chmod 755 static/pagoserve
git ls-files -z static/pagoserve | xargs -0 chmod 644
chmod 644 "$tpl"
ng cat /etc/nginx/templates/default.conf.template | cmp - "$tpl"
ng sh -ec 'cd /etc/nginx/conf.d; envsubst "\$DOMAIN" </etc/nginx/templates/default.conf.template >.pg-new; mv .pg-new default.conf'
ng nginx -t
ng nginx -s reload
sleep 2
verify
test "$(identity)" = "$workers"
echo '主应用、数据库、监控容器均保持运行且未重启'
after=$(mail)
test "$after" = "$before"
trap - ERR INT TERM
echo "验收通过，5个公开页面、2个静态资源、首页跳转、登录与兼容入口正常，邮箱暂停 $after"
git rev-parse --short HEAD
