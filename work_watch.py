"""Current shifts, connection status and scoped incidents. No customer content."""
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import g, jsonify, request

import access_policy
import business_policy
import infinity_archive

TRANSITIONS = {'off': ('working',), 'break': ('working',), 'working': ('lunch',)}
LUNCH_MS = 70 * 60 * 1000
VERIFY_MS = 180000
REMINDER_MS = 180000
WARNING_MS = 600000
# Internal policy only. Neither clients nor team settings can select an audience.
INBOX_ROLE = 'data_agent'


def inbox_allowed(user, is_lead, pages):
    role = 'group_lead' if is_lead else 'data_agent'
    return user['role']=='data_agent' and 'agent-report' in pages and role==INBOX_ROLE


def inactivity_level(elapsed, covered):
    # A delayed scan sends only the highest verified level, never a burst of two.
    for threshold, kind in ((WARNING_MS,'idle_warning'),(REMINDER_MS,'idle_notice')):
        if elapsed >= threshold + VERIFY_MS and covered >= threshold:
            return kind


def init(db):
    sql = Path(__file__).with_name('deploy').joinpath('work-watch.sql').read_text()
    for stmt in sql.split(';'):
        if stmt.strip().startswith(('CREATE TABLE','CREATE INDEX')):
            db.execute(stmt)
    db.commit()


def now_ms():
    return time.time_ns() // 1000000


HOUR = 3600000
DAY = 24 * HOUR


def shift_window(at):
    # Caracas 02:00 is 06:00 UTC. The login day spans midnight.
    start = at - (at - 6 * HOUR) % DAY
    return start, start + 16 * HOUR, start + DAY


def enabled(settings):
    return bool(settings) and json.loads(settings).get('work_watch') is True


def session_user(db, uid):
    # Read the current team, its policy and this exact membership's shift together.
    row = db.execute("""SELECT u.*, b.settings AS watch_settings, CASE WHEN w.phase='break' AND w.kind='lunch' THEN 'lunch'
            ELSE w.phase END AS watch_phase,w.since_ms AS watch_start
        FROM users u LEFT JOIN business_access b ON b.uid=u.team_creator_id
        AND b.team_id=u.team_creator_id AND u.role='team_member'
        LEFT JOIN work_watch w ON w.uid=u.id AND w.team=u.team_creator_id
        WHERE u.id=? AND u.is_active=1 AND u.deleted_at IS NULL""",(uid,)).fetchone()
    if not row:
        return None
    user = dict(row)
    g.watch_enabled = enabled(user.pop('watch_settings'))
    phase = user.pop('watch_phase')
    g.watch_start = user.pop('watch_start')
    g.watch_now = now_ms()
    start, g.watch_end, g.logout_at = shift_window(g.watch_now)
    if not g.watch_start or g.watch_start < start:
        phase = 'off'
    g.watch_phase = (phase or 'off') if g.watch_enabled else None
    return user


def guard():
    if not g.watch_enabled:
        if request.endpoint in ('work_shift','work_pulse'):
            return jsonify(error='Control desactivado / 未开启班次监控',watch_disabled=True),403
        return
    if request.endpoint not in ('get_me','work_shift','work_pulse') and g.watch_phase!='working':
        return jsonify(error='Inicie o reanude el turno / 请先签到或结束休息',
                       shift_required=True,phase=g.watch_phase),403


def record_mark(db, ids, at, kind):
    # One marker per successful work transition. No timer or heartbeat writes.
    day, end, _ = shift_window(at)
    if not ids or at >= end:
        return
    marks = ','.join('?' for _ in ids)
    db.execute(f"""INSERT INTO work_activity_mark(uid,team,shift_ms,at_ms,kind,phone_country)
        SELECT w.uid,w.team,w.since_ms,?,?,CASE WHEN trim(coalesce(u.extnumber,''))='' THEN ''
            ELSE coalesce((SELECT lower(e.country) FROM extensions e WHERE e.assigned_to=u.id
                AND e.extnumber=u.extnumber ORDER BY e.id LIMIT 1),'unknown') END
        FROM work_watch w JOIN users u ON u.id=w.uid
        WHERE w.uid IN ({marks}) AND w.phase='working' AND w.since_ms>=? AND w.since_ms<=?
        ON CONFLICT DO NOTHING""",(at,kind,*ids,day,at))


def touch(db, kind):
    user = getattr(g, 'user', None)
    if not user or user['role'] != 'team_member' or not getattr(g,'watch_enabled',False):
        return
    at = now_ms()
    start, end, _ = shift_window(at)
    if at >= end or (getattr(g,'watch_start',None) or 0) < start:
        return
    changed = db.execute("""UPDATE work_watch SET last_ms=?,kind=? WHERE uid=? AND team=?
        AND phase='working' AND last_ms<?""",
        (at, kind, user['id'], user['team_creator_id'], at))
    if changed.rowcount:
        record_mark(db,[user['id']],at,kind)


def shift(db, user, target, lock):
    uid, team = user['id'], user['team_creator_id']
    lock(db, uid)
    if not current(db, user):
        return jsonify(error='Sesión expirada'),401
    # Serialize with the administrator's policy update.
    lock(db, team)
    if business_policy.load(db,team).get('work_watch') is not True:
        return jsonify(error='Control desactivado',watch_disabled=True),403
    row = db.execute('SELECT phase,kind,since_ms FROM work_watch WHERE uid=? AND team=?', (uid,team)).fetchone()
    now = now_ms()
    day, end, _ = shift_window(now)
    phase = row['phase'] if row and row['since_ms'] >= day else 'off'
    lunch = phase=='break' and row['kind']=='lunch'
    if target not in TRANSITIONS[phase] or (lunch and target!='working'):
        return jsonify(error='Actualice el turno / 请刷新班次状态'), 409
    if target=='lunch' and now >= end:
        return jsonify(error='Fuera del horario de control / 监控已停止'),409
    if target=='lunch':
        from flask import session
        record_mark(db,[uid],now,'stop')
        db.execute("UPDATE work_watch SET phase='break',kind='lunch',since_ms=?,last_ms=? WHERE uid=? AND team=?",
                   (now,now,uid,team))
        db.execute("UPDATE users SET session_token=NULL WHERE id=?",(uid,))
        emit(db,uid,team,'lunch',now,now)
        db.commit()
        session.clear()
        return jsonify(phase='lunch',deadline=now+LUNCH_MS)
    if lunch:
        start = row['since_ms']
        if now-start>LUNCH_MS and now < end:
            emit(db,uid,team,'lunch_late',start,start+LUNCH_MS+1)
        db.execute("""UPDATE work_event SET recovered=? WHERE uid=? AND team=? AND anchor=?
            AND kind IN ('lunch','lunch_late') AND recovered IS NULL""",(now,uid,team,start))
    pulse(db, user, now, reset=phase!="working")
    db.execute("""INSERT INTO work_watch(uid,team,phase,since_ms,last_ms,kind)
        VALUES (?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET team=excluded.team,
        phase=excluded.phase,since_ms=excluded.since_ms,last_ms=excluded.last_ms,kind=excluded.kind""",
        (uid,team,target,now,now,'resume' if phase=='break' and target=='working' else target))
    record_mark(db,[uid],now,'start')
    db.commit()
    return jsonify(phase=target)


def epoch(dt):
    return int(datetime.fromisoformat(str(dt)).replace(tzinfo=timezone.utc).timestamp()*1000)


def calls(db, active, routes, now, parse_time):
    # Read only the authorized, current shift and immutable call-time owner.
    if not active:
        return {}
    earliest = min(r['since_ms'] for r in active.values())
    start = datetime.fromtimestamp(earliest/1000, timezone.utc).replace(tzinfo=None)
    marks = ','.join('?' for _ in active)
    # Live calls placed through this application take priority while answered.
    for call in db.execute(f"""SELECT created_by,initiated_at,status,finished_at FROM voice_records
            WHERE initiated_at>=? AND created_by IN ({marks}) AND provider='infin8linx'
            AND status<>'failed' AND (status='answered' OR finished_at IS NOT NULL)""",
            (infinity_archive.stamp(start),*active)).fetchall():
        r = active[call['created_by']]
        at = epoch(call['initiated_at'])
        if not r['since_ms'] <= at <= now:
            continue
        if call['finished_at']:
            end = epoch(call['finished_at'])
            if r['last_ms'] < end <= now:
                r.update(last_ms=end, kind='dial')
        elif now-at < 900000:
            r.update(last_ms=now,kind='talking')
    endfield = ("raw_json::json->>'endtime'" if db.db_type=='postgres'
                else "json_extract(raw_json,'$.endtime')")
    direction = ("raw_json::json->>'direction'" if db.db_type=='postgres'
                 else "json_extract(raw_json,'$.direction')")
    until = datetime.fromtimestamp(now/1000, timezone.utc).replace(tzinfo=None)
    coverage = {}
    for cfg in routes():
        span = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=? AND country=?',
                          (infinity_archive.source(cfg),cfg['country'])).fetchone()
        if span and span['through_utc']:
            coverage[cfg['country'].lower()] = (epoch(span['first_start']),epoch(span['through_utc']))
        args = (infinity_archive.source(cfg),cfg['country'],infinity_archive.stamp(start),infinity_archive.stamp(until),*active)
        rows = db.execute(f"""SELECT *,{endfield} AS ended FROM (
            SELECT c.account_id,c.team_id,c.started_at,c.seconds,c.answered,c.raw_json,
                   ROW_NUMBER() OVER (PARTITION BY c.account_id,c.team_id
                                      ORDER BY c.started_at DESC,c.seconds DESC,c.call_key) AS rn
            FROM infinity_cdr c JOIN infinity_progress p ON p.source=c.source AND p.country=c.country
            WHERE c.source=? AND c.country=? AND c.started_at>=? AND c.started_at<=? AND c.started_at>=p.first_start
            AND c.started_at<p.through_utc AND c.binding='matched' AND c.account_id IN ({marks})
            AND TRIM(CAST({direction} AS TEXT))='2') ranked WHERE rn=1""", args).fetchall()
        for call in rows:
            r = active[call['account_id']]
            at = epoch(call['started_at'])
            if call['team_id'] != r['team'] or at < r['since_ms']:
                continue
            end = at + (call['seconds']*1000 if call['answered'] else 0)
            actual = parse_time(call['ended'])
            if actual and at <= epoch(actual) <= now:
                end = epoch(actual)
            if r['last_ms'] < end <= now:
                r.update(last_ms=end, kind='infinity')


    return coverage


def current(db, user):
    from flask import session
    return db.execute("""SELECT id FROM users WHERE id=? AND team_creator_id=? AND role='team_member'
        AND session_token=? AND is_active=1 AND deleted_at IS NULL""",
        (user['id'],user['team_creator_id'],session.get('session_token'))).fetchone()


# Match full assignments only. Both dispatch and read check current live membership.
def audiences(db, agent=None):
    marks = ','.join('?' for _ in access_policy.MEMBER_BUNDLE)
    # Group grants before joining employees: avoid repeating the integer/text
    # comparison for every individual capability. Keep the live scope checks.
    where = 'AND a.subject_id=?' if agent is not None else ''
    args = (agent,) if agent is not None else ()
    if INBOX_ROLE not in ('data_agent','group_lead'):
        return {}
    exclude = 'NOT' if INBOX_ROLE=='data_agent' else ''
    rows = db.execute(f"""WITH bundled AS (
        SELECT a.subject_id,a.team_id,a.resource FROM access_grants a
        WHERE a.capability IN ({marks}) {where}
        GROUP BY a.subject_id,a.team_id,a.resource HAVING COUNT(DISTINCT a.capability)=?
    )
    SELECT d.id AS agent,t.id AS team,m.id AS member FROM bundled b
    JOIN users d ON d.id=b.subject_id AND d.team_creator_id=b.team_id
    JOIN users t ON t.id=b.team_id
    JOIN users m ON m.team_creator_id=t.id AND CAST(m.id AS TEXT)=b.resource
    WHERE d.role='data_agent' AND d.is_active=1 AND d.deleted_at IS NULL
      AND t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL
      AND m.role='team_member' AND m.is_active=1 AND m.deleted_at IS NULL
      AND {exclude} EXISTS (SELECT 1 FROM access_grants l WHERE l.subject_id=d.id AND l.capability='group_lead' AND l.resource='')""",
        (*access_policy.MEMBER_BUNDLE,*args,len(access_policy.MEMBER_BUNDLE))).fetchall()
    out = {}
    for r in rows:
        out.setdefault((r['team'],r['member']),set()).add(r['agent'])
    return out


def emit(db, uid, team, kind, anchor, issued, recipients=None):
    eid = uuid.uuid4().hex
    # Do not reissue a legacy warning or send a lower level after escalation.
    guard = ''
    args = (eid,uid,team,kind,anchor,issued)
    if kind in ('idle_notice','idle_warning'):
        guard = """ WHERE NOT EXISTS (SELECT 1 FROM work_event
            WHERE uid=? AND team=? AND anchor=? AND kind IN ('idle','idle_warning'))"""
        args += (uid,team,anchor)
    inserted = db.execute("""INSERT INTO work_event(eid,uid,team,kind,anchor,issued)
        SELECT ?,?,?,?,?,?""" + guard + ' ON CONFLICT(uid,team,kind,anchor) DO NOTHING',args)
    if not inserted.rowcount or kind in ('replace','lunch'):
        return
    if recipients is None:
        recipients = audiences(db)
    for agent in recipients.get((team,uid),()):
        db.execute('INSERT INTO work_inbox(agent,eid) VALUES(?,?)',(agent,eid))


# One local Compose volume shared by all Gunicorn workers and the scanner.
# A hint is valid only for one exact committed heartbeat, never another shift.
def cache_dir():
    location = os.environ.get('WATCH_STATE_DIR')
    return Path(location) if location else None


def latest(uid, team, beat):
    root = cache_dir()
    if not root or not beat:
        return beat
    try:
        saved_team, base, at = map(int, (root / str(uid)).read_text().split())
        if saved_team == team and base == beat and beat < at < beat + 30000:
            return at
    except (ValueError, OSError):
        pass
    return beat


def remember(uid, team, beat, now):
    root = cache_dir()
    if not root or not beat or not 0 <= now-beat < 30000:
        return False
    import fcntl
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (root / (str(uid)+'.lock')).open('a') as mutex:
            fcntl.flock(mutex, fcntl.LOCK_EX)
            if latest(uid, team, beat) >= now:
                return True
            with tempfile.NamedTemporaryFile(dir=root, mode='w', delete=False) as f:
                f.write(f'{team} {beat} {now}')
            os.replace(f.name, root / str(uid))
        return True
    except OSError:
        # Degrade to the original synchronous database write.
        return False


def pulse(db, user, now, reset=False, login=False, leaving=False, regular=False):
    """Caller serializes on the user. Never treat a heartbeat as work."""
    uid, team = user['id'], user['team_creator_id']
    if user['role']!='team_member' or not team:
        return
    day, end, _ = shift_window(now)
    if now >= end:
        return
    if (login or leaving) and business_policy.load(db,team).get('work_watch') is not True:
        return
    p = db.execute("""SELECT w.phase,w.since_ms,p.beat,p.exit_ms FROM work_watch w
        JOIN work_presence p ON w.uid=p.uid AND w.team=p.team
        WHERE w.uid=? AND w.team=?""",(uid,team)).fetchone()
    working = p and p['phase']=='working' and p['since_ms']>=day
    if not working and not reset:
        return
    if working and not reset:
        beat = latest(uid,team,p['beat'])
        if not p['exit_ms'] and now-beat>=180000:
            emit(db,uid,team,'lost',beat,beat+180000)
        if login and not p['exit_ms'] and now-beat<60000:
            emit(db,uid,team,'replace',now,now)
        if not regular or p['exit_ms'] or now-beat >= 180000:
            db.execute("""UPDATE work_event SET recovered=? WHERE uid=? AND team=?
                AND kind IN ('lost','logout') AND recovered IS NULL""",(now,uid,team))
        if leaving:
            emit(db,uid,team,'logout',now,now)
    db.execute("""INSERT INTO work_presence(uid,team,beat,exit_ms) VALUES(?,?,?,?)
        ON CONFLICT(uid) DO UPDATE SET team=excluded.team,beat=excluded.beat,exit_ms=excluded.exit_ms""",
        (uid,team,now,now if leaving else None))


def stop(db,uid):
    stop_many(db,[uid])


def stop_many(db,ids):
    if not ids:
        return
    marks = ','.join('?' for _ in ids)
    record_mark(db,ids,now_ms(),'stop')
    db.execute(f"UPDATE work_watch SET phase='off' WHERE uid IN ({marks}) AND phase<>'off'",tuple(ids))
    db.execute(f"""UPDATE work_event SET recovered=? WHERE uid IN ({marks}) AND recovered IS NULL
        AND kind IN ('lost','logout')""",(now_ms(),*ids))


def scan(db,routes,parse_time):
    """Scheduled job independent of browsers. Recheck the shift after taking row locks."""
    now = now_ms()
    day, end, _ = shift_window(now)
    if now >= end:
        db.commit()
        return
    candidates = db.execute("""SELECT w.*,p.beat,p.exit_ms,m.extnumber,b.settings FROM work_watch w
        JOIN business_access b ON b.uid=w.team AND b.team_id=w.team
        JOIN work_presence p ON p.uid=w.uid AND p.team=w.team
        JOIN users m ON m.id=w.uid AND m.team_creator_id=w.team
        JOIN users t ON t.id=w.team AND t.role='team_admin'
        WHERE t.deleted_at IS NULL AND t.is_active=1
        AND m.is_active=1 AND m.deleted_at IS NULL AND m.role='team_member'
        AND w.since_ms>=? AND ((w.phase='working' AND (w.last_ms<=? OR (p.exit_ms IS NULL AND p.beat<=?)))
          OR (w.phase='break' AND w.kind='lunch' AND w.since_ms<?
              AND NOT EXISTS (SELECT 1 FROM work_event e WHERE e.uid=w.uid AND e.team=w.team
                  AND e.kind='lunch_late' AND e.anchor=w.since_ms)))""",
        (day,now-REMINDER_MS-VERIFY_MS,now-180000,now-LUNCH_MS)).fetchall()
    candidates = [r for r in candidates if enabled(r['settings'])]
    due = {r['uid']:dict(r) for r in candidates if r['phase']=='working' and now-r['last_ms']>=REMINDER_MS+VERIFY_MS}
    spans = calls(db,due,routes,now,parse_time)
    phones = business_policy.voice_bindings(db) if due else {}
    recipients = audiences(db) if candidates else {}
    for old in sorted(candidates,key=lambda r:r['uid']):
        uid,team = old['uid'],old['team']
        if db.db_type=='postgres' and not db.execute(
                'SELECT id FROM users WHERE id=? FOR UPDATE SKIP LOCKED',(uid,)).fetchone():
            continue
        sql = """SELECT w.last_ms,p.beat,p.exit_ms FROM work_watch w JOIN work_presence p
            ON p.uid=w.uid AND p.team=w.team WHERE w.uid=? AND w.team=? AND w.phase=?
            AND w.since_ms=?"""
        r = db.execute(sql+(' FOR UPDATE' if db.db_type=='postgres' else ''),
                       (uid,team,old['phase'],old['since_ms'])).fetchone()
        if not r:
            continue
        if now_ms() >= end:
            break
        if old['phase']=='break':
            emit(db,uid,team,'lunch_late',old['since_ms'],old['since_ms']+LUNCH_MS+1,recipients)
            continue
        beat = latest(uid,team,r['beat'])
        if not r['exit_ms'] and now-beat>=180000:
            emit(db,uid,team,'lost',beat,beat+180000,recipients)
        if uid not in due or r['last_ms']!=old['last_ms']:
            continue
        anchor = due[uid]['last_ms']
        elapsed = now-anchor
        covered = elapsed
        phone = phones.get(uid)
        if phone or old['extnumber']:
            span = spans.get(phone[1]) if phone else None
            if not span or span[0]>anchor:
                continue
            covered = span[1]-anchor
        level = inactivity_level(elapsed, covered)
        if level:
            emit(db,uid,team,level,anchor,now,recipients)
    db.commit()


def statistics(db, people, lo, hi, *, routes=None, parse_time=None):
    if not people:
        return
    start,end,now = epoch(lo),epoch(hi),now_ms()
    marks = ','.join('?' for _ in people)
    for row in people.values():
        row.update(presence='off',warnings=0,logouts=0,drops=0,offline=0,
                   idle_notices=0,idle_warnings=0,idle_intervals=0,idle_seconds=0)
    day, cutoff, _ = shift_window(now)
    for r in db.execute(f"""SELECT w.uid,w.team,w.phase,w.since_ms,p.beat,p.exit_ms,b.settings FROM work_watch w
        JOIN business_access b ON b.uid=w.team AND b.team_id=w.team
        JOIN users m ON w.uid=m.id AND w.team=m.team_creator_id
        LEFT JOIN work_presence p ON p.uid=w.uid AND p.team=w.team WHERE w.uid IN ({marks})""",
        tuple(people)).fetchall():
        if now >= cutoff or r['since_ms'] < day or not enabled(r['settings']):
            continue
        status = r['phase']
        if status=='working':
            age = now-(latest(r['uid'],r['team'],r['beat']) or 0)
            status = 'logout' if r['exit_ms'] else 'lost' if age>=180000 else 'stale' if age>=60000 else 'online'
        people[r['uid']]['presence'] = status
    for e in db.execute(f"""SELECT e.* FROM work_event e JOIN users m
        ON m.id=e.uid AND m.team_creator_id=e.team WHERE e.uid IN ({marks})
        AND e.anchor<? AND (e.issued>=? OR (e.kind IN ('lost','logout') AND
        (e.recovered IS NULL OR e.recovered>?)))""",(*people,end,start,start)).fetchall():
        row = people[e['uid']]
        field = {'idle':'warnings','idle_warning':'warnings','logout':'logouts','lost':'drops'}.get(e['kind'])
        if start<=e['issued']<end and e['kind'] in ('idle_notice','idle_warning'):
            row['idle_notices' if e['kind']=='idle_notice' else 'idle_warnings'] += 1
        if field and start<=e['issued']<end:
            row[field]+=1
        if e['kind'] in ('lost','logout'):
            row['offline']+=max(0,min(end,e['recovered'] or now,shift_window(e['anchor'])[1])-max(start,e['anchor']))
    from scripts.idle_intervals import INTERVAL_MS, report_counts
    counts = report_counts(db,people,lo,hi,now,routes,parse_time) if routes is not None else {}
    for mid,row in people.items():
        row['offline']//=1000
        row['idle_intervals'] = counts.get(mid,0)
        row['idle_seconds'] = row['idle_intervals'] * (INTERVAL_MS // 1000)


def busy(db):
    # A single cheap snapshot. PostgreSQL exposes same-role activity to sms_runtime.
    return db.execute("""SELECT count(*) >= 4 OR
        coalesce(bool_or(wait_event_type='Lock'), false) AS busy
        FROM pg_stat_activity WHERE datname=current_database()
        AND pid<>pg_backend_pid() AND backend_type='client backend' AND state='active'""").fetchone()['busy']


def serve(app, get_db, routes, parse_time):
    """One foreground worker per shared volume. systemd restarts on error."""
    import fcntl
    root = cache_dir()
    if not root:
        raise RuntimeError('WATCH_STATE_DIR required')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (root/'scanner.lock').open('a') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deferred = None
        while True:
            start = time.monotonic()
            with app.app_context():
                db = get_db()
                db.execute("SET LOCAL statement_timeout='45s'")
                db.execute("SET LOCAL lock_timeout='5s'")
                # Never defer the initial scan or more than two consecutive ticks.
                if deferred is not None and deferred < 2 and busy(db):
                    deferred += 1
                    if deferred == 1:
                        print('work-watch: database busy, yielding to business requests',flush=True)
                else:
                    db.execute("SET LOCAL max_parallel_workers_per_gather=0")
                    scan(db,routes,parse_time)
                    Path('/tmp/work-scan.ok').touch()
                    deferred = 0
            time.sleep(max(1,15-(time.monotonic()-start)))


def install(app, get_db, login, lock, permissions):
    @app.route('/api/work/shift', methods=['GET','POST'])
    @login
    def work_shift():
        user, db = g.user, get_db()
        uid, team = user['id'], user['team_creator_id']
        if user['role']!='team_member' or not team:
            return jsonify(error='Acceso denegado'),403
        if request.method=='POST':
            data = request.get_json(silent=True)
            if not isinstance(data,dict) or set(data)!={'phase'}:
                return jsonify(error='Solicitud inválida'),400
            return shift(db,user,data['phase'],lock)
        return jsonify(phase=g.watch_phase)


    @app.post('/api/work/pulse')
    @login
    def work_pulse():
        user, db = g.user,get_db()
        if user['role']!='team_member':
            return jsonify(error='Acceso denegado'),403
        uid, team = user['id'], user['team_creator_id']
        if g.watch_now >= g.watch_end:
            return jsonify(phase='closed')
        if g.watch_phase=='off':
            return jsonify(phase='off')
        state = db.execute('''SELECT w.phase,w.since_ms,p.beat,p.exit_ms FROM work_watch w
            LEFT JOIN work_presence p ON w.uid=p.uid AND w.team=p.team
            WHERE w.uid=? AND w.team=?''',(uid,team)).fetchone()
        if not state or state['phase']!='working':
            if g.watch_phase=='lunch':
                return jsonify(phase='lunch',deadline=g.watch_start+LUNCH_MS)
            return jsonify(phase=state['phase'] if state else 'off')
        if not state['exit_ms'] and remember(uid,team,state['beat'],now_ms()):
            return jsonify(phase='working')
        lock(db,uid)
        if not current(db,user):
            return jsonify(error='Sesión expirada'),401
        pulse(db,user,now_ms(),regular=True)
        phase = db.execute('SELECT phase FROM work_watch WHERE uid=? AND team=?',
                           (user['id'],user['team_creator_id'])).fetchone()
        db.commit()
        return jsonify(phase=phase['phase'] if phase else 'off')

    @app.route('/api/work/watch',methods=['GET','POST'])
    @login
    def work_watch():
        user,db = g.user,get_db()
        uid = user['id']
        if user['role']!='data_agent' or not inbox_allowed(
                user, bool(db.execute("SELECT 1 FROM access_grants WHERE subject_id=? AND capability='group_lead' AND resource=''",
                                      (uid,)).fetchone()), permissions(user)):
            return jsonify(error='Acceso denegado'),403
        team = user['team_creator_id']
        ids = [mid for (tid,mid),agents in audiences(db,uid).items() if tid==team and uid in agents]
        member = request.args.get('member','')
        if member:
            if member not in map(str,ids):
                return jsonify(error='Acceso denegado'),403
            ids = [int(member)]
        if not ids:
            return jsonify(rows=[],unread=0,total=0) if request.method=='GET' else (jsonify(error='Sin acceso'),403)
        marks = ','.join('?' for _ in ids)
        scope = f""" FROM work_inbox i JOIN work_event e ON i.eid=e.eid
                   JOIN users m ON m.id=e.uid AND m.team_creator_id=e.team
                   WHERE i.agent=? AND e.team=? AND e.uid IN ({marks})"""
        args = (uid,team,*ids)
        if member and request.args.get('day'):
            from datetime import timedelta
            try:
                lo = epoch(datetime.strptime(request.args['day'],'%Y-%m-%d')+timedelta(hours=4))
                hi = epoch(datetime.strptime(request.args['end'],'%Y-%m-%d')+timedelta(days=1,hours=4))
            except (ValueError,KeyError,OverflowError):
                return jsonify(error='Fecha no válida'),400
            scope+=" AND e.kind IN ('idle','idle_warning') AND e.issued>=? AND e.issued<?"
            args+= (lo,hi)
        if request.method=='POST':
            data = request.get_json(silent=True)
            eid = data.get('eid') if isinstance(data,dict) else None
            if not isinstance(eid,str) or not eid or len(eid)>32:
                return jsonify(error='Solicitud inválida'),400
            filt = '' if eid=='all' else ' AND e.eid=?'
            changed = db.execute("""UPDATE work_inbox SET seen=? WHERE agent=? AND seen IS NULL
                AND eid IN (SELECT e.eid"""+scope+filt+')',
                (now_ms(),uid,*args,*(() if not filt else (eid,)))).rowcount
            db.commit()
            return jsonify(changed=changed)
        if 'badge' in request.args:
            # The bell shows 99+. Never fetch message bodies or count read history.
            unread = db.execute("SELECT COUNT(*) AS n FROM (SELECT 1"+scope+
                " AND i.seen IS NULL LIMIT 100) pending",args).fetchone()['n']
            response = jsonify(unread=unread)
            response.headers['Cache-Control']='private, no-store'
            return response
        counts = db.execute("SELECT COUNT(*) AS total,COUNT(i.seen) AS viewed"+scope,args).fetchone()
        offset = request.args.get('offset',0,type=int)
        if not 0<=offset<=2147483647:
            return jsonify(error='Página inválida'),400
        if 'unread' in request.args:
            scope+=' AND i.seen IS NULL'
        rows = db.execute("""SELECT e.eid,e.kind,e.uid,m.username,e.anchor,e.issued,e.recovered,i.seen"""
            +scope+' ORDER BY e.issued DESC,e.eid LIMIT 30 OFFSET ?',(*args,offset)).fetchall()
        result = jsonify(rows=[dict(r) for r in rows],total=counts['total'],unread=counts['total']-counts['viewed'])
        result.headers['Cache-Control']='private, no-store'
        return result
