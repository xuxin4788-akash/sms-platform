"""Manual phase 3, daily option only. Use restore_sms_v3.sh for backup and execution."""
import os
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import psycopg2

from audit_ag_mx_v2 import START, END, check, day
from audit_ag_mx_v3 import collect, combine, replay
from restore_sms_v2 import archive, ledger as verify_v2, rates, refresh_cache

SOURCES = {'strict_hold': (527,569), 'team_hold': (1327,1389), 'forced_AG': (10888,11002)}
MONTHS = {10:(3700,3795), 11:(9042,9165)}
TOTAL = (12742,12960)
RATE = Decimal('0.004')
REASONS = {'strict_hold':(933,991), 'team_hold':(1816,1917), 'forced_AG':(11131,11249),
           'overlap':(1272,1303), 'record_check':(180,180), 'unbalanced':(6,6)}


def aggregate(rows):
    sums = defaultdict(lambda: (0,0))
    for key,n,s in rows:
        a,b = sums[key]
        sums[key] = a+n,b+s
    return dict(sums)


def validated_days(rows):
    # Input rows are (timestamp, source, sms, segments).
    check(aggregate((k,n,s) for t,k,n,s in rows)==SOURCES, 'Source totals changed')
    check(aggregate((day(t).month,n,s) for t,k,n,s in rows)==MONTHS, 'Month totals changed')
    check(all(START<=t<END and s>=n>0 for t,k,n,s in rows), 'Invalid recovery scope')
    days = aggregate((day(t),n,s) for t,k,n,s in rows)
    check(all(s%5==0 for n,s in days.values()), 'Daily rounding mismatch')
    check(aggregate((0,n,s) for n,s in days.values())=={0:TOTAL}, 'Wrong transfer size')
    return days


def plan(cur, applying):
    data,done = replay(cur, applying=applying)
    members = {}
    groups = collect(cur,data,done,members)
    check(aggregate((g.source,g.sms,g.segments) for g in groups)==REASONS,
          'Phase 3 audit changed')
    daily,held = combine([g for g in groups if g.source in SOURCES],lambda d:d)
    check((sum(g.sms for g in held),sum(g.segments for g in held))==(1138,1197),
          'Daily hold changed')
    batches = {}
    for g in daily:
        qty = seg = 0
        for t in members[g.ts]:
            n,s,pending,ok = data[2][t]
            check(t not in done and t not in batches and day(t)==day(g.ts) and pending==n and ok,
                  'Duplicate, ineligible or recovered batch')
            batches[t] = (g.source,n,s)
            qty += n
            seg += s
        check((qty,seg)==(g.sms,g.segments), 'Incomplete group')
    days = validated_days([(t,*values) for t,values in batches.items()])
    print('Plan A AG-MX SMS 12742 segments 12960 USD 51.84, days',len(days))
    return batches,days


def snapshot(cur):
    # Keep all other dates in a separate bucket for the all-time platform check.
    cur.execute("""SELECT CASE WHEN created_at >= '2026-10-01 04:00'
                     AND created_at < '2026-12-01 04:00'
                     THEN (created_at-interval '4 hours')::date END,
                   created_by,count(*),sum(billed_segments)
                   FROM sms_attempts WHERE billed_segments>0
                   AND coalesce(api_msg,'') NOT LIKE '%simulado%' GROUP BY 1,2""")
    return {(d,u):(n,int(s)) for d,u,n,s in cur}


def totals(rows,prices):
    # Mirror platform settlement: round per account after summing over the period.
    accounts = aggregate((u,n,s) for (d,u),(n,s) in rows.items())
    amount = sum((Decimal(str(round(s*prices[u],2))) for u,(n,s) in accounts.items()),Decimal(0))
    return sum(n for n,s in accounts.values()),sum(s for n,s in accounts.values()),amount


def reconcile(before,after,prices,uid,days,sign):
    reconcile_transfers(before,after,prices,{uid:days},sign)


def reconcile_transfers(before,after,prices,transfers,sign):
    """Simultaneous archive transfers. Verify each archive and the shared pool."""
    check(None not in transfers and sign in (-1,1), 'Invalid transfer')
    check(all(prices[u]==0.004 for u in [None,*transfers]), 'Pool and archive prices must both be 0.004')
    expected = before.copy()
    for uid,days in transfers.items():
        for d,(qty,seg) in days.items():
            for owner,factor in ((uid,sign),(None,-sign)):
                n,s = expected.get((d,owner),(0,0))
                n,s = n+factor*qty,s+factor*seg
                check(s>=n>=0 and (n>0 or s==0), 'Invalid owner balance')
                if n:
                    expected[d,owner] = (n,s)
                else:
                    expected.pop((d,owner),None)
    check(expected==after,'Unexpected account/day SMS or segment change')

    def verify(label, include, verbose=True):
        old,new = [{k:v for k,v in view.items() if include(k[0])} for view in (before,after)]
        original = totals(old,prices)
        final = totals(new,prices)
        check(original==final, f'Platform SMS, segments or cost changed: {label}')
        changes = {uid:sign*sum(s for d,(n,s) in days.items() if include(d))*RATE
                   for uid,days in transfers.items()}
        changes[None] = -sum(changes.values())
        for owner,delta in changes.items():
            a,b = [totals({k:v for k,v in view.items() if k[1]==owner},prices)[2]
                   for view in (old,new)]
            check(b-a==delta, f'Owner rounding difference: {label}')
        if verbose:
            print(label,'platform SMS/segments/USD',original,'->',final)

    for offset in range(61):
        current = date(2026,10,1)+timedelta(days=offset)
        verify(str(current),lambda d:d==current,False)
    print('VE daily checks 61/61 OK')
    for month in MONTHS:
        verify(f'VE 2026-{month}',lambda d:d is not None and d.month==month)
    verify('VE Oct-Nov',lambda d:d is not None)
    verify('All time',lambda d:True)


def stage(cur,uid,batches):
    cur.execute("""CREATE TABLE public.sms_recovery_20261009_v3 (
          sms_id bigint PRIMARY KEY, batch_time timestamp NOT NULL, source text NOT NULL,
          segments integer NOT NULL, owner_id integer NOT NULL,
          applied_at timestamptz NOT NULL DEFAULT now(), undone_at timestamptz)""")
    cur.execute("""INSERT INTO sms_recovery_20261009_v3
        (sms_id,batch_time,source,segments,owner_id)
        SELECT s.id,s.created_at,b.source,s.billed_segments,%s
        FROM sms_records s JOIN unnest(%s::timestamp[],%s::text[]) b(ts,source)
          ON s.created_at=b.ts WHERE s.created_by IS NULL""",
        (uid,list(batches),[v[0] for v in batches.values()]))
    check(cur.rowcount==TOTAL[0], 'Staging count mismatch')


def ledger(cur,uid,undone=False,staged=False):
    cur.execute("""SELECT a.batch_time,a.source,count(*),sum(a.segments),
          bool_and(a.owner_id=%s AND (a.undone_at IS NOT NULL)=%s
          AND s.id IS NOT NULL AND s.created_at IS NOT DISTINCT FROM a.batch_time
          AND s.billed_segments IS NOT DISTINCT FROM a.segments
          AND s.created_by IS NOT DISTINCT FROM CASE WHEN %s THEN NULL ELSE a.owner_id END
          AND v1.sms_id IS NULL AND v2.sms_id IS NULL)
        FROM sms_recovery_20261009_v3 a LEFT JOIN sms_records s ON s.id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v1 v1 ON v1.sms_id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v2 v2 ON v2.sms_id=a.sms_id
        GROUP BY 1,2""",(uid,undone,undone or staged))
    batches = {}
    for t,k,n,s,ok in cur:
        check(ok and t not in batches,'Ledger mismatch or earlier recovery overlap')
        batches[t] = (k,n,s)
    return batches,validated_days([(t,*values) for t,values in batches.items()])


def execute(cur,mode):
    writing = mode in ('apply','undo')
    cur.execute("SET LOCAL search_path=pg_catalog,public")
    cur.execute("SET LOCAL TIME ZONE 'UTC'")
    cur.execute("SET LOCAL lock_timeout='3s'")
    cur.execute("SET LOCAL statement_timeout='180s'")
    if writing:
        cur.execute("LOCK TABLE system_settings,sms_billing_prices,sms_api_configs,team_config IN SHARE MODE")
    cur.execute('SELECT pg_try_advisory_xact_lock(20261009,20261125)')
    check(cur.fetchone()[0],'Another recovery is running')
    cur.execute("SELECT to_regclass('public.sms_recovery_20261009_v3') IS NOT NULL")
    exists = cur.fetchone()[0]
    uid = archive(cur,writing)
    verify_v2(cur,uid,False)
    if mode=='status':
        if not exists:
            print('No committed v3 ledger')
            return
        cur.execute('SELECT bool_and(undone_at IS NOT NULL) FROM sms_recovery_20261009_v3')
        undone = cur.fetchone()[0]
        ledger(cur,uid,undone)
        print('v3', 'undone' if undone else 'applied','SMS 12742 segments 12960 ledger verified')
        return
    check(exists==(mode=='undo'),'Already processed or no v3 ledger to undo. Run status.')
    prices = rates(cur)
    check(prices[uid]==prices[None]==0.004,'Unexpected rates')
    if mode=='undo':
        batches,days = ledger(cur,uid)
    else:
        batches,days = plan(cur,writing)
        if mode=='preview':
            return
        stage(cur,uid,batches)
        check(ledger(cur,uid,staged=True)==(batches,days),'Staged batches differ from plan')
    before = snapshot(cur)
    sign = 1 if mode=='apply' else -1
    original,target = (None,uid) if sign==1 else (uid,None)
    cur.execute("""UPDATE sms_records s SET created_by=%s FROM sms_recovery_20261009_v3 a
        WHERE s.id=a.sms_id AND s.created_by IS NOT DISTINCT FROM %s
        AND s.created_at=a.batch_time AND s.billed_segments=a.segments
        AND a.undone_at IS NULL""",(target,original))
    check(cur.rowcount==TOTAL[0],'Concurrent update or wrong owner')
    if mode=='undo':
        cur.execute('UPDATE sms_recovery_20261009_v3 SET undone_at=now()')
    check(ledger(cur,uid,mode=='undo')==(batches,days),'Post-transfer ledger mismatch')
    cur.execute("""SELECT count(*),count(distinct a.sms_id),sum(s.billed_segments)
        FROM sms_attempts s JOIN sms_recovery_20261009_v3 a ON s.id=a.sms_id
        WHERE s.retry_index=0 AND s.created_by IS NOT DISTINCT FROM %s
          AND s.billed_segments=a.segments""",(target,))
    check(cur.fetchone()==(12742,12742,12960),'Settlement view mismatch')
    check(prices==rates(cur),'Prices changed')
    reconcile(before,snapshot(cur),prices,uid,days,sign)


def run(mode):
    check(mode in ('preview','apply','undo','status'),'Invalid mode')
    readonly = mode in ('preview','status')
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(readonly=readonly,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            execute(cur,mode)
    print(mode,'OK','' if readonly else '(committed)',flush=True)
    if not readonly:
        refresh_cache()
