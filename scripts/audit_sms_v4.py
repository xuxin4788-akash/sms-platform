"""Audit both teams after phase three, using only read-only queries."""
from datetime import date, timedelta

if 'possible_external' not in globals():
    from audit_ag_mx_v2 import (CAP, START, END, FIVE, MINUTE, Counter, defaultdict,
        check, day, load, component, os, psycopg2, bisect_left, bisect_right, Decimal)
    from audit_ag_mx_v3 import possible_external, check_billing, Group, combine, show

AG, AK = 'AG-MX', 'AK-MX'
AK_CAP = {
    'Leo_S2_408':5939, 'Leo_S2_401':2968, 'S-3W3T003':2102,
    'Leo_S2_402':1846, 'S-1W3004':1353, 'Leo_S2_404':718,
    'JZM-S1-004':523, 'Leo_S2_407':464, 'Leo_S2_403':196,
    'S-3W3T004':122, 'Leo_S2_410':6,
}
LIMITS = {**CAP, **{k:(n,0) for k,n in AK_CAP.items()}}
LEFT = {AG:4124, AK:1380}


def prior(cur, data):
    used,batches,details,logs,_,(meta,_,_) = data
    cur.execute("""SELECT username,id FROM users WHERE role='team_admin'
        AND lower(country)='mx' AND deleted_at IS NULL AND id IN (2,17)""")
    check(dict(cur)=={AG:2,AK:17}, 'Team identity changed')
    cur.execute("""SELECT team_creator_id,id FROM users WHERE role='team_member'
        AND username=CASE team_creator_id WHEN 2 THEN 'archive_v1_AG-MX'
        WHEN 17 THEN 'archive_v1_AK-MX' END AND lower(country)='mx'
        AND NOT is_active AND deleted_at IS NOT NULL""")
    uid = dict(cur)
    archives = {AG:uid[2], AK:uid[17]}
    cur.execute('SELECT 1 FROM users WHERE username=ANY(%s)',(list(LIMITS),))
    check(not cur.fetchone(),'Reused historical username')
    cur.execute("""WITH history AS (
        SELECT 1 phase,team,batch_time,owner_id,sms_id,segments,undone_at FROM sms_recovery_20261009_v1
        UNION ALL SELECT 2,'AG-MX',batch_time,owner_id,sms_id,segments,undone_at FROM sms_recovery_20261009_v2
        UNION ALL SELECT 3,'AG-MX',batch_time,owner_id,sms_id,segments,undone_at FROM sms_recovery_20261009_v3)
        SELECT phase,team,batch_time,owner_id,count(*),count(distinct sms_id),sum(segments),
               bool_and(coalesce(undone_at IS NULL AND s.created_by=owner_id
                 AND s.created_at=batch_time AND s.billed_segments=segments,false))
        FROM history h LEFT JOIN sms_records s ON s.id=h.sms_id GROUP BY 1,2,3,4""")
    sums, ledger, consumed = defaultdict(Counter), set(), set()
    for phase,team,t,owner,n,distinct,seg,ok in cur:
        check(ok and distinct==n and START<=t<END and owner==archives[team] and t not in ledger
              and details[t][:3]==(n,seg,0),'Ledger drift or duplicate batch')
        ledger.add(t)
        sums[phase,team].update(sms=n,segments=seg)
        if phase==1:
            continue
        # v2 and v3 did not persist log IDs. Reconstruct only reciprocal unique 5s pairs.
        i = bisect_left(logs[n],t)
        check(bisect_right(logs[n],t+FIVE)==i+1,'Recovered log no longer unique')
        lt = logs[n][i]
        lid,name,configured = meta[n][i]
        check(t<lt and day(t)==day(lt) and name in CAP and configured=='true'
              and bisect_right(batches[n],lt)-bisect_left(batches[n],lt-FIVE)==1
              and lid not in consumed and lid not in used,'Invalid prior log')
        consumed.add(lid)
    check({k:(v['sms'],v['segments']) for k,v in sums.items()}==
          {(1,AG):(22451,23080),(1,AK):(14857,15900),(2,AG):(21280,21670),(3,AG):(12742,12960)},
          'Unexpected recovery totals')
    check(sum(d[2] for t,d in details.items() if START<=t<END)==12842,'Pending pool changed')
    raw, remaining, pending = Counter(), Counter(), {}
    for n,stamps in logs.items():
        for i,lt in enumerate(stamps):
            lid,name,configured = meta[n][i]
            if name not in LIMITS or configured!='true' or not START<=lt<END:
                continue
            raw[name,day(lt).month] += n
            team = AG if name in CAP else AK
            if lid in used:
                login,t,logged,old_team,size = used[lid]
                check(t in ledger and (login,logged,old_team,size)==(name,lt,team,n),'v1 log drift')
                consumed.add(lid)
            elif lid not in consumed:
                pending[n,i] = team
                remaining[team] += n
    check(all((raw[k,10],raw[k,11])==v for k,v in LIMITS.items()),'Historical totals changed')
    check(remaining==LEFT and used.keys()<=consumed,'Unreconciled prior logs')
    print('Verified previous phases. Remaining log SMS',dict(remaining),'pool 12842')
    return archives,ledger,pending


def reject(times,stamps,indices,metadata,invalid,ledger):
    if ledger.intersection(times):
        return 'prior_overlap'
    if any(not START<=t<END or day(t)!=day(times[0]) for t in times+stamps):
        return 'date_boundary'
    if any(metadata[i][2]!='true' for i in indices):
        return 'unconfigured'
    if any(bisect_left(invalid,t)<bisect_right(invalid,t+MINUTE) for t in times):
        return 'unknown_size'
    if len(times)!=len(stamps):
        return 'unbalanced'
    if set(times).intersection(stamps) or len(set(stamps))!=len(stamps):
        return 'time_tie'
    if any(not t<lt<=t+MINUTE for t,lt in zip(times,stamps)):
        return 'no_full_match'


def candidates(cur,data,ledger,pending):
    _,batches,details,logs,_,(meta,invalid,contiguous) = data
    cur.execute("""SELECT s.created_at,min(u.username) FROM sms_records s
        JOIN users u ON s.created_by=u.id WHERE s.created_at >= %s AND s.created_at < %s
        GROUP BY s.created_at HAVING min(u.id)=max(u.id)""",
                (START,END))
    owners = dict(cur)
    found, excluded, seen = defaultdict(list), defaultdict(Counter), set()
    for (n,i),target in pending.items():
        if (n,i) in seen:
            continue
        lt = logs[n][i]
        pos = bisect_left(batches[n],lt-MINUTE)
        if pos==len(batches[n]) or batches[n][pos]>lt:
            excluded[target]['no_batch'] += n
            continue
        times,indices = component(batches[n][pos],batches[n],logs[n])
        seen.update((n,j) for j in indices)
        stamps = [logs[n][j] for j in indices]
        teams = [pending.get((n,j)) for j in indices]
        reason = reject(times,stamps,indices,meta[n],invalid,ledger)
        if not reason:
            for t,j in zip(times,indices):
                if details[t][2]!=n and (details[t][2] or not owners.get(t) or owners[t]!=meta[n][j][1]):
                    reason = 'mixed_or_owner_conflict'
                    break
        if reason:
            for team in filter(None,teams):
                excluded[team][reason] += n
            continue
        # Only whole transactions whose team is invariant across ALL complete
        # assignments. A sorted match alone does not establish ownership.
        for team in set(teams)-{None}:
            ambiguous = possible_external(times,stamps,[j for j,x in enumerate(teams) if x!=team])
            for j,t in enumerate(times):
                if teams[j]!=team:
                    continue
                _,seg,free,ok = details[t]
                if j in ambiguous:
                    excluded[team]['competing_team'] += n
                elif free!=n or not ok or t not in contiguous:
                    excluded[team]['record_or_id_check'] += n
                else:
                    found[team].append(Group(t,team,n,seg))
    safe = [g.ts for groups in found.values() for g in groups]
    check(len(safe)==len(set(safe)) and not ledger.intersection(safe),'Batch reuse')
    check_billing(cur,details,set(safe))
    for team in LEFT:
        check(sum(excluded[team].values())+sum(g.sms for g in found[team])==LEFT[team],
              'Log reconciliation failed')
        print(team,'excluded log SMS (no inferred costs)',dict(sorted(excluded[team].items())))
    return found


def verify_costs(cur,archives,chosen):
    # Other owners are unchanged. Simulate the two archived accounts and pool
    # together, rounding independently per account just as settlement does.
    cur.execute("""SELECT (created_at-interval '4 hours')::date,created_by,sum(billed_segments)
        FROM sms_attempts WHERE created_at>='2026-10-01 04:00' AND created_at<'2026-12-01 04:00'
        AND (created_by IS NULL OR created_by=ANY(%s)) AND billed_segments>0
        AND coalesce(api_msg,'') NOT LIKE '%%simulado%%' GROUP BY 1,2""",(list(archives.values()),))
    before = defaultdict(Counter)
    for d,uid,s in cur:
        before[d][uid] = int(s)
    delta = defaultdict(Counter)
    for g in chosen:
        delta[day(g.ts)][archives[g.source]] += g.segments
        delta[day(g.ts)][None] -= g.segments
    dates = [date(2026,10,1)+timedelta(days=i) for i in range(61)]
    check(delta.keys()<=set(dates),'Unexpected day')
    for period in [[d] for d in dates]+[[d for d in dates if d.month==m] for m in (10,11)]+[dates]:
        total = Decimal(0)
        for uid in [None,*archives.values()]:
            seg = sum(before[d][uid] for d in period)
            change = sum(delta[d][uid] for d in period)
            check(seg+change>=0 and change%5==0,'Invalid daily transfer')
            diff = Decimal(str(round((seg+change)*0.004,2)))-Decimal(str(round(seg*0.004,2)))
            check(diff==Decimal('0.004')*change,'Owner rounding mismatch')
            total += diff
        check(total==0,'Simulated platform cost changed')
    print('VE simulation daily 61/61, October, November, combined: platform SMS delta USD 0.00')


def phase4(cur):
    data = load(cur,team_mode=True)
    archives,ledger,pending = prior(cur,data)
    found = candidates(cur,data,ledger,pending)
    chosen = []
    for team in LEFT:
        ready,held = combine(found[team],lambda d:d)
        show(team+' before_rounding',found[team])
        show(team+' rounding_hold',held)
        for m in (10,11):
            show(team+' month_'+str(m),[g for g in ready if day(g.ts).month==m])
        n,_ = show(team+' daily_candidate',ready)
        print(team,'remaining_unconfirmed_or_held',LEFT[team]-n)
        chosen.extend(ready)
    verify_costs(cur,archives,chosen)
    n,_ = show('combined_daily_candidate',chosen)
    print('focus_remaining',5504-n,'projected_period_pool',12842-n)
    print('READ ONLY - no changes')


if __name__=='__main__':
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            phase4(cur)
