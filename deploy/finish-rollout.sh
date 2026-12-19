#!/usr/bin/env bash
# Manual, run from the reviewed checkout after the temporary updater exits.
set -euo pipefail
cd "$(dirname "$0")/.."
test "$(git branch --show-current)" = main
test "$(git rev-parse HEAD)" = "${1:?target commit required}"
git diff --quiet HEAD --
if [[ $PWD == /opt/sms-platform ]]; then
    systemctl is-active --quiet sms-main-4h && { echo '临时自动更新尚未结束'; exit 1; }
    test "$(id -u)" = 0
fi
docker compose config -q
bash deploy/backup-verified.sh
docker compose build app
image=$(docker compose config --format json | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["services"]["app"].get("image") or d["name"]+"-app")')
docker run --rm --network none "$image" python -m unittest discover -s tests -p 'test_*policy.py'
# Explicit opt-in only, after backup and image tests, before replacing the app.
if [[ ${SMS_BUILD_REPORT_INDEXES:-0} == 1 ]]; then
    docker compose exec -T db psql -X -U sms_user -d sms_platform -v ON_ERROR_STOP=1 < deploy/report-indexes.sql
fi
if [[ -f docker-compose.override.yml ]]; then
    python3 deploy/runtime-db.py check
    docker compose exec -T db psql -Xq -U sms_user -d sms_platform -v ON_ERROR_STOP=1 < deploy/runtime-grants.sql
    docker compose exec -T db psql -Xq -U sms_user -d sms_platform -v ON_ERROR_STOP=1 < deploy/install-staff.sql
    docker compose up -d --no-deps --no-build --force-recreate app
    python3 deploy/runtime-db.py check
    docker compose exec -T nginx nginx -s reload
else
    python3 deploy/runtime-db.py apply
fi
python3 deploy/runtime-db.py check
bash deploy/verify-release.sh "$1"
if [[ $PWD == /opt/sms-platform ]]; then
    install -m 644 deploy/sms-verified-backup.{service,timer} /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now sms-verified-backup.timer
    systemctl is-active sms-verified-backup.timer
    systemctl list-timers sms-verified-backup.timer --no-pager
fi
