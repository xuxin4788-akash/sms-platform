"""Read-only third pass. Compose streams the v2 audit helpers first."""
import contextlib
import io
from typing import NamedTuple

if 'component' not in globals():
    from audit_ag_mx_v2 import (os, sys, psycopg2, Decimal, Counter, defaultdict,
        bisect_left, bisect_right, day, START, END, MINUTE, CAP, check, load, report,
        component, classify, verdict, rounding_hold)


class Group(NamedTuple):
    ts: object
    source: str
    sms: int
    segments: int


def show(label, groups):
    sms = sum(g.sms for g in groups)
    seg = sum(g.segments for g in groups)
    print(label, 'SMS', sms, 'segments', seg, 'USD_at_0.004', format(Decimal('0.004')*seg,'.3f'))
    return sms, seg


def replay(cur, applying=False):
    data = load(cur, team_mode=True, applying=applying)
    details = data[2]
    check(sum(v[2] for t,v in details.items() if START<=t<END)==25584, 'Pending pool changed')
    cur.execute("""SELECT a.batch_time,a.kind,count(*),sum(a.segments),
        bool_and(coalesce(a.undone_at IS NULL AND s.created_by=a.owner_id
         AND s.created_at=a.batch_time AND s.billed_segments=a.segments
         AND u.username='archive_v1_AG-MX' AND u.team_creator_id=2
         AND lower(u.country)='mx' AND u.deleted_at IS NOT NULL AND NOT u.is_active
         AND v.sms_id IS NULL,false))
        FROM sms_recovery_20261009_v2 a LEFT JOIN sms_records s ON s.id=a.sms_id
        LEFT JOIN users u ON u.id=a.owner_id
        LEFT JOIN sms_recovery_20261009_v1 v ON v.sms_id=a.sms_id GROUP BY 1,2""")
    done = {}
    # Replay only in the local aggregate dictionary. The database stays read-only.
    for t,kind,n,seg,ok in cur:
        check(ok and t not in done and START<=t<END and details.get(t)==(n,seg,0,True),
              'Phase 2 batch mismatch')
        done[t] = kind
        details[t] = (n,seg,n,True)
    with contextlib.redirect_stdout(io.StringIO()):
        strict, team, totals, held, selected = report(*data)
    check(strict | team == done and not strict.keys() & team.keys(), 'Phase 2 selection changed')
    check(+selected==Counter({'OUT-09':14,'OUT-51':116}) and
          (held['sms'],held['segments'])==(1816,1917) and
          totals['other_or_unknown_login']==Counter(groups=442,sms=12589,segments=12738),
          'Phase 2 review changed')
    check((sum(details[t][0] for t in done),sum(details[t][1] for t in done))==(21280,21670),
          'Ledger totals changed')
    return data, done


def possible_external(times, stamps, external):
    """Indices that can take a non-CAP log in any full time-compatible matching.

    Equal-width windows permit uncrossing. Forcing log j onto batch i leaves
    the remaining sorted pairs feasible iff each intervening pair can shift
    by one slot. Stop at the first impossible shift in either direction.
    """
    possible = set()
    for j in external:
        possible.add(j)
        for i in range(j-1,-1,-1):
            if times[i]+MINUTE < stamps[j] or times[i+1]>=stamps[i]:
                break
            possible.add(i)
        for i in range(j+1,len(times)):
            if times[i]>=stamps[j] or times[i-1]+MINUTE<stamps[i]:
                break
            possible.add(i)
    return possible


def resolve(times, indices, logs, meta, scope, details, owners, used, done, invalid, contiguous):
    stamps = [logs[i] for i in indices]
    names = [meta[i][1] for i in indices]
    if any(t in done for t in times) or any(meta[i][0] in used for i in indices):
        return 'prior_recovery'
    if any(not START<=t<END or day(t)!=day(times[0]) for t in times+stamps):
        return 'boundary'
    if any(meta[i][2]!='true' for i in indices):
        return 'unconfigured'
    if any(bisect_left(invalid,t)<bisect_right(invalid,t+MINUTE) for t in times):
        return 'bad_log_size'
    if len(times)!=len(stamps):
        return 'unbalanced'
    if set(times).intersection(stamps) or len(set(stamps))!=len(stamps):
        return 'time_tie'
    if any(not t<lt<=t+MINUTE for t,lt in zip(times,stamps)):
        return 'no_complete_match'
    if any(not details[t][3] or t not in contiguous for t in times):
        return 'record_check'
    # Check an independent consistent assignment for already owned batches.
    # Ownership never narrows the set of possible outside competitors.
    for t,name in zip(times,names):
        n,_,pending,_ = details[t]
        if pending!=n and (pending or not name or owners.get(t)!=name):
            return 'owner_conflict'
    outside = [i for i,name in enumerate(names) if name not in CAP]
    ambiguous = possible_external(times, stamps, outside)
    if any(times[i] in scope for i in ambiguous):
        return 'external_possible'
    # Do not absorb AG logs/batches belonging to a different review cohort.
    if {meta[i][0] for i in indices if meta[i][1] in CAP}!={scope[t] for t in times if t in scope}:
        return 'overlap'
    return 'forced_AG'


def check_billing(cur, details, timestamps):
    # Only the unassigned provider-1 pool and the MX archive can be affected.
    cur.execute("SELECT value FROM system_settings WHERE key='sms_unit_price'")
    row = cur.fetchone()
    default = round(float(row[0] or 0),6) if row else 0
    cur.execute("SELECT country FROM sms_api_configs WHERE id=1")
    row = cur.fetchone()
    pool = (row[0] or '').strip().upper() if row else ''
    check(pool in ('','MX','MEX','MEXICO','MÉXICO'), 'Provider country changed')
    for code in (pool,'MX'):
        price = 0
        if code:
            cur.execute("""SELECT coalesce(
                (SELECT unit_price FROM sms_billing_prices WHERE upper(country)=%s AND is_active
                 ORDER BY id LIMIT 1),
                (SELECT unit_price FROM sms_api_configs WHERE upper(country)=%s
                 ORDER BY id LIMIT 1))""",(code,code))
            price = round(float(cur.fetchone()[0] or 0),6)
        check((price if price>0 else default)==0.004,'Pool or MX rate changed')
    if timestamps:
        cur.execute("""SELECT created_at,count(*),count(distinct id),sum(billed_segments),
            bool_and(created_by IS NULL AND retry_index=0 AND billed_segments>0
                     AND coalesce(api_msg,'') NOT LIKE '%%simulado%%')
            FROM sms_attempts WHERE created_at=ANY(%s::timestamp[]) GROUP BY created_at""",
                    (sorted(timestamps),))
        actual = {t:(n,ids,seg,ok) for t,n,ids,seg,ok in cur}
        check(actual=={t:(details[t][0],details[t][0],details[t][1],True) for t in timestamps},
              'Candidate settlement mismatch')
    print('Pool and archive rate 0.004, candidate billing verified')


def collect(cur, data, done, members=None):
    used,batches,details,logs,targets,(meta,invalid,contiguous) = data
    cur.execute("""SELECT s.created_at,min(u.username)
        FROM sms_records s LEFT JOIN users u ON u.id=s.created_by
        WHERE s.created_at >= %s AND s.created_at < %s GROUP BY s.created_at
        HAVING count(u.id)=count(*) AND min(u.id)=max(u.id)""",(START,END))
    owners = dict(cur.fetchall())
    cur.execute('SELECT username,CASE WHEN role=\'team_member\' THEN team_creator_id ELSE id END FROM users')
    current = dict(cur.fetchall())
    scope, groups, eligible = {}, [], set()
    for lid,lt,name,n in targets:
        if lid in used:
            continue
        reason,pair = classify(lt,n,batches,details,logs)
        if not pair:
            continue
        t,seg = pair
        if reason=='competitor_60s':
            scope[t] = lid
        elif t not in done:
            safe = t in contiguous and bisect_left(invalid,t)==bisect_right(invalid,t+MINUTE)
            if safe:
                eligible.add(t)
                if members is not None:
                    members[t] = (t,)
            groups.append(Group(t,'strict_hold' if safe else 'strict_review',n,seg))
    restored = {r[1] for r in used.values()}
    seen, competitors = set(), Counter()
    for ts in sorted(scope):
        if ts in seen:
            continue
        n = details[ts][0]
        times,idx = component(ts,batches[n],logs[n])
        seen.update(times)
        reason = verdict(times,idx,logs[n],meta[n],invalid,contiguous,details,used,restored,scope)
        focus = [t for t in times if t in scope and t not in done]
        if not focus:
            continue
        qty,seg = len(focus)*n,sum(details[t][1] for t in focus)
        if reason=='AG_MX_candidate':
            eligible.update(focus)
            if members is not None:
                members[ts] = tuple(focus)
            groups.append(Group(ts,'team_hold',qty,seg))
        elif reason=='other_or_unknown_login':
            outside = {meta[n][i][1] for i in idx if meta[n][i][1] not in CAP}
            labels = {('unknown' if current.get(k) is None else
                       'current_AG' if current[k]==2 else 'current_AK' if current[k]==17 else 'other_team')
                      for k in outside}
            competitors['+'.join(sorted(labels))] += qty
            result = resolve(times,idx,logs[n],meta[n],scope,details,owners,used,done,invalid,contiguous)
            if result=='forced_AG':
                eligible.update(focus)
                if members is not None:
                    members[ts] = tuple(focus)
            groups.append(Group(ts,result,qty,seg))
    check(not eligible.intersection(done),'Already recovered')
    check_billing(cur,details,eligible)
    print('Competitor account context only (not attribution):',dict(sorted(competitors.items())))
    return groups


def combine(groups, key):
    buckets = defaultdict(list)
    for g in sorted(groups):
        buckets[key(day(g.ts))].append(g)
    selected, held = [], []
    for bucket in buckets.values():
        skip = rounding_hold([(g.sms,g.segments) for g in bucket])
        for i,g in enumerate(bucket):
            (held if i in skip else selected).append(g)
        check(sum(g.segments for i,g in enumerate(bucket) if i not in skip)%5==0,'Rounding error')
    return selected,held


def audit(cur):
    data, done = replay(cur)
    groups = collect(cur,data,done)
    conflict = [g for g in groups if g.source not in ('team_hold','strict_hold','strict_review')]
    check(len(conflict)==442 and show('competition',conflict)==(12589,12738),'Competition mismatch')
    check(show('held_v2',[g for g in groups if g.source=='team_hold'])==(1816,1917),'Team hold mismatch')
    check(show('held_strict',[g for g in groups if g.source.startswith('strict')])[0]==933,'Strict hold mismatch')
    check(show('focus',groups)[0]==15338,'Unexpected scope')
    for reason in sorted({g.source for g in groups}):
        show('reason '+reason,[g for g in groups if g.source==reason])
    safe = [g for g in groups if g.source in ('strict_hold','team_hold','forced_AG')]
    show('hold_only_daily',combine([g for g in safe if g.source!='forced_AG'],lambda d:d)[0])
    show('before_rounding',safe)
    daily,held = combine(safe,lambda d:d)
    show('daily_rounding_hold',held)
    for source in ('strict_hold','team_hold','forced_AG'):
        show('daily_from_'+source,[g for g in daily if g.source==source])
    for month in (10,11):
        show('daily_month_'+str(month),[g for g in daily if day(g.ts).month==month])
    n,_ = show('daily_candidate',daily)
    print('focus_remaining_SMS',15338-n)
    show('monthly_only_alternative_NOT_ADDITIVE',combine(safe,lambda d:d.month)[0])
    print('READ ONLY - reference costs only, no changes')


if __name__=='__main__' and sys.argv[1:] != ['phase4']:
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            audit(cur)
