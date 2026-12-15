#!/usr/bin/env bash
# Manual maintenance only. Preserve the running database's image and named volume.
set -euo pipefail
cd "$(dirname "$0")/.."
die() { echo "$*" >&2; exit 1; }
db_id=$(docker compose ps -q db)
test -n "$db_id" || die "数据库未运行"
volume() {
    docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$1"
}
vol=$(volume "$db_id")
test -n "$vol" || die "未找到现有数据库卷"
docker compose config --format json | python3 -c '
import sys,json
cfg=json.load(sys.stdin)
db=cfg["services"]["db"]
if db.get("ports") or db.get("network_mode") or db.get("image")!="postgres:16-alpine":
    sys.exit("请检查数据库镜像或网络覆盖配置")
mounts=[m for m in db["volumes"] if m["target"]=="/var/lib/postgresql/data"]
if len(mounts)!=1 or cfg["volumes"][mounts[0]["source"]]["name"]!=sys.argv[1]:
    sys.exit("数据库卷不一致，停止")
' "$vol"
test "$(docker inspect -f '{{.Image}}' "$db_id")" = "$(docker image inspect -f '{{.Id}}' postgres:16-alpine)" || die "本地镜像与运行版本不一致，停止"
check_db() {
    docker compose exec -T app python -B - <<'PY'
import os, psycopg2
from urllib.parse import urlsplit
url = os.environ['DATABASE_URL']
if urlsplit(url).hostname != 'db':
    raise SystemExit("应用未使用 db 内网地址")
with psycopg2.connect(url,connect_timeout=5) as conn:
    conn.set_session(readonly=True)
    with conn.cursor() as cur:
        cur.execute("SELECT system_identifier FROM pg_control_system()")
        print(cur.fetchone()[0])
        cur.execute("SELECT quota_country FROM sms_records LIMIT 0")
PY
}
before=$(check_db)
test -n "$before" || die "未能核对数据库标识"
if test -n "$(docker port "$db_id")"; then
    umask 077
    mkdir -p /opt/sms-platform-backup
    backup=$(mktemp /opt/sms-platform-backup/private-db-XXXXXXXX.dump)
    docker compose exec -T db sh -ec 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$backup"
    test -s "$backup"
    docker compose exec -T db pg_restore -l < "$backup" >/dev/null
    echo "备份目录可读 $backup"
    docker compose up -d --no-deps --force-recreate --pull never --wait --wait-timeout 120 db
    db_id=$(docker compose ps -q db)
    test "$(volume "$db_id")" = "$vol" || die "数据卷校验失败"
    test "$(check_db)" = "$before" || die "数据库标识不一致"
    # Flush stale worker connections after the PostgreSQL restart.
    docker compose restart --no-deps app
fi
bindings=$(docker port "$db_id")
test -z "$bindings" || die "数据库仍有宿主机映射"
test "$(check_db)" = "$before" || die "应用内网连接检查失败"
docker compose exec -T app python -B - <<'PY'
import time,urllib.request
for _ in range(40):
    try:
        with urllib.request.urlopen('http://127.0.0.1:5000/', timeout=4) as r:
            if r.status == 200:
                break
    except OSError:
        pass
    time.sleep(2)
else:
    raise SystemExit("应用启动检查失败，请检查 app 日志")
PY
docker compose exec -T nginx nginx -t
docker compose exec -T nginx nginx -s reload
docker compose ps
echo "已确认数据库无端口映射，原卷、数据库标识、应用内网连接和首页检查通过"
