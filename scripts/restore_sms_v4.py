"""Manual two-team recovery. Invoke only through restore_sms_v4.sh."""
import os
import psycopg2

from audit_ag_mx_v2 import START, END, check, day, load
from audit_sms_v4 import AG, AK, prior, candidates, combine, verify_costs
from restore_sms_v2 import rates, refresh_cache, ledger as verify_v2
from restore_sms_v3 import aggregate, ledger as verify_v3, snapshot, reconcile_transfers

EXPECTED = {AG:(2856,2910), AK:(1325,1345)}
MONTHS = {(AG,10):(1234,1265), (AG,11):(1622,1645), (AK,10):(1325,1345)}
HELD = {AG:(862,943), AK:(40,41)}
COUNT = 4181


def validate(batches):
    rows = [(t,*v) for t,v in batches.items()]
    check(all(START<=t<END and s>=n>0 for t,k,n,s in rows),'Invalid time or segment count')
    check(aggregate((k,n,s) for t,k,n,s in rows)==EXPECTED,'Team totals changed')
    check(aggregate(((k,day(t).month),n,s) for t,k,n,s in rows)==MONTHS,'Monthly breakdown changed')
    days = {team:aggregate((day(t),n,s) for t,k,n,s in rows if k==team) for team in EXPECTED}
    check(all(s%5==0 for dates in days.values() for n,s in dates.values()),'Daily rounding risk')
    return days


def plan(cur,owners,writing):
    data = load(cur,team_mode=True,applying=writing)
    archives,previous,pending = prior(cur,data)
    check(archives==owners,'Archive mismatch')
    found = candidates(cur,data,previous,pending)
    selected = []
    for team in EXPECTED:
        ready,held = combine(found[team],lambda d:d)
        check((sum(g.sms for g in held),sum(g.segments for g in held))==HELD[team],
              'Held totals changed')
        selected.extend(ready)
    batches = {g.ts:(g.source,g.sms,g.segments) for g in selected}
    check(len(batches)==len(selected) and not previous.intersection(batches),'Batch reuse')
    validate(batches)
    verify_costs(cur,owners,selected)
    return batches


def archives(cur,writing):
    cur.execute("""SELECT u.team_creator_id,u.id FROM users u JOIN users a ON a.id=u.team_creator_id
        WHERE (a.id,a.username) IN ((2,'AG-MX'),(17,'AK-MX'))
        AND a.role='team_admin' AND a.deleted_at IS NULL AND lower(a.country)='mx'
        AND u.username='archive_v1_'||a.username AND u.role='team_member'
        AND u.deleted_at IS NOT NULL AND NOT u.is_active AND lower(u.country)='mx'"""
        + (' FOR SHARE' if writing else ''))
    rows = dict(cur)
    check(set(rows)=={2,17},'Missing or changed archive')
    return {AG:rows[2],AK:rows[17]}


def stage(cur,owners,batches):
    cur.execute("""CREATE TABLE public.sms_recovery_20261009_v4 (
        sms_id bigint PRIMARY KEY, batch_time timestamp NOT NULL, team text NOT NULL,
        owner_id integer NOT NULL, segments integer NOT NULL,
        applied_at timestamptz NOT NULL DEFAULT now(), undone_at timestamptz)""")
    teams = [v[0] for v in batches.values()]
    cur.execute("""INSERT INTO sms_recovery_20261009_v4 (sms_id,batch_time,team,owner_id,segments)
        SELECT s.id,s.created_at,b.team,b.uid,s.billed_segments
        FROM sms_records s JOIN unnest(%s::timestamp[],%s::text[],%s::int[]) b(ts,team,uid)
        ON b.ts=s.created_at WHERE s.created_by IS NULL""",
        (list(batches),teams,[owners[k] for k in teams]))
    check(cur.rowcount==COUNT,'Wrong staged count')


def ledger(cur,owners,undone=False,staged=False):
    cur.execute("""SELECT a.batch_time,a.team,a.owner_id,count(*),sum(a.segments),
        bool_and((a.undone_at IS NOT NULL)=%s AND s.id IS NOT NULL
          AND s.created_at IS NOT DISTINCT FROM a.batch_time
          AND s.billed_segments IS NOT DISTINCT FROM a.segments
          AND s.created_by IS NOT DISTINCT FROM CASE WHEN %s THEN NULL ELSE a.owner_id END
          AND v1.sms_id IS NULL AND v2.sms_id IS NULL AND v3.sms_id IS NULL)
        FROM sms_recovery_20261009_v4 a LEFT JOIN sms_records s ON s.id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v1 v1 ON v1.sms_id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v2 v2 ON v2.sms_id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v3 v3 ON v3.sms_id=a.sms_id GROUP BY 1,2,3""",
        (undone,undone or staged))
    batches = {}
    for t,k,uid,n,s,ok in cur:
        check(ok and t not in batches and owners.get(k)==uid,'Ledger mismatch or prior overlap')
        batches[t] = (k,n,s)
    validate(batches)
    return batches


def verify_attempts(cur,unassigned):
    cur.execute("""SELECT a.team,count(*),count(distinct a.sms_id),sum(s.billed_segments)
        FROM sms_attempts s JOIN sms_recovery_20261009_v4 a ON a.sms_id=s.id
        WHERE s.retry_index=0 AND s.billed_segments=a.segments AND s.created_at=a.batch_time
        AND s.created_by IS NOT DISTINCT FROM CASE WHEN %s THEN NULL ELSE a.owner_id END
        AND coalesce(s.api_msg,'') NOT LIKE '%%simulado%%' GROUP BY 1""",(unassigned,))
    check({k:(n,ids,s) for k,n,ids,s in cur}=={k:(n,n,s) for k,(n,s) in EXPECTED.items()},
          'Settlement view differs from ledger')


def execute(cur,mode):
    writing = mode in ('apply','undo')
    cur.execute("SET LOCAL search_path=pg_catalog,public")
    cur.execute("SET LOCAL TIME ZONE 'UTC'")
    cur.execute("SET LOCAL lock_timeout='3s'")
    cur.execute("SET LOCAL statement_timeout='180s'")
    if writing:
        cur.execute('LOCK TABLE system_settings,sms_billing_prices,sms_api_configs,team_config IN SHARE MODE')
    cur.execute('SELECT pg_try_advisory_xact_lock(20261009,20261125)')
    check(cur.fetchone()[0],'Another recovery is running')
    cur.execute("SELECT to_regclass('public.sms_recovery_20261009_v4') IS NOT NULL")
    exists = cur.fetchone()[0]
    owners = archives(cur,writing)
    verify_v2(cur,owners[AG],False)
    verify_v3(cur,owners[AG])
    if mode=='status':
        if not exists:
            print('No committed v4 ledger')
            return
        cur.execute('SELECT bool_and(undone_at IS NOT NULL) FROM sms_recovery_20261009_v4')
        undone = cur.fetchone()[0]
        ledger(cur,owners,undone)
        verify_attempts(cur,undone)
        print('v4','undone' if undone else 'applied','SMS 4181 segments 4255 ledger verified')
        return
    check(exists==(mode=='undo'),'Already processed or missing ledger. Run status.')
    prices = rates(cur)
    check(all(prices[u]==0.004 for u in [None,*owners.values()]),'Rate changed')
    if mode=='undo':
        batches = ledger(cur,owners)
    else:
        batches = plan(cur,owners,writing)
        if mode=='preview':
            return
        stage(cur,owners,batches)
        check(ledger(cur,owners,staged=True)==batches,'Staged records differ from plan')
    days = validate(batches)
    verify_attempts(cur,mode=='apply')
    before = snapshot(cur)
    sign = 1 if mode=='apply' else -1
    cur.execute("""UPDATE sms_records s SET created_by=CASE WHEN %s THEN a.owner_id ELSE NULL END
        FROM sms_recovery_20261009_v4 a WHERE s.id=a.sms_id
        AND s.created_by IS NOT DISTINCT FROM CASE WHEN %s THEN NULL ELSE a.owner_id END
        AND s.created_at=a.batch_time AND s.billed_segments=a.segments AND a.undone_at IS NULL""",
        (sign==1,sign==1))
    check(cur.rowcount==COUNT,'Owner changed or already undone')
    if mode=='undo':
        cur.execute('UPDATE sms_recovery_20261009_v4 SET undone_at=now()')
    check(ledger(cur,owners,mode=='undo')==batches,'Post-transfer mismatch')
    verify_attempts(cur,mode=='undo')
    check(rates(cur)==prices,'Pricing changed')
    reconcile_transfers(before,snapshot(cur),prices,{owners[k]:v for k,v in days.items()},sign)


def run(mode):
    check(mode in ('preview','apply','undo','status'),'Invalid mode')
    readonly = mode in ('preview','status')
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(readonly=readonly,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            execute(cur,mode)
    print(mode,'OK','' if readonly else '(committed)',flush=True)
    if mode!='status':
        for k,(n,s) in EXPECTED.items():
            print(k,'SMS',n,'segments',s,'transfer USD',format(s*0.004,'.2f'))
    if not readonly:
        refresh_cache()
