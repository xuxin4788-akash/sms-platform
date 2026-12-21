"""Current shifts, connection status and scoped incidents. No customer content."""
import json
import os
import tempfile
import time
import logging
from datetime import datetime, timezone
from pathlib import Path

from flask import g, jsonify, request

from .events import emit, INBOX_ROLE
from database.locks import lock_users
import business_policy

TRANSITIONS = {'off': ('working',), 'break': ('working',), 'working': ('lunch',)}
LUNCH_MS = 70 * 60 * 1000
VERIFY_MS = 180000
REMINDER_MS = 180000
WARNING_MS = 600000


def init(db):
    sql = Path(__file__).resolve().parents[1].joinpath('deploy').joinpath('work-watch.sql').read_text()
    for stmt in sql.split(';'):
        if stmt.strip().startswith(('CREATE TABLE','CREATE INDEX')):
            db.execute(stmt)
    db.commit()


def now_ms():
    return time.time_ns() // 1000000


# The compatibility entry point supplies its replaceable clock.
clock = now_ms
logger = logging.getLogger(__name__)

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
    g.watch_now = clock()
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
    """Keep observation failures inside the caller's business transaction."""
    saved = False
    try:
        user = getattr(g, 'user', None)
        if not user or user['role'] != 'team_member' or not getattr(g, 'watch_enabled', False):
            return
        at = clock()
        start, end, _ = shift_window(at)
        if at >= end or (getattr(g, 'watch_start', None) or 0) < start:
            return
        # SQLite RELEASE would commit an outermost savepoint. Leave ownership
        # of COMMIT to the caller, just as an ordinary UPDATE would.
        if db.db_type == 'sqlite' and not db.conn.in_transaction:
            db.execute('BEGIN')
        # psycopg2 starts a transaction implicitly. Never issue a standalone
        # SAVEPOINT on an idle autocommit connection.
        if db.db_type == 'postgres' and db.conn.autocommit and not db.conn.get_transaction_status():
            logger.warning('Skipping watch touch on idle autocommit connection')
            return
        db.execute('SAVEPOINT watch_touch')
        saved = True
        changed = db.execute("""UPDATE work_watch SET last_ms=?,kind=? WHERE uid=? AND team=?
            AND phase='working' AND last_ms<?""",
            (at, kind, user['id'], user['team_creator_id'], at))
        if changed.rowcount:
            record_mark(db, [user['id']], at, kind)
        db.execute('RELEASE SAVEPOINT watch_touch')
    except Exception as error:
        if saved:
            try:
                db.execute('ROLLBACK TO SAVEPOINT watch_touch')
                db.execute('RELEASE SAVEPOINT watch_touch')
            except Exception as recovery:
                logger.error('Watch savepoint recovery failed (%s)', type(recovery).__name__)
        logger.warning('Watch touch skipped (%s)', type(error).__name__)


def shift(db, user, target):
    uid, team = user['id'], user['team_creator_id']
    lock_users(db, uid, team)
    if not current(db, user):
        return jsonify(error='Sesión expirada'),401
    if business_policy.load(db,team).get('work_watch') is not True:
        return jsonify(error='Control desactivado',watch_disabled=True),403
    row = db.execute('SELECT phase,kind,since_ms FROM work_watch WHERE uid=? AND team=?', (uid,team)).fetchone()
    now = clock()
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
        db.execute("""UPDATE work_event SET recovered=? WHERE uid=? AND team=?
            AND anchor>=? AND kind IN ('lost','logout') AND recovered IS NULL""",(now,uid,team,day))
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
    db.execute("""UPDATE work_event SET recovered=? WHERE uid=? AND team=?
        AND anchor>=? AND kind IN ('lost','logout') AND recovered IS NULL""",(now,uid,team,day))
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


def current(db, user):
    from flask import session
    return db.execute("""SELECT id FROM users WHERE id=? AND team_creator_id=? AND role='team_member'
        AND session_token=? AND is_active=1 AND deleted_at IS NULL""",
        (user['id'],user['team_creator_id'],session.get('session_token'))).fetchone()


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
                AND anchor>=? AND kind IN ('lost','logout') AND recovered IS NULL""",(now,uid,team,day))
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
    now = clock()
    day, end, _ = shift_window(now)
    marks = ','.join('?' for _ in ids)
    record_mark(db,ids,now,'stop')
    db.execute(f"UPDATE work_watch SET phase='off' WHERE uid IN ({marks}) AND phase<>'off'",tuple(ids))
    db.execute(f"""UPDATE work_event SET recovered=? WHERE uid IN ({marks}) AND anchor>=?
        AND recovered IS NULL AND kind IN ('lost','logout')""",(min(now,end),*ids,day))
