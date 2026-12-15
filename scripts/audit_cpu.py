"""Host-side sampler for the Compose PostgreSQL container. No query text leaves PostgreSQL."""

import os
import subprocess
import time
from collections import Counter

SQL = r"""
BEGIN READ ONLY;
SET LOCAL statement_timeout='3s';
SET LOCAL lock_timeout='500ms';
SELECT 'guard',current_setting('transaction_read_only'),count(*)>0 AND bool_and(is_active IS FALSE)
FROM email_config;
SELECT 'db',blks_hit,blks_read,temp_bytes,deadlocks FROM pg_stat_database WHERE datname=current_database();
SELECT 'pid',pid,backend_type,coalesce(state,'-'),coalesce(wait_event_type,'cpu/runnable'),
       coalesce(query_id::text,'-'),coalesce(leader_pid,pid),
       CASE WHEN state='active' THEN round(extract(epoch FROM clock_timestamp()-query_start)::numeric,2) END,
       CASE WHEN query ~* 'sms_attempts' AND query ~* 'group by [^;]*,(r[.]){0,1}phone' THEN 'sms-touch'
            WHEN query ~* 'per_phone' THEN 'sms-overview'
            WHEN query ~* 'sms_attempts' AND query ~* 'count\s*\(distinct' THEN 'sms-distinct'
            WHEN query ~* 'sms_attempts' THEN 'sms-attempts'
            WHEN query ~* 'sms_records' THEN 'sms-records'
            WHEN query ~* 'email_records' THEN 'mail'
            WHEN query ~* 'infinity_cdr' THEN 'cdr'
            WHEN query ~* 'voice_records' THEN 'voice'
            WHEN query ~* 'contacts' THEN 'contacts'
            ELSE 'other' END
FROM pg_stat_activity WHERE pid<>pg_backend_pid();
ROLLBACK;
"""
CMD = r"""
psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"
for f in /proc/[0-9]*/stat; do
    if read -r line < "$f" 2>/dev/null; then printf 'proc|%s\n' "$line"; fi
done
"""


def sample():
    data = subprocess.run(
        ["docker", "compose", "exec", "-T", "db", "sh", "-ec", CMD],
        input=SQL,
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    ticks, meta, stats, paused = {}, {}, None, False
    for line in data.stdout.splitlines():
        tag, *v = line.split("|")
        if tag == "guard":
            paused = v == ["on", "t"]
        elif tag == "db":
            stats = list(map(int, v))
        elif tag == "pid":
            meta[v[0]] = v[1:]
        elif tag == "proc":
            left, right = v[0].rsplit(")", 1)
            fields = right.split()
            ticks[left.split()[0], fields[19]] = int(fields[11]) + int(fields[12])
    if not paused or not stats or not ticks:
        raise SystemExit("STOP: check SMTP pause, read-only mode and procfs")
    return time.monotonic(), ticks, meta, stats


def main():
    hz = os.sysconf("SC_CLK_TCK")
    start, prev, _, base = sample()
    last = start
    totals, seen = Counter(), Counter()
    print("READ ONLY, SMTP paused. PID CPU% = one core. Query labels are samples only.")
    for _ in range(30):
        time.sleep(2)
        now, cur, info, stats = sample()
        hot = []
        for key, count in cur.items():
            pid = key[0]
            delta = count - prev.get(key, count)
            if delta <= 0 or pid not in info:
                continue
            totals[key] += delta
            cpu = delta * 100 / hz / (now - last)
            if cpu >= 1:
                hot.append((round(cpu, 1), pid, *info[pid]))
        for row in info.values():
            if row[1] == "active":
                seen[row[0], row[3], row[-1]] += 1
        print(
            time.strftime("%H:%M:%S"),
            "CPU% pid backend state wait queryID leader age_s family",
            sorted(hot, reverse=True)[:4],
        )
        prev, last = cur, now
    print("Top PID / observed CPU seconds", [(k[0], round(n / hz, 2)) for k, n in totals.most_common(8)])
    print("Active samples by backend, queryID and family", seen.most_common(12))
    print(
        "Seconds",
        round(last - start, 1),
        "DB delta hit/read/temp_bytes/deadlocks",
        [x - y for x, y in zip(stats, base)],
        "SMTP paused",
    )


if __name__ == "__main__":
    main()
