"""Formal work-account handovers. Callers own the transaction and user locks."""

from datetime import datetime, time, timedelta, timezone
import logging
import secrets
from uuid import uuid4

from auth.passwords import hash_batch
from core.time_utils import VE_TZ
from watch.activity import enabled, stop_at
from .risk import StaffError
from .duty import status_for, SCHEDULE_ENFORCE_FROM


def clock():
    return datetime.utcnow()


def local(stamp):
    return stamp.replace(tzinfo=timezone.utc).astimezone(VE_TZ)


def request_cutoff(now):
    stamp = local(now)
    start = stamp.replace(hour=2, minute=0, second=0, microsecond=0)
    if stamp < start:
        start -= timedelta(days=1)
    return start.astimezone(timezone.utc).replace(tzinfo=None)


def expire_unbind_requests(db, now=None, *, team=None):
    """Close stale requests only. Callers own the transaction."""
    now = now or clock()
    where = "q.decision IS NULL AND q.requested_at < ?"
    args = [request_cutoff(now)]
    if team is not None:
        where += """ AND EXISTS (SELECT 1 FROM staff_bindings b
            JOIN staff_profiles p ON p.id=b.profile_id
            WHERE b.id=q.binding_id AND p.team_id=?)"""
        args.append(team)
    source = f"FROM staff_requests q WHERE {where}"
    if not db.execute(f"SELECT EXISTS (SELECT 1 {source}) AS stale", args).fetchone()['stale']:
        return 0
    if db.db_type == 'postgres':
        rows = db.execute(
            f"SELECT q.id {source} ORDER BY q.id FOR UPDATE OF q SKIP LOCKED", args
        ).fetchall()
        if not rows:
            return 0
        where = "q.id = ANY(?) AND q.decision IS NULL"
        args = [[r['id'] for r in rows]]
    return db.execute(
        f"""UPDATE staff_requests AS q SET decision='closed', decided_by=NULL, decided_at=?
        WHERE {where}""", (now, *args)
    ).rowcount


BIND_REQUEST_TTL = timedelta(minutes=10)


def expire_bind_requests(db, now=None, *, team=None, profile_id=None, account_id=None, request_id=None):
    now = now or clock()
    where = "q.decision IS NULL AND q.expires_at<=?"
    args = [now]
    for column, value in (('team_id', team), ('profile_id', profile_id),
                          ('account_id', account_id), ('id', request_id)):
        if value is not None:
            where += f" AND q.{column}=?"
            args.append(value)
    query = f"SELECT q.id FROM staff_bind_requests q WHERE {where}"
    # Keep idle watch ticks and directory reads free of UPDATE locks.
    if not db.execute(f"SELECT EXISTS ({query}) AS expired", args).fetchone()['expired']:
        return 0
    if db.db_type == 'postgres':
        query += " ORDER BY q.id FOR UPDATE OF q SKIP LOCKED"
    return db.execute(f"""UPDATE staff_bind_requests SET decision='expired',decided_by=NULL,decided_at=?
        WHERE decision IS NULL AND id IN ({query})""", (now, *args)).rowcount


def cancel_bind_requests(db, now, *, profile_id=None, account_id=None, actor_id=None):
    if profile_id is None and account_id is None:
        raise ValueError('Missing binding scope')
    return db.execute("""UPDATE staff_bind_requests SET decision='canceled',decided_by=?,decided_at=?
        WHERE decision IS NULL AND (profile_id=? OR account_id=?)""",
        (actor_id, now, profile_id, account_id)).rowcount


def scan_expired_requests(db):
    try:
        if db.db_type == 'postgres':
            db.execute("SET LOCAL statement_timeout='3s'")
            db.execute("SET LOCAL lock_timeout='250ms'")
        now = clock()
        changed = expire_unbind_requests(db, now)
        changed += expire_bind_requests(db, now)
        if changed:
            db.commit()
    except Exception:
        logging.getLogger(__name__).warning("Binding request expiry deferred")
    finally:
        db.rollback()


def boundary(now):
    day = local(now).date()
    cutoff = datetime.combine(day, time(9, 30), VE_TZ).astimezone(timezone.utc)
    return day.isoformat(), cutoff.replace(tzinfo=None)


def _utc_ms(stamp):
    return (stamp - datetime(1970, 1, 1)) // timedelta(milliseconds=1)


def binding_first_marks(db, bindings, now):
    """First mark per binding, inclusive through the supplied UTC snapshot."""
    midnight = local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    lo = _utc_ms(midnight.astimezone(timezone.utc).replace(tzinfo=None))
    hi = _utc_ms(now)
    hits = {b['id']: None for b in bindings}
    # Keep five parameters per interval below SQLite's legacy 999-variable limit.
    for offset in range(0, len(bindings), 190):
        params = []
        for b in bindings[offset:offset + 190]:
            start = _utc_ms(datetime.fromisoformat(str(b['started_at'])))
            end = b['ended_at'] if 'ended_at' in b.keys() else None
            until = min(hi, _utc_ms(datetime.fromisoformat(str(end)))) if end else hi
            params.extend((b['id'], b['team_id'], b['account_id'], max(lo, start), until))
        values = ','.join(['(?,?,?,?,?)'] * (len(params) // 5))
        rows = db.execute(
            f"""WITH spans(bid,team,uid,lo,hi) AS (VALUES {values})
            SELECT bid,min(at_ms) AS first_ms FROM (
                SELECT s.bid,w.since_ms AS at_ms FROM spans s JOIN work_watch w
                  ON w.team=s.team AND w.uid=s.uid AND w.since_ms BETWEEN s.lo AND s.hi
                WHERE w.phase IN ('working','break')
                UNION ALL
                SELECT s.bid,m.at_ms FROM spans s JOIN work_activity_mark m
                  ON m.team=s.team AND m.uid=s.uid AND m.at_ms BETWEEN s.lo AND s.hi
            ) AS activity GROUP BY bid""", params
        ).fetchall()
        hits.update((r['bid'], r['first_ms']) for r in rows)
    return hits


def mark_time(ms):
    return datetime.fromtimestamp(ms / 1000, VE_TZ).strftime('%H:%M:%S')


def overdue_no_checkin(db, teams, now):
    """Read only. Caller supplies authorized team IDs. Never infer attendance from a session."""
    day, cutoff = boundary(now)
    result = dict(active=now >= cutoff, work_date_ve=day, count=0, items=[])
    if not result['active'] or not teams:
        return result
    limit = _utc_ms(cutoff)
    for start in range(0, len(teams), 400):
        scope = teams[start:start+400]
        marks = ','.join('?' for _ in scope)
        settings = db.execute(f"""SELECT uid,settings FROM business_access
            WHERE uid=team_id AND uid IN ({marks})""", tuple(scope)).fetchall()
        watched = [r['uid'] for r in settings if enabled(r['settings'])]
        if not watched:
            continue
        marks = ','.join('?' for _ in watched)
        rows = db.execute(f"""SELECT b.id,b.started_at,b.account_id,b.profile_id,p.team_id,
            coalesce(nullif(trim(t.full_name),''),t.username) AS team_name,
            coalesce(nullif(trim(l.full_name),''),l.username) AS lead_name,
            u.username,p.number AS employee_number,p.full_name,p.confirmed_at,s.status
            FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
            JOIN users u ON u.id=b.account_id AND u.team_creator_id=p.team_id
            LEFT JOIN staff_duty_schedules s ON s.profile_id=p.id AND s.team_id=p.team_id AND s.work_date_ve=?
            JOIN users t ON t.id=p.team_id LEFT JOIN users l ON l.id=p.lead_id
            WHERE p.team_id IN ({marks}) AND p.stage='confirmed' AND b.ended_at IS NULL
            AND b.started_at<? AND u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL
            ORDER BY p.team_id,p.number,b.account_id""", (day, *watched, cutoff)).fetchall()
        if not rows:
            continue
        hits = binding_first_marks(db, rows, now)
        for row in rows:
            row = dict(row)
            status = status_for(row.pop('confirmed_at'),day,row.pop('status'))
            if day>=SCHEDULE_ENFORCE_FROM and status!='duty':
                continue
            row['binding_id'] = row.pop('id')
            del row['started_at']
            ms = hits.get(row['binding_id'])
            if ms is None or ms > limit:
                result['items'].append(dict(row,late_checkin_ve=mark_time(ms) if ms is not None else None))
    result['count'] = len(result['items'])
    return result


def record(db, row, actor, event, now, checked, note=''):
    assign = event == 'same_day_assign'
    db.execute(
        """INSERT INTO staff_handover_log
        (id,team_id,lead_id,work_date_ve,event_type,account_id,from_profile_id,to_profile_id,
         actor_id,checked_in,password_rotated,note,occurred_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            uuid4().hex,
            row['team_id'],
            row['lead_id'],
            boundary(now)[0],
            event,
            row['account_id'],
            None if assign else row['profile_id'],
            row['profile_id'] if assign else None,
            actor,
            int(checked),
            int(not assign),
            note,
            now,
        ),
    )


def password():
    while True:
        value = ''.join(
            secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789') for _ in range(12)
        )
        if all(any(test(c) for c in value) for test in (str.isupper, str.islower, str.isdigit)):
            return value


def credentials(count):
    values = [password() for _ in range(count)]
    return list(zip(values, hash_batch(values)))


def end_rows(db, batch, actor, reason, now):
    if not batch:
        return
    marks = ','.join('?' for _ in batch)
    db.execute(
        f"""UPDATE staff_requests SET decided_at=?,decided_by=?,decision='closed'
                   WHERE binding_id IN ({marks}) AND decision IS NULL""",
        (now, actor, *batch),
    )
    updated = db.execute(
        f"""UPDATE staff_bindings SET ended_at=?,ended_by=?,end_reason=?
                   WHERE id IN ({marks}) AND ended_at IS NULL""",
        (now, actor, reason, *batch),
    )
    if updated.rowcount != len(batch):
        raise StaffError(409, 'Actualice los datos / 绑定已变更，请刷新')


def rotate(db, rows, actor, event, now, prepared, hits, note='', *, receipt=False):
    receipts = []
    for row, (plain, digest) in zip(rows, prepared, strict=True):
        account = row['account_id']
        if (
            db.execute(
                """UPDATE users SET password_hash=?,session_token=NULL
                WHERE id=? AND team_creator_id=? AND role='team_member'""",
                (digest, account, row['team_id']),
            ).rowcount
            != 1
        ):
            raise StaffError(409)
        record(db, row, actor, event, now, hits.get(row['id']) is not None, note)
        if actor is not None and receipt:
            receipts.append(dict(account_id=account, username=row['username'], password=plain))
    stop_at(db, [r['account_id'] for r in rows], _utc_ms(now))
    return receipts


def monitored(db, team):
    row = db.execute(
        """SELECT b.settings FROM business_access b JOIN users u ON u.id=b.uid
        WHERE b.uid=? AND b.team_id=? AND u.role='team_admin' AND u.is_active=1 AND u.deleted_at IS NULL""",
        (team, team),
    ).fetchone()
    return bool(row and enabled(row['settings']))
