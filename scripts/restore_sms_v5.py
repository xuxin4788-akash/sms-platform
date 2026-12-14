"""Recover only exact historical owner evidence, never allocate a residual by subtraction."""
import hashlib
import os
import re
from datetime import datetime
from collections import Counter, defaultdict
from bisect import bisect_left, bisect_right
from decimal import Decimal

import psycopg2
from psycopg2.extras import execute_values

from audit_ag_mx_v2 import START, END, MINUTE, check, day, load
from audit_ag_mx_v3 import Group, combine, check_billing, show
from audit_sms_v4 import LIMITS, AG, AK
from restore_sms_v2 import rates, refresh_cache, ledger as verify2
from restore_sms_v3 import aggregate, snapshot, reconcile_transfers, ledger as verify3
from restore_sms_v4 import archives, ledger as verify4

UNKNOWN = {'D-1W3004':(759,482),'rcnt0tc1-MX':(587,0),'RcnS1-02':(557,0),'RcnS1-01':(238,0)}
# Daily excess of original unassigned rows over missing-login counts. This
# is an upper bound for investigation, never evidence of any team's identity.
GAP = dict(enumerate([34,213,321,65,191,0,216,144,184,748,121,0,226,38,254,
                      453,81,509,276,192,215,226,8],9))
COPY = re.compile(rb'^COPY public\.(users|sms_records) \(([^)]+)\) FROM stdin;$')
ESC = {'n':'\n','r':'\r','t':'\t','b':'\b','f':'\f','v':'\v','\\':'\\'}


def decode(value):
    if value == rb'\N':
        return None
    return re.sub(r'\\(.)',lambda m:ESC[m[1]],value.decode('utf8'))


def read_history(stream, current):
    """Only read pg_dump text COPY. Never run backup commands or print row data."""
    evidence = defaultdict(set)
    opened = complete = False
    table = None
    count = 0
    for line in stream:
        line = line.rstrip(b'\r\n')
        if table:
            if line == rb'\.':
                table = None
                continue
            if table=='skip':
                continue
            if table=='sms_records' and cols[0]=='id' and int(line.split(b'\t',1)[0]) not in current:
                continue
            values = line.split(b'\t')
            check(len(values)==len(cols),'Invalid COPY row')
            row = dict(zip(cols,values))
            def field(key):
                return decode(row[key])
            rid = int(field('id'))
            if table=='users':
                check(rid not in users,'Duplicate historical user')
                users[rid] = {k:field(k) for k in ('username','role','country','team_creator_id',
                                                    'created_at','updated_at')}
            elif rid in current:
                check(rid not in records,'Duplicate historical SMS')
                identity = (datetime.fromisoformat(field('created_at')),field('phone'),field('content'))
                check(identity==current[rid][:3], 'Historical SMS identity conflict. Check backup origin.')
                records[rid] = field('created_by')
            continue
        if line==b'V5_BEGIN':
            check(not opened and not complete,'Invalid dump framing')
            opened,users,records,seen = True,{}, {},set()
        elif line==b'V5_END':
            check(opened and seen=={'users','sms_records'}, 'Need complete public users and sms_records COPY')
            opened = False
            count += 1
            for rid,owner in records.items():
                if not owner:
                    continue
                user = users.get(int(owner))
                team = users.get(int(user['team_creator_id'])) if user and user['team_creator_id'] else None
                t = current[rid][0]
                if (not user or not team or user['role']!='team_member' or team['role']!='team_admin'
                    or not user['username'] or not user['updated_at'] or not user['created_at']
                    or not team['created_at'] or not datetime.fromisoformat(user['created_at']) <=
                    datetime.fromisoformat(user['updated_at']) <= t or datetime.fromisoformat(team['created_at'])>t):
                    evidence[rid].add(None)
                    continue
                evidence[rid].add((int(owner),user['username'],int(user['team_creator_id']),
                                   team['username'],datetime.fromisoformat(team['created_at']),
                                   (team['country'] or '').lower(),(user['country'] or '').lower()))
        elif line==b'V5_COMPLETE':
            check(not opened and not complete,'Incomplete snapshot')
            complete = True
        elif line.startswith(b'COPY '):
            check(opened,'Unexpected COPY')
            match = COPY.fullmatch(line)
            if match:
                table = match[1].decode()
                cols = match[2].decode().split(', ')
                seen.add(table)
            else:
                table = 'skip'
    check(complete and not opened and not table,'Backup stream failed')
    print('Historical dumps read',count,'SMS with non-null historical owner',len(evidence))
    return evidence


def pool(cur):
    cur.execute("""SELECT id,created_at,phone,content,billed_segments,api_config_id
        FROM sms_records WHERE created_by IS NULL AND created_at >= %s AND created_at < %s
        AND coalesce(api_msg,'') NOT LIKE '%%simulado%%' ORDER BY id""",(START,END))
    rows = {r[0]:r[1:] for r in cur}
    check((len(rows),sum(r[3] for r in rows.values()))==(8661,9559),'Pool changed or already applied')
    return rows


def hint(t,n,logs,metadata):
    idx = range(bisect_left(logs[n],t),bisect_right(logs[n],t+MINUTE))
    if not idx:
        return 'no_same_size_log_60s'
    if len(idx)>1:
        return 'multiple_logs'
    _,name,configured = metadata[n][idx.start]
    if configured!='true' or not name:
        return 'incomplete_log'
    if name in LIMITS:
        return 'previous_scope'
    return name if name in UNKNOWN else 'other_login'


def select(cur,current,evidence,writing):
    _,_,details,logs,_,(metadata,invalid,contiguous) = load(cur,True,applying=writing)
    cur.execute("""SELECT id,username,created_at,lower(country) FROM users
                WHERE role='team_admin' AND deleted_at IS NULL""" + (' FOR SHARE' if writing else ''))
    teams = {i:(name,t,c) for i,name,t,c in cur}
    cur.execute('SELECT id,username,created_at FROM users')
    accounts = cur.fetchall()
    existing = {uid:name for uid,name,_ in accounts}
    created = {name:ts for _,name,ts in accounts}
    counts = Counter()
    for n,stamps in logs.items():
        for i,lt in enumerate(stamps):
            _,name,configured = metadata[n][i]
            if name in UNKNOWN and configured=='true' and START<=lt<END:
                counts[name,day(lt).month] += n
    check(all((counts[k,10],counts[k,11])==caps for k,caps in UNKNOWN.items()),'Historical log counts changed')
    print('Historical send counts, not assignments', {k:sum(v) for k,v in UNKNOWN.items()})
    batches = defaultdict(list)
    for rid,row in current.items():
        batches[row[0]].append(rid)
    hints,reasons,providers = Counter(),Counter(),Counter()
    linked = defaultdict(list)
    proven = defaultdict(list)
    mapping = {}
    limits = Counter()
    for t,ids in batches.items():
        n,seg,pending,eligible = details[t]
        context = hint(t,n,logs,metadata)
        start,end = bisect_left(logs[n],t),bisect_right(logs[n],t+MINUTE)
        if context=='other_login':
            name = metadata[n][start][1]
            context = ('missing_other' if name not in created else
                       'login_created_later' if created[name] and created[name]>t else 'existing_account')
        hints[context] += len(ids)
        if n==pending and eligible:
            linked[context].append(Group(t,context,n,seg))
        for rid in ids:
            providers[current[rid][4]] += 1
        matches = [evidence.get(rid,set()) for rid in ids]
        if any(not x for x in matches):
            reasons['no_complete_owner_snapshot'] += len(ids)
            continue
        proofs = set.union(*matches)
        if len(proofs)!=1 or None in proofs:
            reasons['conflict_or_membership_uncertain'] += len(ids)
            continue
        owner,login,tid,team,created,country,member_country = proofs.pop()
        d = day(t)
        if login in LIMITS or any(metadata[n][i][1] in LIMITS for i in range(start,end)):
            reasons['reserved_previous_scope'] += len(ids)
            continue
        if login in UNKNOWN:
            key = (login,d.month)
            cap = UNKNOWN[login][d.month-10]
        else:
            key = ('gap',d)
            cap = GAP.get(d.day,0) if d.month==10 else 0
        if cap==0 or (context in UNKNOWN and context!=login):
            reasons['out_of_scope_or_log_conflict'] += len(ids)
            continue
        if (teams.get(tid)!=(team,created,country) or country!='mx' or member_country!='mx'
                or existing.get(owner,login)!=login):
            reasons['team_identity_or_country_changed'] += len(ids)
            continue
        if not eligible or n!=pending or n!=len(ids) or t not in contiguous:
            reasons['batch_or_billing_check'] += len(ids)
            continue
        limits[key] += n
        check(limits[key]<=cap,'Evidence exceeds reviewed scope')
        proven[tid].append(Group(t,team,n,seg))
        mapping[t] = [(rid,t,tid,team,owner,current[rid][3]) for rid in ids]
        reasons['owner_missing_now' if owner not in existing else 'owner_still_present'] += n
    print('Current 8661 pool by API',dict(providers))
    print('Time hints only (not attribution)',dict(hints))
    for key in sorted(linked):
        show('Diagnostic only '+key,linked[key])
    print('Evidence checks across pool',dict(reasons))
    check_billing(cur,details,set(mapping))
    selected = []
    for tid,groups in sorted(proven.items()):
        ready,held = combine(groups,lambda d:d)
        name = teams[tid][0]
        show(name+' evidenced',groups)
        show(name+' daily_hold',held)
        show(name+' ready',ready)
        for g in ready:
            selected.extend(mapping[g.ts])
    check(len(selected)<=7338,'Scope overflow')
    print('Projected period unassigned SMS',len(current)-len(selected))
    return sorted(selected)


def owner_ids(cur,known,selected):
    result = {}
    for tid,team in sorted({r[2:4] for r in selected}):
        if team in known:
            result[tid] = known[team]
        else:
            # Never impersonate an existing employee or assign their login rights.
            cur.execute("""INSERT INTO users(username,password_hash,full_name,role,team_creator_id,
                country,is_active,deleted_at,session_token,daily_limit)
                VALUES(%s,'!',%s,'team_member',%s,'mx',false,now(),NULL,0) RETURNING id""",
                ('archive_v5_'+str(tid),'Historico '+team,tid))
            result[tid] = cur.fetchone()[0]
    return result


def stage(cur,known,selected):
    owners = owner_ids(cur,known,selected)
    cur.execute("""CREATE TABLE public.sms_recovery_20261009_v5 (
        sms_id bigint PRIMARY KEY,batch_time timestamp NOT NULL,team_id int NOT NULL,
        team text NOT NULL,historical_user_id int NOT NULL,segments int NOT NULL,
        owner_id int NOT NULL,applied_at timestamptz NOT NULL DEFAULT now(),undone_at timestamptz)""")
    execute_values(cur,"""INSERT INTO sms_recovery_20261009_v5
        (sms_id,batch_time,team_id,team,historical_user_id,segments,owner_id) VALUES %s""",
        [(*r,owners[r[2]]) for r in selected],page_size=1000)


def ledger(cur,undone=False,staged=False):
    cur.execute("""SELECT a.sms_id,a.batch_time,a.team_id,a.team,a.historical_user_id,a.segments,
        a.owner_id,coalesce(s.created_at=a.batch_time AND s.billed_segments=a.segments
        AND (a.undone_at IS NOT NULL)=%s AND s.created_by IS NOT DISTINCT FROM
        CASE WHEN %s THEN NULL ELSE a.owner_id END AND u.team_creator_id=a.team_id
        AND u.username=CASE WHEN a.team IN ('AG-MX','AK-MX') THEN 'archive_v1_'||a.team
            ELSE 'archive_v5_'||a.team_id::text END AND u.role='team_member'
        AND u.deleted_at IS NOT NULL AND NOT u.is_active AND lower(u.country)='mx'
        AND t.username=a.team AND t.role='team_admin' AND t.deleted_at IS NULL
        AND v1.sms_id IS NULL AND v2.sms_id IS NULL AND v3.sms_id IS NULL AND v4.sms_id IS NULL,false)
        FROM sms_recovery_20261009_v5 a LEFT JOIN sms_records s ON s.id=a.sms_id
        LEFT JOIN users u ON u.id=a.owner_id LEFT JOIN users t ON t.id=a.team_id
        LEFT JOIN sms_recovery_20261009_v1 v1 ON v1.sms_id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v2 v2 ON v2.sms_id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v3 v3 ON v3.sms_id=a.sms_id
        LEFT JOIN sms_recovery_20261009_v4 v4 ON v4.sms_id=a.sms_id ORDER BY a.sms_id""",
        (undone,undone or staged))
    rows = cur.fetchall()
    check(0<len(rows)<=7338 and all(r[-1] and START<=r[1]<END and r[5]>0 for r in rows),
          'Ledger conflict or previous recovery overlap')
    transfers = {uid:aggregate((day(r[1]),1,r[5]) for r in rows if r[6]==uid) for uid in {r[6] for r in rows}}
    check(all(s%5==0 for dates in transfers.values() for n,s in dates.values()),'Unsafe daily rounding')
    return [r[:6] for r in rows],transfers


def summary(selected):
    for team,(n,s) in aggregate((r[3],1,r[5]) for r in selected).items():
        print(team,'SMS',n,'segments',s,'USD',format(Decimal('0.004')*s,'.2f'))
    print('Total SMS',len(selected),'segments',sum(r[5] for r in selected),
          'USD',format(Decimal('0.004')*sum(r[5] for r in selected),'.2f'))


def execute(cur,mode,token,current,evidence):
    writing = mode in ('apply','undo')
    cur.execute("SET LOCAL search_path=pg_catalog,public")
    cur.execute("SET LOCAL TIME ZONE 'UTC'")
    cur.execute("SET LOCAL lock_timeout='3s'")
    cur.execute("SET LOCAL statement_timeout='180s'")
    if writing:
        cur.execute("LOCK TABLE system_settings,sms_billing_prices,sms_api_configs,team_config IN SHARE MODE")
    cur.execute("SELECT pg_try_advisory_xact_lock(20261009,20261125)")
    check(cur.fetchone()[0],'Recovery in progress')
    cur.execute("SELECT to_regclass('public.sms_recovery_20261009_v5') IS NOT NULL")
    exists = cur.fetchone()[0]
    known = archives(cur,writing)
    verify2(cur,known[AG],False)
    verify3(cur,known[AG])
    verify4(cur,known)
    if mode=='status':
        if not exists:
            print('No committed phase 5')
            return
        cur.execute('SELECT bool_and(undone_at IS NOT NULL) FROM sms_recovery_20261009_v5')
        undone = cur.fetchone()[0]
        selected,_ = ledger(cur,undone)
        summary(selected)
        print('v5','undone' if undone else 'applied','ledger verified')
        return
    check(exists==(mode=='undo'),'Already processed or no ledger to undo')
    if mode=='undo':
        selected,transfers = ledger(cur)
    else:
        check(pool(cur)==current,'Pool changed while reading backups')
        selected = select(cur,current,evidence,writing)
        digest = hashlib.sha256(repr(selected).encode()).hexdigest() if selected else 'NONE'
        if mode=='preview':
            summary(selected)
            print('PLAN_SHA256',digest)
            return
        check(selected and digest==token,'Preview changed')
        stage(cur,known,selected)
        staged,transfers = ledger(cur,staged=True)
        check(selected==staged,'Staging mismatch')
    prices = rates(cur)
    check(all(prices[u]==0.004 for u in [None,*transfers]),'Rate mismatch')
    before = snapshot(cur)
    apply = mode=='apply'
    cur.execute("""UPDATE sms_records s SET created_by=CASE WHEN %s THEN a.owner_id ELSE NULL END
        FROM sms_recovery_20261009_v5 a WHERE s.id=a.sms_id AND a.undone_at IS NULL
        AND s.created_by IS NOT DISTINCT FROM CASE WHEN %s THEN NULL ELSE a.owner_id END
        AND s.created_at=a.batch_time AND s.billed_segments=a.segments""",(apply,apply))
    check(cur.rowcount==len(selected),'Concurrent change')
    if not apply:
        cur.execute("UPDATE sms_recovery_20261009_v5 SET undone_at=now()")
    check(ledger(cur,not apply)==(selected,transfers),'Ledger mismatch')
    check(prices==rates(cur),'Rate changed')
    reconcile_transfers(before,snapshot(cur),prices,transfers,1 if apply else -1)
    summary(selected)


def run(mode,token,stream):
    check(mode in ('preview','status','apply','undo'),'Invalid mode')
    current = evidence = None
    if mode in ('preview','apply'):
        with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
            conn.set_session(readonly=True)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL search_path=pg_catalog,public")
                cur.execute("SELECT to_regclass('public.sms_recovery_20261009_v5') IS NULL")
                check(cur.fetchone()[0],'Already processed. Use status.')
                current = pool(cur)
        evidence = read_history(stream,current)
    readonly = mode in ('preview','status')
    with psycopg2.connect(os.environ['DATABASE_URL']) as conn:
        conn.set_session(readonly=readonly,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            execute(cur,mode,token,current,evidence)
    print(mode,'OK', 'READ ONLY' if readonly else '(committed)',flush=True)
    if not readonly:
        refresh_cache()
