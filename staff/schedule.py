"""Weekly schedules. Serialize edits and releases on the same team and lead locks."""

import logging
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

from flask import g, jsonify, request

from access_policy import lead_members
from auth.session import actor_lock_ids, verify_actor
from core.time_utils import VE_TZ
from database.locks import lock_users
from . import handover as h
from .directory import teams, leaders
from watch.activity import enabled
from .duty import SCHEDULE_ENFORCE_FROM, status_for, cancel_pending
from .risk import StaffError


def effective_status(db, profile_row, work_date_ve):
    p = profile_row
    row = db.execute(
        """SELECT status FROM staff_duty_schedules
        WHERE team_id=? AND profile_id=? AND work_date_ve=?""",
        (p['team_id'], p['id'], work_date_ve),
    ).fetchone()
    return status_for(p['confirmed_at'], work_date_ve, row['status'] if row else None)


def calendar(now, week=None):
    today = h.local(now).date()
    monday = today - timedelta(days=today.weekday())
    transition = today.isoformat() < SCHEDULE_ENFORCE_FROM
    try:
        start = date.fromisoformat(week) if week else monday
    except (ValueError, TypeError):
        raise StaffError() from None
    if start.weekday() or not 2 <= start.year <= 9998:
        raise StaffError()
    offset = (start - monday).days
    direct = transition and offset in (0, 7) or offset == 7 and today.weekday() >= 4
    return dict(
        today=today.isoformat(),
        week=start.isoformat(),
        transition=transition,
        direct=direct,
        dates=[(start + timedelta(days=i)).isoformat() for i in range(7)],
    )


def save(db, team, pid, day, status, now):
    if status in ('off', 'absent') and day >= SCHEDULE_ENFORCE_FROM and day == h.boundary(now)[0]:
        if db.execute('SELECT 1 FROM staff_bindings WHERE profile_id=? AND ended_at IS NULL', (pid,)).fetchone():
            raise StaffError(409, 'Desvincule las cuentas primero / 请先解除当前工作账号绑定')
    db.execute(
        """INSERT INTO staff_duty_schedules
        (team_id,profile_id,work_date_ve,status,updated_by,updated_at) VALUES (?,?,?,?,?,?)
        ON CONFLICT(team_id,profile_id,work_date_ve) DO UPDATE SET
        status=excluded.status,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
        (team, pid, day, status, g.user['id'], now),
    )


ACTIVE = "stage='confirmed' AND enabled=1 AND resigned_at IS NULL"


def attendance(db, team, lead, dates, now, monitored, permitted=None):
    """Index accounts and their activity by profile and VE date, never by account-day alone."""
    today = h.local(now).date()
    days = [date.fromisoformat(d) for d in dates if d <= today.isoformat()]
    bounds = [
        datetime.combine(day, time.min, VE_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        for day in days + [days[-1] + timedelta(days=1)]
    ]
    scope = ' AND p.lead_id=?' if lead else ''
    bindings = db.execute(
        f"""SELECT b.id,b.slot,b.profile_id,b.account_id,u.username,b.started_at,b.ended_at,b.end_reason
        FROM staff_profiles p JOIN staff_bindings b ON b.profile_id=p.id
        JOIN users u ON u.id=b.account_id AND u.team_creator_id=p.team_id AND u.role='team_member'
        WHERE p.team_id=? AND p.stage='confirmed' AND p.enabled=1 AND p.resigned_at IS NULL{scope}
        AND (p.confirmed_at IS NULL OR b.started_at>=p.confirmed_at)
        AND b.started_at<? AND b.started_at<=?
        AND (b.ended_at IS NULL OR (b.ended_at>? AND b.ended_at>b.started_at))""",
        (team, *((lead,) if lead else ()), bounds[-1], now, bounds[0]),
    ).fetchall()
    marks = defaultdict(list)
    if monitored:
        epoch = datetime(1970, 1, 1)
        ms = timedelta(milliseconds=1)
        lo = (bounds[0] - epoch) // ms
        hi = min((bounds[-1] - epoch) // ms - 1, (now - epoch) // ms)
        rows = db.execute(
            """SELECT uid,at_ms FROM work_activity_mark WHERE team=? AND at_ms BETWEEN ? AND ?
            UNION ALL SELECT uid,since_ms FROM work_watch
            WHERE team=? AND phase IN ('working','break') AND since_ms BETWEEN ? AND ?""",
            (team, lo, hi, team, lo, hi),
        ).fetchall()
        for row in rows:
            marks[row['uid']].append(epoch + row['at_ms'] * ms)
        for times in marks.values():
            times.sort()

    if permitted is not None:
        permitted = {b['id'] for b in bindings if b['account_id'] in permitted}
    intervals, worked = defaultdict(list), set()
    for b in bindings:
        start = datetime.fromisoformat(str(b['started_at']))
        end = datetime.fromisoformat(str(b['ended_at'])) if b['ended_at'] else None
        times = marks.get(b['account_id'], ())
        for i, day in enumerate(days):
            left = max(start, bounds[i])
            right = min(end, bounds[i+1]) if end else bounds[i+1]
            if left >= right:
                continue
            pos = bisect_left(times, left)
            hit = pos < len(times) and times[pos] < right
            # A release can exclude only its own VE day, never an earlier shift.
            ended_day = end is not None and end < bounds[i + 1]
            if ended_day and not hit:
                reason = b['end_reason']
                if (
                    day == today
                    or reason in ('schedule_off_unbind', 'schedule_absent_unbind', 'schedule_missing_unbind')
                    or (reason == 'morning_unbind' and end <= bounds[i] + timedelta(hours=9, minutes=30))
                    or (not monitored and reason == 'no_checkin_unbind')
                ):
                    continue
            key = (b['profile_id'], i)
            intervals[key].append((start, b['slot'], b['id'], b['username'], left, right))
            if hit or not monitored:
                worked.add(key)
    # Attendance covers the whole day. Display only the last coexisting accounts.
    accounts = {}
    for key, spans in intervals.items():
        _, _, anchor_id, _, at, _ = max(spans)
        visible = sorted((start, slot, name, bid) for start, slot, bid, name, left, right in spans
                         if bid == anchor_id or left <= at < right)
        accounts[key] = list(dict.fromkeys(name for _, _, name, bid in visible
                                          if permitted is None or bid in permitted))
    return accounts, worked


def matrix(db, team, lead, info, now=None):
    args = (team, lead) if lead else (team,)
    scope = ' AND p.lead_id=?' if lead else ''
    people = db.execute(
        f"""SELECT p.id,p.number,p.full_name,p.confirmed_at,p.lead_id
        FROM staff_profiles p WHERE p.team_id=? AND {ACTIVE}{scope} ORDER BY p.number""",
        args,
    ).fetchall()
    dates = info['dates']
    now = now or h.clock()
    today, cutoff = h.boundary(now)
    monitored = h.monitored(db, team)
    after_cutoff = now >= cutoff
    permitted = lead_members(db, lead, team) if lead else None
    active, pending = Counter(), set()
    if today in dates:
        rows = db.execute("""SELECT b.profile_id,b.account_id,0 AS pending FROM staff_bindings b
            JOIN staff_profiles p ON p.id=b.profile_id WHERE p.team_id=? AND b.ended_at IS NULL
            UNION ALL SELECT profile_id,account_id,1 FROM staff_bind_requests
            WHERE team_id=? AND decision IS NULL AND expires_at>?""" + (' AND requested_by=?' if lead else ''),
            (team, team, now, *((lead,) if lead else ()))).fetchall()
        for row in rows:
            if permitted is not None and row['account_id'] not in permitted:
                continue
            if row['pending']:
                pending.add(row['profile_id'])
            else:
                active[row['profile_id']] += 1
    accounts, worked = {}, set()
    if people and dates[0] <= today:
        accounts, worked = attendance(db, team, lead, dates, now, monitored, permitted)
    absent_counts = [0] * 7
    previous = [(date.fromisoformat(d) - timedelta(days=7)).isoformat() for d in dates]
    entries = db.execute(
        f"""SELECT s.profile_id,s.work_date_ve,s.status FROM staff_duty_schedules s
        JOIN staff_profiles p ON p.id=s.profile_id AND p.team_id=s.team_id
        WHERE p.team_id=?{scope} AND s.work_date_ve BETWEEN ? AND ?""",
        (*args, previous[0], dates[-1]),
    ).fetchall()
    explicit = {(r['profile_id'], r['work_date_ve']): r['status'] for r in entries}
    filled, totals, counts = Counter(), Counter(), Counter()
    result = []
    for person in people:
        p = dict(person)
        confirmed = p.pop('confirmed_at')
        cells = [status_for(confirmed, day, explicit.get((p['id'], day))) for day in previous + dates]
        p.update(previous=cells[:7], statuses=cells[7:])
        p['days'] = [None] * 7
        for i, day in enumerate(dates):
            if day <= today and p['statuses'][i] == 'absent':
                absent_counts[i] += 1
                p['days'][i] = dict(state='absent', accounts=[], reason='scheduled')
            if day > today or p['statuses'][i] != 'duty':
                continue
            key = (p['id'], i)
            names = accounts.get(key, [])
            reason = ''
            if key in worked:
                state = 'worked'
            elif names and monitored and day == today and not after_cutoff:
                state = 'bound'
            else:
                state = 'absent'
                reason = 'no_checkin' if names else 'unbound'
                absent_counts[i] += 1
            p['days'][i] = dict(state=state, accounts=names, reason=reason)
        if today in dates:
            i = dates.index(today)
            p['days'][i] = dict(p['days'][i] or {}, active_count=active[p['id']], pending_bind=p['id'] in pending)
        result.append(p)
        totals[p['lead_id']] += 7
        filled[p['lead_id']] += sum(bool(v) for v in cells[7:])
        counts.update(d for d, v in zip(dates, cells[7:]) if v == 'duty')
    progress = (
        [] if lead else [dict(l, filled=filled[l['id']], total=totals[l['id']]) for l in leaders(db, team)]
    )
    requests = db.execute(
        """SELECT r.id,r.profile_id,r.work_date_ve,r.previous_status,r.requested_status,
        r.reason,r.status,r.review_note,p.number,l.username FROM staff_duty_change_requests r
        JOIN staff_profiles p ON p.id=r.profile_id AND r.team_id=p.team_id
        JOIN users l ON l.id=r.lead_id WHERE r.team_id=? AND """
        + (
            "r.requested_by=? AND p.lead_id=r.lead_id AND (r.status='pending' OR r.work_date_ve BETWEEN ? AND ?)"
            if lead
            else "r.status='pending'"
        )
        + " ORDER BY r.requested_at DESC",
        (*args, dates[0], dates[-1]) if lead else args,
    ).fetchall()
    return jsonify(
        **info,
        team_id=team,
        monitored=monitored,
        after_cutoff=after_cutoff,
        absent_counts=absent_counts,
        people=result,
        progress=progress,
        counts=[counts[d] for d in dates],
        requests=[dict(r) for r in requests],
    )


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise StaffError()
    return data


def note(value, required=False):
    if not isinstance(value, str) or '\x00' in value or not int(required) <= len(value.strip()) <= 500:
        raise StaffError()
    return value.strip()


def install(app, get_db, login_required, permissions):
    def authorize(db, team, lead=None, *, write=False):
        u = g.user
        if (
            u['role'] not in ('admin', 'team_admin', 'data_agent')
            or type(team) != int
            or not 0 < team < 2**31
        ):
            raise StaffError(403)
        if write:
            lock_users(db, *actor_lock_ids(u), team, lead)
            fresh = verify_actor(db, u)
            if not fresh:
                raise StaffError(403)
            u = dict(fresh)
        if team not in {t['id'] for t in teams(db, u, permissions)}:
            raise StaffError(403)

    @app.get('/api/staff/schedule')
    @login_required
    def schedule_view():
        db, u = get_db(), g.user
        lead = u['role'] == 'data_agent'
        default = u['team_creator_id'] if lead else u['id']
        team = request.args.get('team_id', type=int) if 'team_id' in request.args else default
        authorize(db, team)
        now = h.clock()
        week = request.args.get('week')
        if week == 'next':
            week = (date.fromisoformat(calendar(now)['week']) + timedelta(days=7)).isoformat()
        return matrix(db, team, u['id'] if lead else None, calendar(now, week), now)

    @app.put('/api/staff/schedule')
    @app.post('/api/staff/schedule/requests')
    @login_required
    def schedule_submit():
        db, u = get_db(), g.user
        manager = u['role'] in ('admin', 'team_admin')
        if u['role'] != 'data_agent' and not (manager and request.method == 'PUT'):
            raise StaffError(403)
        data = body()
        team, uid = data.get('team_id', u['id'] if manager else u['team_creator_id']), u['id']
        direct = request.method == 'PUT'
        items = data.get('items')
        if not isinstance(items, list) or not 1 <= len(items) <= 7000:
            raise StaffError()
        reason = '' if direct else note(data.get('reason'), True)
        authorize(db, team, uid, write=True)
        now = h.clock()
        scope = '' if manager else ' AND lead_id=?'
        people = {
            r['id']: r
            for r in db.execute(
                f"""SELECT id,team_id,confirmed_at FROM staff_profiles
            WHERE team_id=?{scope} AND {ACTIVE}""",
                (team,) if manager else (team, uid),
            ).fetchall()
        }
        pending = {
            (r['profile_id'], r['work_date_ve'])
            for r in db.execute(
                "SELECT profile_id,work_date_ve FROM staff_duty_change_requests WHERE team_id=? AND status='pending'",
                (team,),
            ).fetchall()
        }
        current = calendar(now)
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                raise StaffError()
            pid, day, status = (item.get(k) for k in ('profile_id', 'work_date_ve', 'status'))
            if not isinstance(pid, str) or pid not in people:
                raise StaffError(403)
            try:
                d = date.fromisoformat(day)
            except (ValueError, TypeError):
                raise StaffError() from None
            if day != d.isoformat() or status not in ('duty', 'off', 'absent') or (pid, day) in seen:
                raise StaffError()
            seen.add((pid, day))
            if manager and day < current['today']:
                raise StaffError(409, 'Fecha pasada / 不可修改历史排班')
            if not manager and calendar(now, (d - timedelta(days=d.weekday())).isoformat())['direct'] != direct:
                raise StaffError(409, 'Horario bloqueado o ventana modificada / 排班窗口已变化，请刷新')
            if not direct and not current['today'] <= day <= current['dates'][-1]:
                raise StaffError(409, 'Solo desde hoy hasta el domingo / 仅可申请今天至本周日的排班')
            if manager and (pid, day) in pending:
                db.execute("""UPDATE staff_duty_change_requests SET status='canceled',reviewed_by=?,
                    reviewed_at=?,review_note=? WHERE team_id=? AND profile_id=? AND work_date_ve=? AND status='pending'""",
                    (uid, now, 'Ajustado directamente por administración / 管理员已直接调整', team, pid, day))
            elif (pid, day) in pending:
                raise StaffError(409, 'Solicitud pendiente / 已有待审申请')
            if direct:
                save(db, team, pid, day, status, now)
            else:
                previous = effective_status(db, people[pid], day)
                if previous == status:
                    raise StaffError(409, 'Sin cambios / 排班未变化')
                db.execute(
                    """INSERT INTO staff_duty_change_requests
                    (id,team_id,profile_id,lead_id,work_date_ve,previous_status,requested_status,
                     reason,requested_by,requested_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (uuid4().hex, team, pid, uid, day, previous, status, reason, uid, now),
                )
        db.commit()
        return jsonify(ok=True)

    @app.post('/api/staff/schedule/requests/<rid>/cancel')
    @login_required
    def schedule_cancel(rid):
        return decide(rid, cancel=True)

    @app.post('/api/staff/schedule/requests/<rid>/review')
    @login_required
    def schedule_review(rid):
        return decide(rid, cancel=False)

    def decide(rid, *, cancel):
        db, u = get_db(), g.user
        if cancel != (u['role'] == 'data_agent'):
            raise StaffError(403)
        sql = 'SELECT * FROM staff_duty_change_requests WHERE id=?'
        old = db.execute(sql, (rid,)).fetchone()
        if not old or (cancel and old['requested_by'] != u['id']):
            raise StaffError(403)
        team = old['team_id']
        authorize(db, team, old['lead_id'], write=True)
        r = db.execute(sql + (' FOR UPDATE' if db.db_type == 'postgres' else ''), (rid,)).fetchone()
        if not r or r['status'] != 'pending' or r['lead_id'] != old['lead_id'] or r['team_id'] != team:
            raise StaffError(409)
        data = {} if cancel else body()
        status = (
            'canceled'
            if cancel
            else {'approve': 'approved', 'reject': 'rejected'}.get(str(data.get('action')))
        )
        if not status:
            raise StaffError()
        now = h.clock()
        if status == 'approved':
            p = db.execute(
                f"""SELECT id,team_id,confirmed_at FROM staff_profiles
                WHERE id=? AND team_id=? AND lead_id=? AND {ACTIVE}""",
                (r['profile_id'], team, r['lead_id']),
            ).fetchone()
            if not p or effective_status(db, p, r['work_date_ve']) != r['previous_status']:
                raise StaffError(409)
            today = h.boundary(now)[0]
            if r['work_date_ve'] < today:
                raise StaffError(409, 'Fecha pasada / 不能批准已过期的排班')
            save(db, team, p['id'], r['work_date_ve'], r['requested_status'], now)
        db.execute(
            """UPDATE staff_duty_change_requests SET status=?,reviewed_by=?,reviewed_at=?,
            review_note=? WHERE id=?""",
            (status, u['id'], now, note(data.get('review_note', '')), rid),
        )
        db.commit()
        return jsonify(ok=True)


_BINDINGS = """SELECT b.id,b.profile_id,b.account_id,b.started_at,p.team_id,p.lead_id,
    p.confirmed_at,s.status FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
    JOIN users m ON m.id=b.account_id AND m.team_creator_id=p.team_id AND m.role='team_member'
    AND m.is_active=1 AND m.deleted_at IS NULL
    LEFT JOIN staff_duty_schedules s ON s.profile_id=p.id AND s.team_id=p.team_id AND s.work_date_ve=?
    WHERE b.ended_at IS NULL AND p.stage='confirmed' AND p.enabled=1 AND p.resigned_at IS NULL"""


def _release_reason(row, day, cutoff, now, monitored, hits):
    status = status_for(row['confirmed_at'], day, row['status'])
    if status != 'duty':
        return 'schedule_' + (status or 'missing')
    if (
        now >= cutoff
        and row['team_id'] in monitored
        and datetime.fromisoformat(str(row['started_at'])) < cutoff
        and hits.get(row['id']) is None
    ):
        return 'auto_0940'
    return None


def _timeouts(db):
    if db.db_type == 'postgres':
        db.execute("SET LOCAL statement_timeout='15s'")
        db.execute("SET LOCAL lock_timeout='5s'")


def enforce_daily(db, now=None):
    """Worker-only. One short transaction per binding. Busy accounts retry next tick."""
    now = now or h.clock()
    day, morning = h.boundary(now)
    if day < SCHEDULE_ENFORCE_FROM:
        return 0
    cutoff = morning + timedelta(minutes=10)
    _timeouts(db)
    rows = db.execute(_BINDINGS, (day,)).fetchall()
    watched = set()
    if rows and now >= cutoff:
        # Batch-read live policies. Revalidate each candidate after locking.
        settings = db.execute(
            """SELECT b.uid,b.settings FROM business_access b JOIN users u ON u.id=b.uid
            WHERE b.team_id=b.uid AND u.role='team_admin' AND u.is_active=1 AND u.deleted_at IS NULL"""
        ).fetchall()
        watched = {r['uid'] for r in settings if enabled(r['settings'])} & {r['team_id'] for r in rows}
    hits = h.binding_first_marks(db, [r for r in rows if r['team_id'] in watched], cutoff)
    db.rollback()
    total = 0
    for old in rows:
        if not _release_reason(old, day, cutoff, now, watched, hits):
            continue
        team, account = old['team_id'], old['account_id']
        ids = sorted({team, account, old['lead_id']} - {None})
        prepared = h.credentials(1)
        try:
            _timeouts(db)
            suffix = ''
            if db.db_type == 'postgres':
                locked = db.execute(
                    'SELECT id FROM users WHERE id=ANY(?) ORDER BY id FOR UPDATE SKIP LOCKED', (ids,)
                ).fetchall()
                if len(locked) != len(ids):
                    continue
                suffix = ' FOR UPDATE OF b,p SKIP LOCKED'
            else:
                lock_users(db, *ids)
            row = db.execute(_BINDINGS + ' AND b.id=?' + suffix, (day, old['id'])).fetchone()
            if not row or any(row[k] != old[k] for k in ('account_id', 'profile_id', 'team_id', 'lead_id')):
                continue
            live = now >= cutoff and h.monitored(db, team)
            reason = _release_reason(
                row,
                day,
                cutoff,
                now,
                [team] if live else [],
                h.binding_first_marks(db, [row], cutoff) if live else {},
            )
            if not reason:
                continue
            absent = reason == 'auto_0940'
            h.end_rows(db, [row['id']], None, 'no_checkin_unbind' if absent else reason + '_unbind', now)
            h.rotate(
                db,
                [row],
                None,
                'no_checkin_unbind' if absent else 'schedule_unbind',
                now,
                prepared,
                {},
                reason,
            )
            db.commit()
            total += 1
        except StaffError:
            logging.getLogger(__name__).warning('Concurrent schedule release skipped: %s', old['id'])
        finally:
            db.rollback()
    return total
