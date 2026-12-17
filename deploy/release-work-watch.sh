#!/usr/bin/env bash
# Run in the Compose checkout using the reviewed commit's copy of this script.
set -Eeuo pipefail
umask 022
trap 'echo "发布或验收停止，行号 $LINENO，退出码 $?" >&2' ERR
target=${1:?full commit required}
test "$(git branch --show-current)" = main
git diff --quiet HEAD --
git merge-base --is-ancestor b0ac9eae979ba07072e48374d922b19608d88cde HEAD
git merge-base --is-ancestor HEAD "$target"
git merge-base --is-ancestor f6ad205 "$target"
exec 9>/run/sms-route-deploy.lock
flock -n 9
docker compose config -q
python3 deploy/runtime-db.py check

snapshot() {
    git show "$target:scripts/audit_lead_release.py" |
        docker compose exec -T app python -B - "$@"
}
check_unchanged() {
    local current
    current=$(snapshot "$@")
    if [[ "$current" != "$before" ]]; then
        echo "授权或有效账户发生变化。请复核，不自动覆盖。" >&2
        exit 1
    fi
    echo "授权摘要一致"
}

echo "===== 1. 只读预检 ====="
git log -1 --oneline
before=$(snapshot)
[[ "$before" =~ ^[a-f0-9]{64}$ ]]

echo "===== 2. 构建及隔离测试 ====="
git merge --ff-only "$target"
test "$(git rev-parse HEAD)" = "$target"
docker compose build app
image=$(docker compose config --format json | python3 -c '
import json, sys
d=json.load(sys.stdin)
print(d["services"]["app"].get("image") or d["name"]+"-app")')
docker run --rm --network none -e PYTHONPATH=/app:/app/tests "$image" \
    python -B -m unittest -v test_work_watch test_group_lead_policy test_access_policy test_business_policy test_report_refresh_policy
docker compose exec -T nginx nginx -t
check_unchanged

echo "===== 3. 新增监控表并切换应用 ====="
systemd-analyze verify deploy/sms-{infinity,work-watch}.{timer,service}
systemctl is-active sms-infinity.timer
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U sms_user -d sms_platform < deploy/work-watch.sql
test "$(git rev-parse HEAD)" = "$target"
git diff --quiet HEAD --
docker compose up -d --no-deps --no-build --pull never --force-recreate app
ready=0
for n in {1..30}; do
    if docker compose exec -T app python -B -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/panel',timeout=3)" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 2
done
test "$ready" = 1
docker compose exec -T nginx nginx -s reload
sleep 2

echo "===== 4. 核验应用后安装定时任务 ====="
bash deploy/verify-release.sh "$target"
check_unchanged --report
install -m 0644 deploy/sms-infinity.timer deploy/sms-work-watch.{timer,service} /etc/systemd/system/
systemctl daemon-reload
systemctl enable sms-work-watch.timer
systemctl restart sms-infinity.timer sms-work-watch.timer
systemctl start sms-work-watch.service
bash deploy/verify-work-watch.sh "$target"
echo "员工行为提醒发布完成"
