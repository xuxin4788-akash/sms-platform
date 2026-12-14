#!/usr/bin/env bash
# Only aggregate output. No restore mode, DDL, temp tables, or app imports.
set -euo pipefail
docker compose exec -T app python - <<'PY'
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import os
import psycopg2

START = datetime(2026, 10, 9, 4)
END = datetime(2026, 11, 26, 4)
VE = timedelta(hours=4)
FIVE = timedelta(seconds=5)
MINUTE = timedelta(seconds=60)
CAP = {
    'OUT-50': (3555, 6773), 'OUT-51': (4556, 5096), 'OUT-54': (3600, 5533),
    'OUT-53': (3556, 4461), 'OUT-52': (3493, 4393), 'OUT-09': (0, 4388),
    'OUT-06': (0, 3985), 'OUT-08': (0, 3672), 'OUT-07': (0, 3536),
}

def check(ok, message):
    if not ok:
        raise RuntimeError(message)

def load(cur):
    cur.execute("SET LOCAL statement_timeout = '180s'")
    cur.execute("SET LOCAL lock_timeout = '3s'")
    cur.execute("SET LOCAL search_path = pg_catalog, public")
    cur.execute("SHOW transaction_read_only")
    check(cur.fetchone()[0] == 'on', 'Read only transaction required')
    cur.execute("""SELECT a.log_id, a.source_login, a.batch_time, a.log_time, a.team,
                  count(*), bool_and(coalesce(a.undone_at IS NULL AND s.created_by=a.owner_id
                  AND s.created_at=a.batch_time AND s.billed_segments=a.segments
                  AND u.team_creator_id=CASE a.team WHEN 'AG-MX' THEN 2 WHEN 'AK-MX' THEN 17 END,
                  false))
                  FROM sms_recovery_20261009_v1 a
                  LEFT JOIN sms_records s ON a.sms_id=s.id
                  LEFT JOIN users u ON a.owner_id=u.id
                  GROUP BY 1,2,3,4,5""")
    used = {}
    for lid, login, ts, lt, team, n, ok in cur:
        check(ok and lid not in used, 'First recovery ledger mismatch')
        used[lid] = (login, ts, lt, team, n)

    # Include owned rows, all API configs, and other teams as competitors.
    span = (START-MINUTE, END+MINUTE)
    cur.execute("""SELECT created_at,count(*),sum(billed_segments),
        count(*) FILTER (WHERE created_by IS NULL AND coalesce(api_msg,'') NOT LIKE '%%simulado%%'),
        bool_and(coalesce(api_config_id=1 AND billed_segments>0 AND retry_history='[]'
          AND coalesce(request_id,'')='' AND status IN ('sent','failed','delivered')
          AND lower(coalesce(api_msg,'')) NOT LIKE '%%simulado%%'
          AND (coalesce(submitted_at,sent_at,created_at)-interval '4 hours')::date
              =(created_at-interval '4 hours')::date,false))
        FROM sms_records WHERE created_at >= %s AND created_at < %s
        GROUP BY created_at ORDER BY created_at""", span)
    batches = defaultdict(list)
    details = {}
    for ts, n, seg, pending, eligible in cur:
        batches[n].append(ts)
        details[ts] = (n, seg, pending, eligible)

    cur.execute("""WITH logs AS (
        SELECT id,created_at,CASE WHEN details IS JSON OBJECT THEN details::json END j
        FROM send_logs WHERE action='send' AND created_at >= %s AND created_at < %s)
        SELECT id,created_at,j->>'user',(j->>'phones_count')::bigint,j->>'api_configured'
        FROM logs WHERE j->>'phones_count' ~ '^[0-9]{1,10}$' ORDER BY created_at,id""", span)
    logs = defaultdict(list)
    targets = []
    for lid, lt, login, n, configured in cur:
        logs[n].append(lt)
        if START <= lt < END and configured == 'true' and login in CAP and n:
            targets.append((lid, lt, login, n))
    cur.execute("SELECT username FROM users WHERE username=ANY(%s)", (list(CAP),))
    check(not cur.fetchall(), 'Historical username now exists; review account scope')
    return used, batches, details, logs, targets

def day(ts):
    return (ts-VE).date()

def classify(lt, n, batches, details, logs):
    # Look backward from each log, then forward from the selected batch.
    # No nearest-neighbour guesses, no reuse of another team's batch.
    b, l = batches[n], logs[n]
    end = bisect_right(b, lt)
    start = bisect_left(b, lt-MINUTE)
    if start == end:
        return 'no_same_size_in_60s', None
    ts = b[end-1]
    if ts == lt or end-bisect_left(b, lt-FIVE) > 1:
        return 'time_tie_or_multiple_5s', None
    if lt-ts > FIVE:
        return ('lag_5_60s' if end-start == 1 else 'multiple_delayed'), None
    if not START <= ts < END or day(ts) != day(lt):
        return 'boundary', None
    _, seg, pending, eligible = details[ts]
    if pending != n:
        return 'owned_or_mixed_batch', None
    if not eligible:
        return 'record_filter', None
    if bisect_right(l, ts+FIVE)-bisect_left(l, ts) != 1:
        return 'multiple_logs_5s', None
    if end-start != 1 or bisect_right(l, ts+MINUTE)-bisect_left(l, ts) != 1:
        return 'competitor_60s', (ts, seg)
    # A log before the batch or a batch after this log cannot be the counterpart.
    previous_log = bisect_left(l, ts) > bisect_left(l, lt-MINUTE)
    later_batch = bisect_right(b, ts+MINUTE) > end
    reason = 'v1_spacing_only' if previous_log or later_batch else 'v1_held'
    return reason, (ts, seg)

def rounding_hold(group):
    # Same whole-batch minimum holdback as v1, per Caracas calendar day.
    best = {0: (0, ())}
    for i, (n, seg) in enumerate(group):
        for rem, (size, ids) in list(best.items()):
            key = (rem+seg) % 5
            if key not in best or size+n < best[key][0]:
                best[key] = size+n, ids+(i,)
    return set(best[sum(seg for n, seg in group) % 5][1])

def report(used, batches, details, logs, targets):
    raw, recovered, remaining, reasons = Counter(), Counter(), Counter(), Counter()
    groups = defaultdict(list)
    picked = set()
    review = Counter()
    for lid, lt, name, n in targets:
        raw[name, day(lt).month] += n
        if lid in used:
            login, ts, logged, team, size = used[lid]
            check((login, logged, team, size)==(name, lt, 'AG-MX', n), 'Used log mismatch')
            recovered[name] += n
            continue
        remaining[name] += n
        reason, pair = classify(lt, n, batches, details, logs)
        reasons[reason] += n
        if pair:
            ts, seg = pair
            check(ts not in picked, 'Reused batch')
            picked.add(ts)
            if reason == 'competitor_60s':
                review[name] += n  # unique within 5s only; excluded from strict candidates
            else:
                groups[day(ts)].append((name, n, seg))
    check(all((raw[name,10], raw[name,11])==CAP[name] for name in CAP), 'Log totals changed')
    check(sum(recovered.values())==sum(r[4] for r in used.values() if r[3]=='AG-MX'),
          'Missing ledger log')
    pending = sum(v[2] for ts,v in details.items() if START<=ts<END)
    print('v1_AG',sum(recovered.values()),'AG_remaining_logs',sum(remaining.values()),
          'period_unassigned_all_teams',pending)
    check((sum(recovered.values()),pending)==(22451,46864), 'Unexpected production baseline')
    check(sum(reasons.values())==38146, 'Log reconciliation failed')
    for reason, count in sorted(reasons.items()):
        print(reason, count)
    check(reasons['v1_held']<=1057, 'First-pass hold count inconsistent')
    selected, segments, held = Counter(), 0, 0
    for group in groups.values():
        skip = rounding_hold([(n,seg) for _,n,seg in group])
        for i,(name,n,seg) in enumerate(group):
            if i in skip:
                held += n
            else:
                selected[name] += n
                segments += seg
    print('account v1 remaining_logs v2_candidate review_5s_only')
    for name in sorted(CAP):
        print(name,recovered[name],remaining[name],selected[name],review[name])
    count = sum(selected.values())
    check(count+held==reasons['v1_held']+reasons['v1_spacing_only'], 'Candidate mismatch')
    print('review_5s_only_excluded',sum(review.values()))
    print('rounding_hold',held,'candidate_SMS',count,'candidate_segments',segments,
          'reference_cost_at_0.004',format(segments*4/1000,'.2f'),'still_unresolved',38146-count)
    print('READ ONLY - no changes')

if __name__ == '__main__':
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            data = load(cur)
    report(*data)
PY
