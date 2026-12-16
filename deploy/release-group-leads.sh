#!/usr/bin/env bash
# Run in the Compose checkout using the reviewed commit's copy of this script.
set -Eeuo pipefail
umask 022
trap 'echo "发布或验收停止，行号 $LINENO，退出码 $?" >&2' ERR
target=${1:?full commit required}
test "$(git branch --show-current)" = main
git diff --quiet HEAD --
git merge-base --is-ancestor ef82e0ee2640f174a456329a24ba095d7f863545 HEAD
git merge-base --is-ancestor HEAD "$target"
git merge-base --is-ancestor 1384377d03a68ad9120e42f3605f987765bda30a "$target"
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
    python -B -m unittest -v test_group_lead_policy test_access_policy test_business_policy
docker compose exec -T nginx nginx -t
check_unchanged

echo "===== 3. 仅切换应用容器 ====="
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

echo "===== 4. 运行版本、权限、报表和 Excel 验收 ====="
bash deploy/verify-release.sh "$target"
check_unchanged --report
docker compose ps
echo "组长互斥与员工综合报表合并验收通过"
