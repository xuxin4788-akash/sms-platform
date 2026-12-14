#!/usr/bin/env bash
# One-off, manual only. Run from the production Compose directory.
set -euo pipefail
mode=${1:-preview}
case "$mode" in
  status|preview) ;;
  apply|undo)
    umask 077
    mkdir -p /opt/sms-platform-backup
    dump=$(mktemp "/opt/sms-platform-backup/sms-v1-$mode-XXXXXXXX.dump")
    docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$dump"
    docker compose exec -T db pg_restore -f /dev/null < "$dump"
    echo "Backup: $dump"
    ;;
  *) echo 'Usage: bash scripts/restore_sms_v1.sh [status|preview|apply|undo]' >&2; exit 2 ;;
esac

docker compose exec -T app python - "$mode" <<'PY'
import os
import sys
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
import psycopg2
from psycopg2.extras import execute_values

mode = sys.argv[1]
teams = {'AG-MX': 2, 'AK-MX': 17}
# Caps from the approved October 9-31 and November 1-25 reports (Caracas).
limits = {
    'OUT-50': (3555, 6773), 'OUT-51': (4556, 5096), 'OUT-54': (3600, 5533),
    'OUT-53': (3556, 4461), 'OUT-52': (3493, 4393), 'OUT-09': (0, 4388),
    'OUT-06': (0, 3985), 'OUT-08': (0, 3672), 'OUT-07': (0, 3536),
    'Leo_S2_408': (5939, 0), 'Leo_S2_401': (2968, 0), 'S-3W3T003': (2102, 0),
    'Leo_S2_402': (1846, 0), 'S-1W3004': (1353, 0), 'Leo_S2_404': (718, 0),
    'JZM-S1-004': (523, 0), 'Leo_S2_407': (464, 0),
    'Leo_S2_403': (196, 0), 'S-3W3T004': (122, 0), 'Leo_S2_410': (6, 0),
}
def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)

# Postgres NOW() groups rows inserted in one transaction. The legacy log
# was committed separately. Use all accounts as competing events.
match_sql = """
WITH batches AS (
  SELECT created_at AS ts, NULL::int AS log_id, count(*) AS n,
    array_agg(id ORDER BY id) FILTER (WHERE created_by IS NULL
      AND coalesce(api_msg,'') NOT LIKE '%simulado%') AS ids,
    count(*) FILTER (WHERE created_by IS NULL
      AND coalesce(api_msg,'') NOT LIKE '%simulado%') AS qty,
    sum(billed_segments) FILTER (WHERE created_by IS NULL
      AND coalesce(api_msg,'') NOT LIKE '%simulado%') AS seg,
    bool_and(coalesce(api_config_id=1 AND billed_segments>0
      AND retry_history='[]' AND coalesce(request_id,'')=''
      AND (coalesce(submitted_at,sent_at,created_at)-interval '4 hours')::date=(created_at-interval '4 hours')::date
      AND status IN ('sent','failed','delivered'),false)) AS ok
  FROM sms_records
  WHERE created_at >= '2026-10-09 03:59:00'
    AND created_at < '2026-11-26 04:01:00'
  GROUP BY created_at
), logs AS (
  SELECT created_at AS ts,id AS log_id,
    CASE WHEN details IS JSON OBJECT THEN details::json END AS j
  FROM send_logs WHERE action='send'
    AND created_at >= '2026-10-09 03:59:00'
    AND created_at < '2026-11-26 04:01:00'
), events AS (
  SELECT ts,log_id,n,ids,qty,seg,ok,NULL::json AS j FROM batches
  UNION ALL
  SELECT ts,log_id,(j->>'phones_count')::bigint,NULL,NULL,NULL,NULL,j
  FROM logs WHERE j->>'phones_count' ~ '^[0-9]{1,10}$'
), checks AS (
  SELECT *,lead(log_id) OVER w AS next_id,lead(ts) OVER w AS t2,lead(j) OVER w AS info,
    lag(ts) OVER w AS prev,lead(ts,2) OVER w AS following_ts
  FROM events WINDOW w AS (PARTITION BY n ORDER BY ts)
), matched AS (
  SELECT *,
    CASE WHEN qty=n AND ok AND info->>'api_configured'='true'
      AND t2<'2026-11-26 04:00:00' AND t2>ts AND t2<=ts+interval '5 seconds'
      AND (prev IS NULL OR prev<t2-interval '60 seconds')
      AND (following_ts IS NULL OR following_ts>ts+interval '60 seconds')
      AND NOT EXISTS (SELECT 1 FROM users WHERE username=info->>'user')
    THEN info->>'user' END AS candidate
  FROM checks WHERE qty>0 AND ts>='2026-10-09 04:00:00'
    AND ts<'2026-11-26 04:00:00'
)
SELECT ts,t2,next_id,candidate,ids,seg FROM matched
WHERE candidate IS NOT NULL
AND (ts-interval '4 hours')::date=(t2-interval '4 hours')::date
ORDER BY ts
"""

def plan(cur):
    cur.execute(match_sql)
    groups = defaultdict(list)
    counts = Counter()
    for ts, log_ts, log_id, name, ids, segments in cur:
        if name not in limits:
            continue
        day = (ts - timedelta(hours=4)).date()
        team = 'AG-MX' if name.startswith('OUT-') else 'AK-MX'
        counts[name, day.month] += len(ids)
        require(counts[name, day.month] <= limits[name][day.month-10], 'Account cap exceeded: '+name)
        groups[team, day].append((ts, log_ts, log_id, name, ids, segments))

    # At 0.004 per segment each multiple of five is an exact cent amount.
    # Hold back the fewest SMS in whole batches to preserve rounding for
    # every VE calendar day, hence also monthly and full-period settlement.
    result = []
    for (team, day), batches in groups.items():
        best = {0: (0, ())}
        for i, batch in enumerate(batches):
            for r, (size, held) in list(best.items()):
                key = (r + batch[5]) % 5
                cost = size + len(batch[4])
                if key not in best or cost < best[key][0]:
                    best[key] = cost, held + (i,)
        skip = best[sum(b[5] for b in batches) % 5][1]
        for i, (ts, log_ts, log_id, name, ids, segments) in enumerate(batches):
            if i not in skip:
                result.extend((sid, team, name, log_id, ts, log_ts) for sid in ids)
    print('Matched before rounding checks:', sum(counts.values()), 'Held:', sum(counts.values())-len(result))
    require(result, 'No safe matches')
    return result

scope = """created_at >= '2026-10-09 04:00' AND created_at < '2026-11-26 04:00'
           AND coalesce(api_msg,'') NOT LIKE '%simulado%'"""
def totals(cur):
    cur.execute("""SELECT count(*),sum(billed_segments),
                 count(*) FILTER (WHERE created_by IS NULL),
                 sum(billed_segments) FILTER (WHERE created_by IS NULL)
                 FROM sms_records WHERE """ + scope)
    return cur.fetchone()

def check_teams(cur):
    cur.execute("""SELECT id,username FROM users WHERE id IN (2,17)
                   AND role='team_admin' AND lower(country)='mx' AND deleted_at IS NULL""")
    require(dict(cur.fetchall()) == {v:k for k,v in teams.items()}, 'Team identity mismatch')
    # Mirror app.py's _unassigned_sms_price and _make_sms_price_resolver.
    # Historical provider 1 may have been removed. Its absence does not
    # establish geography: the approved logins and both team IDs still gate
    # attribution. Never change provider settings to make a check pass.
    cur.execute("SELECT country FROM sms_api_configs WHERE id=1")
    provider = cur.fetchone()
    country = (provider[0] or '').strip().upper() if provider else ''
    cur.execute("SELECT value FROM system_settings WHERE key='sms_unit_price'")
    setting = cur.fetchone()
    default_price = round(Decimal(setting[0] or '0'), 6) if setting else Decimal(0)

    def effective_price(code):
        if code:
            cur.execute("""SELECT coalesce(
                (SELECT unit_price FROM sms_billing_prices
                 WHERE upper(country)=%s AND is_active ORDER BY id LIMIT 1),
                (SELECT unit_price FROM sms_api_configs
                 WHERE upper(country)=%s ORDER BY id LIMIT 1))""", (code, code))
            price = cur.fetchone()[0]
            if price is not None and price > 0:
                return round(Decimal(str(price)), 6)
        return default_price

    pool_price = effective_price(country)
    team_price = effective_price('MX')
    print('Provider 1 country:', repr(provider[0]) if provider else 'missing',
          'unassigned:', pool_price, 'MX:', team_price, 'global:', default_price, flush=True)
    require(country in ('', 'MX', 'MEX', 'MÉX', 'MEXICO', 'MÉXICO'),
            'Provider 1 country conflicts with MX or is unknown; review historical configuration')
    require(pool_price == team_price == Decimal('0.004'),
            'Unassigned and MX rates must both be 0.004; recovery stopped')

def execute(cur):
    cur.execute("SET LOCAL lock_timeout='5s'")
    cur.execute("SET LOCAL statement_timeout='180s'")
    cur.execute("SET LOCAL TIME ZONE 'UTC'")
    cur.execute("SET LOCAL search_path=pg_catalog,public")
    cur.execute("SELECT pg_try_advisory_xact_lock(20261009,20261125)")
    require(cur.fetchone()[0], 'Recovery already running')
    cur.execute("SELECT to_regclass('public.sms_recovery_20261009_v1') IS NOT NULL")
    exists = cur.fetchone()[0]
    if mode == 'status':
        if exists:
            cur.execute('''SELECT a.team, count(*), sum(a.segments),
                        count(*) FILTER (WHERE s.id IS NULL OR s.billed_segments IS DISTINCT FROM a.segments
                          OR s.created_by IS DISTINCT FROM
                            CASE WHEN a.undone_at IS NULL THEN a.owner_id ELSE NULL END),
                        count(a.undone_at)
                        FROM sms_recovery_20261009_v1 a LEFT JOIN sms_records s ON s.id=a.sms_id
                        GROUP BY a.team ORDER BY a.team''')
            for team, n, segments, mismatch, undone in cur.fetchall():
                print(team, 'ledger SMS', n, 'segments', segments, 'undone', undone, 'mismatches', mismatch)
                require(not mismatch, 'Ledger no longer matches SMS records')
        else:
            print('No committed recovery ledger')
        print('Period rows, segments, pending rows, pending segments:', totals(cur))
        return
    require(exists == (mode=='undo'), 'Existing recovery ledger or no previous run to undo')
    check_teams(cur)
    before = totals(cur)
    if mode != 'undo':
        cur.execute("SELECT count(*) FROM sms_records WHERE "+scope+
                    " AND created_by IS NULL AND created_at<'2026-11-01 04:00'")
        require(cur.fetchone()[0]==41853, 'October count changed')
        require(before[2]==84172, 'Unassigned pool changed: '+str(before))
        rows = plan(cur)
        print('Proposed:', dict(Counter(r[1] for r in rows)), 'Pending:', 84172-len(rows))
        if mode=='preview':
            return
        cur.execute("""CREATE TABLE public.sms_recovery_20261009_v1 (
          sms_id integer PRIMARY KEY, team text NOT NULL, source_login text NOT NULL,
          log_id bigint NOT NULL, batch_time timestamp NOT NULL, log_time timestamp NOT NULL,
          owner_id integer, segments integer, applied_at timestamptz DEFAULT now(),
          undone_at timestamptz)""")
        execute_values(cur, """INSERT INTO sms_recovery_20261009_v1
          (sms_id,team,source_login,log_id,batch_time,log_time) VALUES %s""", rows, page_size=2000)
        for team in sorted(set(r[1] for r in rows)):
            cur.execute("""INSERT INTO users(username,password_hash,full_name,role,team_creator_id,
                      country,is_active,deleted_at,session_token,daily_limit)
                      VALUES(%s,'!',%s,'team_member',%s,'mx',false,now(),NULL,0) RETURNING id""",
                      ('archive_v1_'+team, 'Historico estimado '+team, teams[team]))
            uid = cur.fetchone()[0]
            cur.execute("""UPDATE sms_recovery_20261009_v1 a SET owner_id=%s,segments=s.billed_segments
                       FROM sms_records s WHERE s.id=a.sms_id AND a.team=%s AND s.created_by IS NULL""",
                       (uid, team))
        cur.execute("ALTER TABLE sms_recovery_20261009_v1 ALTER owner_id SET NOT NULL, ALTER segments SET NOT NULL")
    cur.execute("""SELECT team,count(*),sum(segments),sum(segments)*0.004
                   FROM sms_recovery_20261009_v1 WHERE undone_at IS NULL GROUP BY team""")
    stats = cur.fetchall()
    require(stats, 'Already undone')
    for team,n,seg,price in stats:
        print(team, 'SMS', n, 'segments', seg, 'MX rate cost',price)
        require(n <= {'AG-MX':60597,'AK-MX':16237}[team] and seg%5==0, 'Cap or rounding mismatch')
    n = sum(r[1] for r in stats)
    seg = sum(r[2] for r in stats)
    sign = 1 if mode=='apply' else -1
    prior, target = ('NULL','a.owner_id') if sign==1 else ('a.owner_id','NULL')
    cur.execute(f"""UPDATE sms_records s SET created_by={target}
      FROM sms_recovery_20261009_v1 a JOIN users u ON u.id=a.owner_id
      WHERE s.id=a.sms_id AND s.created_at=a.batch_time AND s.billed_segments=a.segments
        AND s.created_by IS NOT DISTINCT FROM {prior} AND a.undone_at IS NULL
        AND u.username='archive_v1_'||a.team AND u.deleted_at IS NOT NULL AND NOT u.is_active
        AND u.team_creator_id=CASE a.team WHEN 'AG-MX' THEN 2 WHEN 'AK-MX' THEN 17 END""")
    require(cur.rowcount==n, 'Concurrent edit or owner mismatch')
    after = totals(cur)
    require(after==(before[0],before[1],before[2]-sign*n,before[3]-sign*seg), 'Totals changed')
    cur.execute(f"""SELECT count(*),sum(s.billed_segments) FROM sms_attempts s
        JOIN sms_recovery_20261009_v1 a ON a.sms_id=s.id
        WHERE s.created_by IS NOT DISTINCT FROM {target} AND s.retry_index=0
          AND s.billed_segments=a.segments""")
    require(cur.fetchone()==(n,seg), 'Billing view mismatch')
    if mode=='undo':
        cur.execute("UPDATE sms_recovery_20261009_v1 SET undone_at=now()")
    cur.execute('''SELECT count(*) FROM (
        SELECT team,(batch_time-interval '4 hours')::date FROM sms_recovery_20261009_v1
        GROUP BY 1,2 HAVING sum(segments)%5 <> 0) AS invalid''')
    require(cur.fetchone()[0]==0, 'Daily rounding mismatch')
    print('Period rows, segments, pending rows, pending segments:', before, '->',after)

def refresh_cache():
    # API requests upsert these rows continuously. Never invalidate them in
    # the recovery snapshot or replay a committed recovery on a cache error.
    import time
    for attempt in range(3):
        try:
            with psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5) as cache:
                cache.set_session(isolation_level='READ COMMITTED')
                with cache.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout='2s'")
                    cur.execute("SET LOCAL statement_timeout='5s'")
                    cur.execute("DELETE FROM public.stats_cache")
            print('Stats cache cleared')
            return
        except psycopg2.Error as exc:
            print('Cache refresh failed:', exc.pgcode or type(exc).__name__, file=sys.stderr)
            if attempt < 2:
                time.sleep(attempt + 1)
    print('WARNING: recovery committed. Do not repeat. Cached reports may lag 15 minutes.', file=sys.stderr)


read_only = mode in ('preview', 'status')
with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
    conn.set_session(isolation_level='REPEATABLE READ', readonly=read_only)
    with conn.cursor() as cur:
        execute(cur)
print(mode, 'OK', '' if read_only else '(committed)', flush=True)
if not read_only:
    refresh_cache()
PY
