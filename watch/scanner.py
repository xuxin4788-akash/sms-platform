"""Background scan and statistics. Not imported by the shift gate."""
import time
from datetime import datetime, timezone
from pathlib import Path
import business_policy
import infinity_archive
from . import core
from .core import (REMINDER_MS, WARNING_MS, VERIFY_MS, LUNCH_MS, shift_window,
                   epoch, enabled, latest, cache_dir)
from .events import audiences, emit

def inactivity_level(elapsed, covered):
    # A delayed scan sends only the highest verified level, never a burst of two.
    for threshold, kind in ((WARNING_MS,'idle_warning'),(REMINDER_MS,'idle_notice')):
        if elapsed >= threshold + VERIFY_MS and covered >= threshold:
            return kind


def calls(db, active, routes, now, parse_time):
    # Read only the authorized, current shift and immutable call-time owner.
    if not active:
        return {}
    day, _, _ = shift_window(now)
    earliest = min(r['since_ms'] for r in active.values())
    start = datetime.fromtimestamp(earliest/1000, timezone.utc).replace(tzinfo=None)
    cdr_start = datetime.fromtimestamp(max(day, earliest - core.HOUR)/1000, timezone.utc).replace(tzinfo=None)
    until = datetime.fromtimestamp(now/1000, timezone.utc).replace(tzinfo=None)
    marks = ','.join('?' for _ in active)
    # Live calls placed through this application take priority while answered.
    for call in db.execute(f"""SELECT created_by,initiated_at,status,finished_at FROM voice_records
            WHERE initiated_at>=? AND initiated_at<=? AND created_by IN ({marks}) AND provider='infin8linx'
            AND status<>'failed' AND (status='answered' OR finished_at IS NOT NULL)""",
            (infinity_archive.stamp(start),infinity_archive.stamp(until),*active)).fetchall():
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
    coverage = {}
    for cfg in routes():
        span = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=? AND country=?',
                          (infinity_archive.source(cfg),cfg['country'])).fetchone()
        if span and span['first_start'] and span['through_utc']:
            coverage[cfg['country'].lower()] = (epoch(span['first_start']),epoch(span['through_utc']))
        args = (infinity_archive.source(cfg),cfg['country'],infinity_archive.stamp(cdr_start),infinity_archive.stamp(until),*active)
        rows = db.execute(f"""SELECT c.account_id,c.team_id,c.started_at,c.seconds,c.answered,{endfield} AS ended
            FROM infinity_cdr c JOIN infinity_progress p ON p.source=c.source AND p.country=c.country
            WHERE c.source=? AND c.country=? AND c.started_at>=? AND c.started_at<=? AND c.started_at>=p.first_start
            AND c.started_at<p.through_utc AND c.binding='matched' AND c.account_id IN ({marks})
            AND TRIM(CAST({direction} AS TEXT))='2'""", args).fetchall()
        for call in rows:
            r = active[call['account_id']]
            if call['team_id'] != r['team']:
                continue
            at = epoch(call['started_at'])
            end = at + (call['seconds']*1000 if call['answered'] else 0)
            actual = parse_time(call['ended'])
            if actual and at <= epoch(actual) <= now:
                end = epoch(actual)
            if end < r['since_ms']:
                continue
            if r['last_ms'] < end <= now:
                r.update(last_ms=end, kind='infinity')


    return coverage


def scan(db,routes,parse_time, *, read_calls=calls):
    """Scheduled job independent of browsers. Recheck the shift after taking row locks."""
    now = core.clock()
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
    spans = read_calls(db,due,routes,now,parse_time)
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
        if core.clock() >= end:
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
        if phone or (old['extnumber'] or '').strip():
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
    start,end,now = epoch(lo),epoch(hi),core.clock()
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


def serve(app, get_db, routes, parse_time, *, is_busy=busy, tick=scan, enforce=None):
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
                if enforce:
                    enforce(db)
                db.execute("SET LOCAL statement_timeout='45s'")
                db.execute("SET LOCAL lock_timeout='5s'")
                # Never defer the initial scan or more than two consecutive ticks.
                if deferred is not None and deferred < 2 and is_busy(db):
                    deferred += 1
                    if deferred == 1:
                        print('work-watch: database busy, yielding to business requests',flush=True)
                else:
                    db.execute("SET LOCAL max_parallel_workers_per_gather=0")
                    tick(db,routes,parse_time)
                    Path('/tmp/work-scan.ok').touch()
                    deferred = 0
            time.sleep(max(1,15-(time.monotonic()-start)))
