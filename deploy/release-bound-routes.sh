#!/usr/bin/env bash
# Invoke from the project root via git show <commit>:deploy/release-bound-routes.sh.
set -Eeuo pipefail
trap 'rc=$?; echo "Release failed at line $LINENO (exit $rc)" >&2; exit "$rc"' ERR
umask 022
target=${1:?Pass the full release SHA}
[[ $target =~ ^[0-9a-f]{40}$ && $(git branch --show-current) == main ]]
git diff --quiet HEAD --
git merge-base --is-ancestor HEAD "$target"
git merge-base --is-ancestor "$target" origin/main
python3 deploy/runtime-db.py check
mail_paused() {
    docker compose exec -T app python -B - <<'PY'
import os, sys, psycopg2
if os.getenv('SMS_DB_MODE') != 'runtime':
    sys.exit('Requires runtime mode')
with psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5) as db:
    db.set_session(readonly=True)
    with db.cursor() as cur:
        cur.execute("SELECT current_user, count(*), count(*) FILTER (WHERE is_active IS NOT FALSE) FROM email_config")
        role, count, active = cur.fetchone()
        if role != 'sms_runtime' or not count or active:
            sys.exit('Cannot confirm runtime role and mail pause')
        print('Mail paused', role)
PY
}
mail_paused
mode=${2:-deploy}
[[ $mode == check || $mode == deploy || $mode == bind ]] || exit 1
if [[ $mode == bind ]]; then
    [[ $# -ge 4 ]] || exit 1
    reviewed=("${@:3}")
    binder=$(git show "$target:deploy/pin-reviewed-sms.py")
    pin_routes() {
        git show "$target:deploy/check-bound-routes.sql" |
            docker compose exec -T app python -B -c "$binder" "$1" "${reviewed[@]}"
    }
    echo 'Checking employee scope before binding'
    pin_routes apply
fi
if ! docker compose exec -T app grep -q 'def voice_bindings(' /app/business_policy.py </dev/null; then
    echo '预检现有员工绑定。若有待复核员工，将在更新前停止。'
    git show "$target:deploy/check-bound-routes.sql" |
        docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U sms_user -d sms_platform
fi
if [[ ${2:-} == check ]]; then
    echo '只读预检通过，尚未部署'
    exit 0
fi
git merge --ff-only "$target"
test "$(git rev-parse HEAD)" = "$target"
docker compose build app
mail_paused
docker compose up -d --no-deps --no-build --pull never --force-recreate app
python3 deploy/runtime-db.py check
docker compose exec -T nginx nginx -t
docker compose exec -T nginx nginx -s reload
sleep 2
bash deploy/verify-release.sh "$target"
docker compose exec -T app python -B app.py audit-routes
if [[ $mode == bind ]]; then pin_routes verify; fi
mail_paused
docker compose ps
echo '部署和只读核查完成，请复核各团队的通道和额度'
