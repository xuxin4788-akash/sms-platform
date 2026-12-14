"""Manual AG-MX transfer. The Compose wrapper streams the audit module first."""
if 'report' not in globals():
    from audit_ag_mx_v2 import (Counter, Decimal, check, load, report, os, psycopg2, sys)

EXPECTED = {'strict': (130, 130), 'team': (21150, 21540)}
REVIEWED = {
    'AG_MX_candidate': (394, 22966, 23457),
    'other_or_unknown_login': (442, 12589, 12738),
    'overlaps_other_scope': (1, 40, 40),
    'owned_or_mixed': (1, 1, 1),
    'record_or_id_check': (2, 60, 79),
}
SMS, SEG, COST = 21280, 21670, Decimal('86.68')


def plan(cur, applying):
    data = load(cur, team_mode=True, applying=applying)
    strict, team, totals, held, selected = report(*data)
    check({k:(v['groups'],v['sms'],v['segments']) for k,v in totals.items()} == REVIEWED
          and (held['sms'],held['segments']) == (1816,1917)
          and +selected == Counter({'OUT-09':14,'OUT-51':116}), 'Reviewed groups changed')
    check(not strict.keys() & team.keys(), 'Duplicate batch')
    details = data[2]
    for kind, batches in [('team',team), ('strict',strict)]:
        check(tuple(sum(details[t][i] for t in batches) for i in (0,1)) == EXPECTED[kind],
              'Unexpected batch totals')
    return strict | team


def archive(cur, writing):
    cur.execute("""SELECT id FROM users WHERE username='archive_v1_AG-MX'
        AND team_creator_id=2 AND role='team_member' AND lower(country)='mx'
        AND deleted_at IS NOT NULL AND NOT is_active""" + (' FOR SHARE' if writing else ''))
    rows = cur.fetchall()
    check(len(rows)==1, 'Missing or changed AG-MX archive')
    uid = rows[0][0]
    cur.execute("""SELECT count(*),sum(segments),count(undone_at) FROM sms_recovery_20261009_v1
                   WHERE team='AG-MX' AND owner_id=%s""", (uid,))
    check(cur.fetchone()==(22451,23080,0), 'First recovery changed')
    return uid


def rates(cur):
    # Mirror app.py _make_sms_price_resolver and _unassigned_sms_price.
    cur.execute("SELECT value FROM system_settings WHERE key='sms_unit_price'")
    row = cur.fetchone()
    default = round(float(row[0] or 0),6) if row else 0
    cur.execute("SELECT country FROM team_config WHERE id=1")
    row = cur.fetchone()
    fallback = (row[0] or '').strip().upper() if row else ''
    cur.execute("SELECT country FROM sms_api_configs WHERE id=1")
    row = cur.fetchone()
    pool = (row[0] or '').strip().upper() if row else ''
    check(pool in ('','MX','MEX','MEXICO','MÉXICO'), 'Provider country changed')
    prices = {}
    for table, cond in [('sms_billing_prices','WHERE is_active'), ('sms_api_configs','')]:
        cur.execute(f"SELECT upper(country),unit_price FROM {table} {cond} ORDER BY id")
        first = set()
        for country, price in cur:
            if country and country not in first and price is not None:
                prices.setdefault(country,round(float(price),6))
            first.add(country)

    def price_for(code):
        return prices[code] if prices.get(code,0)>0 else default

    cur.execute('SELECT id,country FROM users')
    result = {uid:price_for((code or '').strip().upper() or fallback) for uid,code in cur}
    result[None] = price_for(pool)
    return result


def settlement(cur):
    # Every platform account, plus the unassigned pool. Only Oct/Nov can change.
    cur.execute("""SELECT EXTRACT(month FROM created_at-interval '4 hours')::int,
                   created_by,count(*),sum(billed_segments)
                   FROM sms_attempts WHERE created_at >= '2026-10-01 04:00'
                   AND created_at < '2026-12-01 04:00' AND billed_segments>0
                   AND coalesce(api_msg,'') NOT LIKE '%simulado%' GROUP BY 1,2""")
    return {(month,uid):(n,int(seg)) for month,uid,n,seg in cur}


def reconcile(before, after, price, uid, sign):
    check(price[uid]==price[None]==0.004, 'MX and unassigned rates must both be 0.004')
    for key in before.keys() | after.keys():
        if key[1] not in (None,uid):
            check(before.get(key)==after.get(key), 'Another account changed')
    for months in [(10,), (11,), (10,11)]:
        def summary(rows):
            counts, segments = Counter(), Counter()
            for (month,owner),(n,seg) in rows.items():
                if month in months:
                    counts[owner] += n
                    segments[owner] += seg
            costs = {k:Decimal(str(round(s*price[k],2))) for k,s in segments.items()}
            return (sum(counts.values()),sum(segments.values()),sum(costs.values(),Decimal(0))), counts, segments, costs

        old, new = summary(before), summary(after)
        check(old[0]==new[0], 'Platform counts, segments or cost changed')
        delta = []
        for i in (1,2,3):
            gain = new[i].get(uid,0)-old[i].get(uid,0)
            check(gain==old[i].get(None,0)-new[i].get(None,0), 'Unbalanced transfer')
            delta.append(gain)
        check(delta[2]==delta[1]*Decimal('0.004'), 'Rounding mismatch')
        print('VE',months,'platform SMS/segments/cost',old[0],'->',new[0],'AG-MX delta',delta)
    check(delta==[sign*SMS,sign*SEG,sign*COST], 'Unexpected AG-MX change')


def ledger(cur, uid, undone, staged=False):
    cur.execute("""SELECT a.kind,count(*),sum(a.segments),
            bool_and(a.owner_id=%s AND (a.undone_at IS NOT NULL)=%s
              AND a.batch_time >= '2026-10-09 04:00' AND a.batch_time < '2026-11-26 04:00'
              AND s.id IS NOT NULL AND s.created_at IS NOT DISTINCT FROM a.batch_time
              AND s.billed_segments IS NOT DISTINCT FROM a.segments
              AND s.created_by IS NOT DISTINCT FROM CASE WHEN %s THEN NULL ELSE a.owner_id END
              AND v.sms_id IS NULL)
            FROM sms_recovery_20261009_v2 a LEFT JOIN sms_records s ON s.id=a.sms_id
            LEFT JOIN sms_recovery_20261009_v1 v ON v.sms_id=a.sms_id GROUP BY 1""", (uid,undone,undone or staged))
    check({k:(n,seg,ok) for k,n,seg,ok in cur}==
          {k:(n,seg,True) for k,(n,seg) in EXPECTED.items()}, 'Ledger or owner mismatch')
    cur.execute("""SELECT (batch_time-interval '4 hours')::date,sum(segments)
                   FROM sms_recovery_20261009_v2 GROUP BY 1 HAVING sum(segments)%5<>0""")
    check(not cur.fetchall(), 'Daily rounding mismatch')


def execute(cur, mode):
    writing = mode in ('apply','undo')
    cur.execute("SET LOCAL search_path=pg_catalog,public")
    cur.execute("SET LOCAL TIME ZONE 'UTC'")
    cur.execute("SET LOCAL lock_timeout='3s'")
    cur.execute("SET LOCAL statement_timeout='180s'")
    if writing:
        cur.execute("LOCK TABLE system_settings, sms_billing_prices, sms_api_configs, team_config IN SHARE MODE")
    cur.execute('SELECT pg_try_advisory_xact_lock(20261009,20261125)')
    check(cur.fetchone()[0], 'Recovery already running')
    cur.execute("SELECT to_regclass('public.sms_recovery_20261009_v2') IS NOT NULL")
    exists = cur.fetchone()[0]
    uid = archive(cur,writing)
    if mode=='status':
        if not exists:
            print('No committed v2 ledger')
            return
        cur.execute('SELECT bool_and(undone_at IS NOT NULL) FROM sms_recovery_20261009_v2')
        undone = cur.fetchone()[0]
        ledger(cur,uid,undone)
        print('v2', 'undone' if undone else 'applied', 'SMS',SMS,'segments',SEG,'ledger verified')
        return
    check(mode in ('apply','preview','undo'), 'Unexpected mode')
    check(exists==(mode=='undo'), 'Already processed or no v2 ledger to undo. Run status.')
    price = rates(cur)
    check(price[uid]==price[None]==0.004, 'Unexpected archive or pool price')
    if mode!='undo':
        batches = plan(cur,writing)
        print('AG-MX proposed SMS',SMS,'segments',SEG,'cost',COST)
        if mode=='preview':
            return
        cur.execute("""CREATE TABLE public.sms_recovery_20261009_v2 (
            sms_id integer PRIMARY KEY, batch_time timestamp NOT NULL, kind text NOT NULL,
            segments integer NOT NULL, owner_id integer NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now(), undone_at timestamptz)""")
        cur.execute("""INSERT INTO sms_recovery_20261009_v2
                   (sms_id,batch_time,kind,segments,owner_id)
                   SELECT s.id,s.created_at,b.kind,s.billed_segments,%s
                   FROM sms_records s JOIN unnest(%s::timestamp[],%s::text[]) b(ts,kind)
                   ON s.created_at=b.ts WHERE s.created_by IS NULL""",
                   (uid,list(batches),list(batches.values())))
    ledger(cur,uid,False,staged=mode=='apply')
    before = settlement(cur)
    sign = 1 if mode=='apply' else -1
    original, target = (None,uid) if sign==1 else (uid,None)
    cur.execute("""UPDATE sms_records s SET created_by=%s FROM sms_recovery_20261009_v2 a
                WHERE s.id=a.sms_id AND s.created_by IS NOT DISTINCT FROM %s
                AND s.created_at=a.batch_time AND s.billed_segments=a.segments
                AND a.undone_at IS NULL""",(target,original))
    check(cur.rowcount==SMS, 'Concurrent change or already undone')
    if mode=='undo':
        cur.execute("UPDATE sms_recovery_20261009_v2 SET undone_at=now()")
    ledger(cur,uid,mode=='undo')
    cur.execute("""SELECT count(*),count(distinct a.sms_id),sum(s.billed_segments)
                   FROM sms_attempts s JOIN sms_recovery_20261009_v2 a ON s.id=a.sms_id
                   WHERE s.retry_index=0 AND s.created_by IS NOT DISTINCT FROM %s
                   AND s.billed_segments=a.segments""",(target,))
    check(cur.fetchone()==(SMS,SMS,SEG), 'Billing view mismatch')
    check(rates(cur)==price,'Pricing changed')
    reconcile(before,settlement(cur),price,uid,sign)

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


def run_manual_recovery():
    mode = sys.argv[1]
    check(mode in ('preview','apply','status','undo'), 'Invalid mode')
    read_only = mode in ('preview','status')
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(isolation_level='REPEATABLE READ', readonly=read_only)
        with conn.cursor() as cur:
            execute(cur, mode)
    print(mode,'OK','' if read_only else '(committed)',flush=True)
    if not read_only:
        refresh_cache()
