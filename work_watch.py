"""One current shift per employee. No customer content or history collection."""
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import g, jsonify, request

import access_policy
import business_policy
import infinity_archive

LIMIT = 180
TRANSITIONS = {'off': ('working',), 'break': ('working', 'off'), 'working': ('break', 'off')}


def init(db):
    sql = Path(__file__).with_name('deploy').joinpath('work-watch.sql').read_text()
    db.execute(next(s for s in sql.split(';') if 'CREATE TABLE' in s))
    db.commit()


def now_ms():
    return time.time_ns() // 1000000


def touch(db, kind):
    user = getattr(g, 'user', None)
    if not user or user['role'] != 'team_member':
        return
    at = now_ms()
    db.execute("""UPDATE work_watch SET last_ms=?,kind=? WHERE uid=? AND team=?
        AND phase='working' AND last_ms<?""",
        (at, kind, user['id'], user['team_creator_id'], at))


def shift(db, user, target, lock):
    uid, team = user['id'], user['team_creator_id']
    lock(db, uid)
    if not db.execute("""SELECT id FROM users WHERE id=? AND team_creator_id=? AND role='team_member'
                         AND deleted_at IS NULL AND is_active=1""", (uid,team)).fetchone():
        return jsonify(error='Acceso denegado'),403
    row = db.execute('SELECT phase FROM work_watch WHERE uid=? AND team=?', (uid,team)).fetchone()
    phase = row['phase'] if row else 'off'
    if target not in TRANSITIONS[phase]:
        return jsonify(error='Actualice el turno / 请刷新班次状态'), 409
    now = now_ms()
    db.execute("""INSERT INTO work_watch(uid,team,phase,since_ms,last_ms,kind)
        VALUES (?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET team=excluded.team,
        phase=excluded.phase,since_ms=excluded.since_ms,last_ms=excluded.last_ms,kind=excluded.kind""",
        (uid,team,target,now,now,'resume' if phase=='break' and target=='working' else target))
    db.commit()
    return jsonify(phase=target)


def epoch(dt):
    return int(datetime.fromisoformat(str(dt)).replace(tzinfo=timezone.utc).timestamp()*1000)


def calls(db, active, routes, now, parse_time):
    # Read only the authorized, current shift and immutable call-time owner.
    if not active:
        return
    earliest = min(r['since_ms'] for r in active.values())
    start = datetime.fromtimestamp(earliest/1000, timezone.utc).replace(tzinfo=None)
    marks = ','.join('?' for _ in active)
    # Live calls placed through this application take priority while answered.
    for call in db.execute(f"""SELECT created_by,initiated_at,status,finished_at FROM voice_records
            WHERE initiated_at>=? AND created_by IN ({marks}) AND provider='infin8linx'
            AND (status='answered' OR finished_at IS NOT NULL)""",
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
    for cfg in routes():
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


def install(app, get_db, login, lock, permissions, routes, parse_time):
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
        row = db.execute('SELECT phase FROM work_watch WHERE uid=? AND team=?',(uid,team)).fetchone()
        return jsonify(phase=row['phase'] if row else 'off')

    @app.get('/api/work/watch')
    @login
    def work_watch():
        user, db = g.user, get_db()
        role, uid = user['role'],user['id']
        scope, args = '', ()
        if role=='team_admin':
            if 'agent-report' not in permissions(user):
                return jsonify(error='Acceso denegado'),403
            scope, args = ' AND t.id=?', (uid,)
        elif role=='data_agent':
            team = user['team_creator_id']
            if ('agent-report' not in permissions(user) or
                    access_policy.LEAD not in access_policy.grants(db,uid)):
                return jsonify(error='Acceso denegado'),403
            ids = sorted(access_policy.lead_members(db,uid,team))
            if not ids:
                return jsonify(rows=[],limit=LIMIT)
            scope = ' AND t.id=? AND m.id IN ('+','.join('?' for _ in ids)+')'
            args = (team,*ids)
        elif role!='admin':
            return jsonify(error='Acceso denegado'),403

        now = now_ms()
        rows = [dict(r) for r in db.execute("""SELECT m.id,m.username,t.id AS team,t.username AS team_name,
            w.phase,w.since_ms,w.last_ms,w.kind FROM users m
            JOIN users t ON t.id=m.team_creator_id AND t.role='team_admin'
            LEFT JOIN work_watch w ON w.uid=m.id AND w.team=t.id
            WHERE t.is_active=1 AND t.deleted_at IS NULL AND m.role='team_member'
            AND m.is_active=1 AND m.deleted_at IS NULL""" + scope, args).fetchall()]
        active = {r['id']:r for r in rows if r['phase']=='working'}
        calls(db,active,routes,now,parse_time)
        phones = business_policy.voice_bindings(db) if active else {}
        for r in rows:
            r['phase'] = r['phase'] or 'off'
            r['idle'] = max(0,(now-r['last_ms'])//1000) if r['phase']=='working' else 0
            r['alert'] = r['idle'] >= LIMIT
            r['pending_phone'] = r['alert'] and bool(phones.get(r['id']))
        rows.sort(key=lambda r:(-r['idle'],r['team_name'],r['username']))
        return jsonify(rows=rows,limit=LIMIT)
