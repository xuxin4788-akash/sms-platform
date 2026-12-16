"""Isolated GetBill archive. All persisted timestamps are naive UTC."""
import business_policy
import hashlib
import json
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from decimal import Decimal, ROUND_HALF_UP


class InvalidWindow(Exception):
    """Only static, non-sensitive reasons may be written to the service log."""


def init(db):
    script = (Path(__file__).parent / 'deploy/runtime-grants.sql').read_text()
    ddl = script.split('-- BEGIN INFINITY TABLES')[1].split('-- END INFINITY TABLES')[0]
    for sql in ddl.split(';'):
        if sql.strip():
            db.execute(sql)
    db.commit()


def stamp(dt):
    return dt.isoformat(' ', timespec='microseconds')


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def capture(api, db):
    """Record changed assignments inside the same transaction as admin edits."""
    if db.db_type == 'postgres':
        db.execute('SELECT pg_advisory_xact_lock(78431101)')
    users = defaultdict(list)
    bindings = business_policy.voice_bindings(db)
    unresolved = set()
    for r in db.execute("""SELECT u.id,u.username,u.role,u.extnumber,
            t.id AS team_id,t.username AS team_name
        FROM users u
        LEFT JOIN users t ON t.id=u.team_creator_id AND t.role='team_admin'
            AND t.is_active=1 AND t.deleted_at IS NULL
        WHERE u.is_active=1 AND u.deleted_at IS NULL AND TRIM(u.extnumber)<>''""").fetchall():
        num = api._normalize_extnumber(r['extnumber']).lower()
        binding = bindings.get(r['id'])
        if binding:
            users[(binding[1],num)].append(r)
        else:
            unresolved.add(num)
    pool = defaultdict(list)
    for r in db.execute('SELECT country,extnumber,assigned_to FROM extensions').fetchall():
        num = api._normalize_extnumber(r['extnumber']).lower()
        pool[(api.normalize_country(r['country']),num)].append(r['assigned_to'])
    state = {}
    for cc, num in users.keys() | pool.keys():
        if not cc or not num:
            continue
        candidates, owners = users[cc,num], pool[cc,num]
        key = cc + ':' + num
        if num not in unresolved and len(candidates) == 1 and owners == [candidates[0]['id']]:
            u = candidates[0]
            if u['role'] == 'team_member' and u['team_id']:
                state[key] = [u['id'],u['username'],u['team_id'],u['team_name']]
                continue
        if candidates or any(owners):
            state[key] = 'conflict'
    data = json.dumps(state, sort_keys=True)
    prev = db.execute('SELECT bindings FROM infinity_bindings ORDER BY observed_at DESC LIMIT 1').fetchone()
    if not prev or prev['bindings'] != data:
        db.execute('INSERT INTO infinity_bindings(observed_at,bindings) VALUES(?,?)',(stamp(utcnow()),data))


def source(cfg):
    fields = [cfg['country'],cfg['api_domain'].strip().lower(),cfg['voice_appid'].strip()]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def binding_lookup(db, start, end):
    """Resolve [assignment, release) in UTC, including a snapshot before the window."""
    history = db.execute("""SELECT * FROM infinity_bindings WHERE observed_at>=? AND observed_at<?
        OR observed_at=(SELECT MAX(observed_at) FROM infinity_bindings WHERE observed_at<?)
        ORDER BY observed_at""",(stamp(start),stamp(end),stamp(start))).fetchall()
    times = [datetime.fromisoformat(str(r['observed_at'])) for r in history]
    maps = [json.loads(r['bindings']) for r in history]

    def lookup(cc, ext, dt):
        pos = bisect_right(times,dt)-1 if dt and start <= dt < end else -1
        match = maps[pos].get(cc+':'+ext,'unassigned') if pos >= 0 else 'unknown'
        if isinstance(match,list):
            return ('matched', *match)
        return (match,None,None,None,None)
    return lookup


def store(api, db, cfg, bills, start, end):
    """Validate the entire window before advancing the checkpoint. End is exclusive."""
    cc, src = cfg['country'], source(cfg)
    lookup = binding_lookup(db,start,end)
    batch = {}
    for b in bills:
        dt = api._parse_cdr_datetime(b.get('starttime'))
        if not dt or not start <= dt < end or api.normalize_country(str(b.get('country') or '')) not in ('',cc):
            raise InvalidWindow('invalid window')
        ext = api._normalize_extnumber(b.get('extnumber')).lower()
        uuid = api._voice_id(b.get('uuid'))
        # Without a provider UUID use stable call attributes only (not duration/recording).
        identity = ['uuid',uuid] if uuid else ['fields',stamp(dt),ext] + [
            str(b.get(k) or '').strip() for k in ('customuuid','disnumber','destnumber','direction','callmethod')]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if key in batch:
            raise InvalidWindow('ambiguous or duplicated provider page')
        status, *owner = lookup(cc,ext,dt)
        seconds = int(b.get('billsec') or 0)
        if not 0 <= seconds <= 2147483647:
            raise InvalidWindow('invalid billsec')
        batch[key] = (src,key,cc,stamp(dt),ext,int(bool(str(b.get('answertime') or '').strip())),
                      seconds,json.dumps(b,ensure_ascii=False,sort_keys=True),status,*owner)
    sql = """INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,
            raw_json,binding,account_id,account_name,team_id,team_name)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source,call_key) DO NOTHING"""
    if batch:
        if db.db_type == 'postgres':
            from psycopg2.extras import execute_batch
            with db.conn.cursor() as cur:
                execute_batch(cur,sql.replace('?', '%s'),batch.values(),page_size=250)
        else:
            db.conn.executemany(sql,batch.values())
    db.execute("""INSERT INTO infinity_progress(source,country,first_start,through_utc) VALUES(?,?,?,?)
                ON CONFLICT(source) DO UPDATE SET through_utc=excluded.through_utc
                WHERE excluded.through_utc>infinity_progress.through_utc""",(src,cc,stamp(start),stamp(end)))
    db.commit()


def sync_one(api,db,cfg,now):
    src = source(cfg)
    prev = db.execute('SELECT * FROM infinity_progress WHERE source=?',(src,)).fetchone()
    # Leave time for calls to finish. Revisit recent starts for delayed CDRs.
    until = now.replace(microsecond=0) - timedelta(minutes=2)
    midnight = (now-timedelta(hours=4)).replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(hours=4)
    if prev:
        checkpoint = datetime.fromisoformat(str(prev['through_utc']))
        start = max(datetime.fromisoformat(str(prev['first_start'])),checkpoint-timedelta(hours=2))
        until = min(until,checkpoint+timedelta(hours=12))
    else:
        start = midnight
        # Persist the lower bound even on a failed first fetch across midnight.
        db.execute('''INSERT INTO infinity_progress(source,country,first_start,through_utc)
                      VALUES(?,?,?,?) ON CONFLICT(source) DO NOTHING''',
                   (src,cfg['country'],stamp(start),stamp(start)))
        db.commit()
    if until <= start:
        return 0
    offset = timedelta(hours=api._voice_server_tz_hours())
    def provider_time(dt):
        return (dt+offset).strftime('%Y-%m-%d %H:%M:%S')
    db.commit()
    rows, error, meta = api._infinity_walk_records(cfg,provider_time(start),
        provider_time(until-timedelta(seconds=1)),force_refresh=True)
    if error or meta.get('truncated') or len(rows) != meta.get('total'):
        raise InvalidWindow('incomplete provider window')
    current = api.get_voice_config(cfg['country'])
    if not api._infinity_ready(current) or source(current) != src:
        raise InvalidWindow('route changed')
    store(api,db,cfg,rows,start,until)
    return len(rows)


def sync(api, failed_countries=None):
    db = api.get_db()
    capture(api,db)
    db.commit()
    configs = [api._voice_cfg_to_dict(r) for r in api._real_infin8linx_rows()]
    failed = 0
    if not configs:
        print('Infinity: no active configured sources', flush=True)
    for cfg in configs:
        cc = api.normalize_country(cfg['country'])
        if not cc or cc != cfg['country']:
            failed += 1
            print('Infinity configuration without canonical country')
            continue
        try:
            count = sync_one(api,db,cfg,utcnow())
            print('Infinity',cc,'window rows',count,flush=True)
        except Exception as exc:
            db.rollback()
            failed += 1
            if failed_countries is not None:
                failed_countries.append(cc)
            reason = str(exc) if isinstance(exc, InvalidWindow) else type(exc).__name__
            print('Infinity',cc,'sync failed',reason,flush=True)
    return int(bool(failed))


def route_progress(api, db):
    """Current archive coverage, independent of the date filter and call volume."""
    now = utcnow()
    rows = []
    for cfg in api._real_infin8linx_rows():
        cc = cfg['country']
        point = db.execute("""SELECT first_start,through_utc FROM infinity_progress
                              WHERE source=? AND country=?""", (source(cfg),cc)).fetchone()
        row = dict(country=cc,status='not_synced',until=None,lag_minutes=None)
        if point:
            first = datetime.fromisoformat(str(point['first_start']))
            through = datetime.fromisoformat(str(point['through_utc']))
            if through < first or through > now:
                row['status'] = 'invalid'
            elif through > first:
                # Five-minute timer with two-minute safety delay. Keep the 25-minute alert threshold.
                lag = int((now-through).total_seconds() // 60)
                row.update(status='delayed' if lag >= 25 else 'recent',
                           lag_minutes=lag,until=api._utc_to_ve(through))
        rows.append(row)
    return rows


def report(api, db, lo, hi, page, search):
    where = "started_at>=? AND started_at<?"
    args = [lo,hi]
    if search:
        where += " AND (LOWER(account_name) LIKE ? OR LOWER(team_name) LIKE ? OR extension LIKE ? OR country=?)"
        args += ['%'+search+'%']*3 + [search]
    totals = db.execute(f"""SELECT COUNT(*) AS total,COUNT(account_id) AS matched,
        COALESCE(SUM(answered),0) AS answered,COALESCE(SUM(seconds),0) AS seconds
        FROM infinity_cdr WHERE {where}""",args).fetchone()
    rows = db.execute(f"""SELECT started_at,country,extension,account_name,team_name,binding,answered,seconds
        FROM infinity_cdr WHERE {where} ORDER BY started_at DESC,source,call_key LIMIT 51 OFFSET ?""",
        args+[(page-1)*50]).fetchall()
    return dict(dict(totals),more=len(rows)>50,
                progress=route_progress(api,db),
                rows=[dict({k:r[k] for k in r.keys() if k != 'started_at'},
                           start=api._utc_to_ve(r['started_at'])) for r in rows[:50]])


# USD/minute, seconds per billing increment. Simulation only.
PREVIEW_RATES = {'ar': ('0.18', 1), 'pe': ('0.009', 1), 'co': ('0.01', 1), 'mx': ('0.05', 60)}


def _preview_usd(rate, seconds):
    if rate is None:
        return None
    return _usd_from_weighted_seconds(Decimal(rate) * seconds)


def _usd_from_weighted_seconds(weighted):
    return str((weighted / 60).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP))


def settlement_basis(api, db, lo, hi, team_scope=None):
    """Read-only activity by route and owner at call time. Never post to the ledger."""
    routes = []
    for cfg in api._real_infin8linx_rows():
        cc = cfg['country']
        src = source(cfg)
        p = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=?',
                       (src,)).fetchone()
        rate, step = PREVIEW_RATES.get(cc, (None, 1))
        route = dict(country=cc, status='not_synced', groups=[], usd_per_minute=rate,
                     increment_seconds=step, outbound_only=cc == 'co')
        routes.append(route)
        if not p or p['through_utc'] <= p['first_start']:
            continue
        first, until = (stamp(datetime.fromisoformat(str(p[k]))) for k in ('first_start','through_utc'))
        start = max(first, stamp(datetime.fromisoformat(lo))) if lo else first
        end = min(until, stamp(datetime.fromisoformat(hi))) if hi else until
        route.update(first=api._utc_to_ve(first), until=api._utc_to_ve(until))
        if start >= end:
            route['status'] = 'outside'
            continue
        partial = (not lo or stamp(datetime.fromisoformat(lo)) < first or
                   not hi or stamp(datetime.fromisoformat(hi)) > until)
        route['status'] = 'partial' if partial else 'covered'
        # Only parse the archived JSON when a direction-specific contract needs it.
        direction = "'2'"
        if cc == 'co':
            direction = ("TRIM(raw_json::json->>'direction')" if db.db_type == 'postgres'
                         else "TRIM(json_extract(raw_json, '$.direction'))")
        scope_sql = ''
        params = [src, cc, start, end]
        if team_scope is not None:
            scope_sql = """ AND binding='matched' AND team_id=? AND account_id IS NOT NULL
                AND TRIM(COALESCE(team_name,''))<>'' AND TRIM(COALESCE(account_name,''))<>'' """
            params.append(team_scope)
        rows = db.execute(f"""
            WITH scoped AS (
                SELECT answered,seconds,account_id,account_name,extension,team_id,team_name,{direction} AS dir,
                    CASE WHEN binding='matched' AND
                        (account_id IS NULL OR team_id IS NULL OR COALESCE(team_name,'')=''
                         OR COALESCE(account_name,'')='') THEN 'conflict'
                        ELSE binding END AS state
                FROM infinity_cdr WHERE source=? AND country=? AND started_at>=? AND started_at<? {scope_sql}
            )
            SELECT state,CASE WHEN state='matched' THEN team_id END AS owner_id,
                   CASE WHEN state='matched' THEN team_name END AS owner_name,
                   CASE WHEN state='matched' THEN account_id END AS employee_id,
                   CASE WHEN state='matched' THEN account_name END AS employee_name,
                   CASE WHEN state='matched' THEN extension END AS ext,
                   COUNT(*) AS calls,SUM(answered) AS connected,SUM(seconds) AS seconds,
                   SUM(CASE WHEN answered=1 THEN seconds ELSE 0 END) AS connected_seconds,
                   SUM(CASE WHEN answered=1 AND seconds=0 THEN 1 ELSE 0 END) AS zero_seconds,
                   SUM(CASE WHEN answered=1 AND seconds>0 AND dir='2'
                       THEN ((CAST(seconds AS BIGINT)+{step}-1)/{step})*{step} ELSE 0 END) AS rated_seconds,
                   SUM(CASE WHEN answered=1 AND seconds>0 AND dir='1' THEN 1 ELSE 0 END) AS inbound_excluded,
                   SUM(CASE WHEN answered=1 AND seconds>0 AND COALESCE(dir,'') NOT IN ('1','2')
                       THEN 1 ELSE 0 END) AS direction_review
            FROM scoped GROUP BY 1,2,3,4,5,6 ORDER BY 1,2,3,4,5,6
        """,params).fetchall()
        groups = route['groups']
        # One query for both levels. No join to current users or extension owners.
        metrics = ('calls','connected','seconds','connected_seconds','zero_seconds',
                   'rated_seconds','inbound_excluded','direction_review')
        grouped = {}
        for row in rows:
            key = (row['state'], row['owner_id'], row['owner_name'])
            group = grouped.setdefault(key, dict(state=key[0], owner_id=key[1], owner_name=key[2],
                                                  staff={}, **dict.fromkeys(metrics, 0)))
            targets = [group]
            if row['state'] == 'matched':
                uid = row['employee_id']
                employee = group['staff'].setdefault(uid, dict(account_id=uid, names=[], extensions=[],
                                                               **dict.fromkeys(metrics, 0)))
                for field, value in [('names',row['employee_name']), ('extensions',row['ext'])]:
                    if value and value not in employee[field]:
                        employee[field].append(value)
                targets.append(employee)
            for target in targets:
                for metric in metrics:
                    target[metric] += int(row[metric])
        for group in grouped.values():
            group['staff'] = list(group['staff'].values())
            group['employees'] = len(group['staff'])
            for item in [group, *group['staff']]:
                if not rate:
                    item['rated_seconds'] = None
                item['estimate_usd'] = _preview_usd(rate, item['rated_seconds'])
            groups.append(group)
        # Round once per displayed total. Never sum previously rounded amounts.
        total = sum(g['rated_seconds'] for g in groups) if rate else None
        route.update(rated_seconds=total, estimate_usd=_preview_usd(rate, total))
    if team_scope is not None:
        return [r for r in routes if r['groups']]
    return routes


def preview_totals(routes):
    """Consolidate by immutable team ID. Defer currency rounding until each subtotal."""
    totals = {}
    incomplete = []
    for route in routes:
        rate = route['usd_per_minute']
        if route['status'] != 'covered' or not rate:
            incomplete.append(route['country'])
        if not rate:
            continue
        for group in route['groups']:
            owner = group['owner_id'] if group['state'] == 'matched' else None
            for key in (owner, 'total'):
                row = totals.setdefault(key, dict(owner_id=key, names=[], calls=0, connected=0,
                    seconds=0, rated_seconds=0, numerator=Decimal(0), excluded=0))
                if key not in (None, 'total') and group['owner_name'] not in row['names']:
                    row['names'].append(group['owner_name'])
                for field in ('calls', 'connected', 'seconds', 'rated_seconds'):
                    row[field] += group[field]
                row['excluded'] += group['inbound_excluded'] + group['direction_review']
                row['numerator'] += Decimal(rate) * group['rated_seconds']
    for row in totals.values():
        row['estimate_usd'] = _usd_from_weighted_seconds(row.pop('numerator'))
    return dict(incomplete=incomplete, total=totals.pop('total', None),
                pending=totals.pop(None, None), teams=list(totals.values()))


def combined_preview(preview, summary, teams, outside, pool, *, team_only=False):
    """Alternative cost using archived Infinity instead of local voice_records."""
    if not preview['total']:
        return None

    def line(label, posted, voice):
        amounts = {k: Decimal(str(posted.get(k, 0))) for k in ('sms_cost','mail_cost','legacy_cost')}
        infinity = Decimal(voice['estimate_usd']) if voice else Decimal(0)
        return dict(label=label, **{k: format(v, '.2f') for k,v in amounts.items()},
                    infinity=format(infinity, '.6f'), combined=format(sum(amounts.values()) + infinity, '.6f'))

    by_id = {v['owner_id']:v for v in preview['teams']}
    rows = []
    for team in teams:
        uid = team['team_id']
        rows.append(line(f"{team['team_username']} (#{uid})", team, by_id.pop(uid, None)))
    for uid, voice in by_id.items():
        rows.append(line(f"{' / '.join(voice['names'])} (#{uid})", {}, voice))
    if not team_only:
        rows.append(line('Sin equipo de liquidación', outside, None))
        rows.append(line('Sin asignar', pool, preview['pending']))
    total = line('Mi equipo' if team_only else 'Plataforma', summary, preview['total'])
    delta = Decimal(total['combined']) - sum(Decimal(r['combined']) for r in rows)
    return dict(rows=rows, total=total, rounding_delta=format(delta, '.6f'),
                excluded_local_voice=format(Decimal(str(summary['voice_cost'])), '.2f'))


def audit_day(api, day):
    """Reconcile one VE day on the runtime DB without starting workers or writing data."""
    db = api.get_db()
    db.rollback()
    try:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        db.execute("SET LOCAL statement_timeout='90s'")
        if db.execute('SHOW transaction_read_only').fetchone()['transaction_read_only'] != 'on':
            raise RuntimeError('Read-only transaction required')
        if db.execute('SELECT bool_or(is_active) AS active FROM email_config').fetchone()['active'] is not False:
            raise RuntimeError('Cannot verify mail pause')
        with api.app.test_request_context('/?date_from='+day+'&date_to='+day):
            data = api._settlement_report().get_json()
        print('VE',day,'READ ONLY, mail paused. Posted totals USD',data['summary']['total_cost'],
              'breakdown deltas',data['review']['deltas'])
        lo,hi = api.ve_day_utc_bounds(day,day)
        configs = api._real_infin8linx_rows()
        for r in route_progress(api,db):
            print('Sync now',r['country'],r['status'],'through VE',r['until'],'lag minutes',r['lag_minutes'])
        errors = 0
        weighted = Decimal(0)
        agents = {}
        for agent in db.execute("SELECT id FROM users WHERE role='data_agent' AND is_active=1 AND deleted_at IS NULL").fetchall():
            for member in api.access_policy.voice_members(db,agent['id']).values():
                agents[(agent['id'],member['team_id'],member['id'])] = 0
        for cfg, route in zip(configs,data['infinity_basis'],strict=True):
            cc = route['country']
            print(cc,route['status'],'through VE',route.get('until'))
            # Compare immutable owner snapshots and raw per-call pricing with the application.
            rows = db.execute("""SELECT c.*, (SELECT COALESCE(bindings::jsonb -> (c.country||':'||c.extension), '"unassigned"'::jsonb)
                    FROM infinity_bindings WHERE observed_at<=c.started_at
                    ORDER BY observed_at DESC LIMIT 1) AS evidence
                FROM infinity_cdr c JOIN infinity_progress p ON p.source=c.source
                WHERE c.source=? AND c.country=? AND c.started_at>=? AND c.started_at<?
                AND c.started_at>=p.first_start AND c.started_at<p.through_utc""",
                (source(cfg),cc,lo,hi)).fetchall()
            totals = defaultdict(lambda:[0,0,0,0])
            mismatches = 0
            rate = {'mx':'0.05','ar':'0.18','pe':'0.009','co':'0.01'}.get(cc)
            if not rate:
                print('No rate',cc,len(rows))
                errors += 1
                continue
            for r in rows:
                raw = json.loads(r['raw_json'])
                seconds = int(raw.get('billsec') or 0)
                answered = int(bool(str(raw.get('answertime') or '').strip()))
                owner = [r[k] for k in ('account_id','account_name','team_id','team_name')]
                expected = r['evidence']
                if r['binding']=='matched':
                    ok = all(owner) and expected == owner
                else:
                    ok = all(x is None for x in owner) and (expected or 'unknown') == r['binding']
                mismatches += int(not ok or seconds!=r['seconds'] or answered!=r['answered'])
                rated = seconds if answered and (cc!='co' or str(raw.get('direction')).strip()=='2') else 0
                if cc=='mx':
                    rated = ((rated+59)//60)*60
                key = (r['binding'],r['team_id'],r['account_id'])
                for i,n in enumerate((1,answered,seconds,rated)):
                    totals[key][i] += n
            app_totals = defaultdict(lambda:[0,0,0,0])
            for group in route['groups']:
                for staff in group['staff'] or [group]:
                    key = (group['state'],group['owner_id'],staff.get('account_id'))
                    for i,k in enumerate(('calls','connected','seconds','rated_seconds')):
                        app_totals[key][i] += staff[k]
            rated_sum = sum(v[3] for v in totals.values())
            weighted += Decimal(rate)*rated_sum
            amount = _preview_usd(rate,rated_sum)
            errors += mismatches + int(totals!=app_totals or (bool(rows) and amount!=route['estimate_usd']))
            print(cc,'calls',len(rows),'rated seconds',rated_sum,'USD',amount,'raw/owner mismatches',mismatches,
                  'employee totals match',totals==app_totals)
            for key,v in sorted(totals.items(),key=lambda x:str(x[0])):
                print(cc,'binding/team/employee',key,'calls/answered/seconds/rated',v,'USD',_preview_usd(rate,v[3]))
            for agent,team,employee in agents:
                agents[agent,team,employee] += totals.get(('matched',team,employee),[0])[0]
        for key,n in agents.items():
            print('Agent/team/employee IDs',key,'visible calls across routes',n)
        combined = data['infinity_preview']['combined']
        if combined:
            for line in combined['rows']+[combined['total']]:
                print(line['label'],'SMS/mail/legacy',line['sms_cost'],line['mail_cost'],line['legacy_cost'],
                      'Infinity',line['infinity'],'combined USD',line['combined'])
                errors += int(sum(Decimal(line[k]) for k in ('sms_cost','mail_cost','legacy_cost','infinity'))
                              !=Decimal(line['combined']))
            errors += int(combined['total']['infinity'] != _usd_from_weighted_seconds(weighted))
            delta = Decimal(combined['total']['combined']) - sum(Decimal(r['combined']) for r in combined['rows'])
            errors += int(delta != Decimal(combined['rounding_delta']) or
                          abs(delta) > Decimal('0.000001') * (len(combined['rows'])+1)/2)
            print('Combined rounding delta',combined['rounding_delta'],'excluded local voice',combined['excluded_local_voice'])
        else:
            print('No priced calls. Combined estimate unavailable.')
        print('Incomplete routes',data['infinity_preview']['incomplete'],'review errors',errors)
        return int(bool(errors or not data['review']['balanced']))
    finally:
        db.rollback()
