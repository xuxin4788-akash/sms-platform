"""Formal work-account handovers. Callers own the transaction and user locks."""

from datetime import datetime, time, timezone
import secrets
from uuid import uuid4

from auth.passwords import hash_batch
from core.time_utils import VE_TZ
from database.locks import lock_users
from watch.activity import enabled, stop_at
from .risk import StaffError


def clock():
    return datetime.utcnow()


def local(stamp):
    return stamp.replace(tzinfo=timezone.utc).astimezone(VE_TZ)


def boundary(now):
    day = local(now).date()
    cutoff = datetime.combine(day, time(9, 30), VE_TZ).astimezone(timezone.utc)
    return day.isoformat(), cutoff.replace(tzinfo=None)


def checkins(db, team, now):
    """Earliest observed sign-in or activity, inclusive through now (UTC)."""
    midnight = local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    lo, hi = int(midnight.timestamp() * 1000), int(now.replace(tzinfo=timezone.utc).timestamp() * 1000)
    rows = db.execute(
        """SELECT uid,min(at_ms) AS first_ms FROM (
        SELECT uid,since_ms AS at_ms FROM work_watch
          WHERE team=? AND phase IN ('working','break') AND since_ms BETWEEN ? AND ?
        UNION ALL SELECT uid,at_ms FROM work_activity_mark
          WHERE team=? AND at_ms BETWEEN ? AND ?
        ) AS activity GROUP BY uid""",
        (team, lo, hi, team, lo, hi),
    ).fetchall()
    return {r['uid']: datetime.fromtimestamp(r['first_ms'] / 1000, VE_TZ).strftime('%H:%M:%S') for r in rows}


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


def rotate(db, rows, actor, event, now, prepared, hits, note=''):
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
        record(db, row, actor, event, now, account in hits, note)
        if actor is not None and not note:
            receipts.append(dict(account_id=account, username=row['username'], password=plain))
    stop_at(db, [r['account_id'] for r in rows], int(now.replace(tzinfo=timezone.utc).timestamp() * 1000))
    return receipts


def monitored(db, team):
    row = db.execute(
        """SELECT b.settings FROM business_access b JOIN users u ON u.id=b.uid
        WHERE b.uid=? AND b.team_id=? AND u.role='team_admin' AND u.is_active=1 AND u.deleted_at IS NULL""",
        (team, team),
    ).fetchone()
    return bool(row and enabled(row['settings']))


def candidates(db, team, cutoff):
    return db.execute(
        """SELECT b.id,b.account_id,b.profile_id,p.team_id,p.lead_id,u.username
        FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
        JOIN users u ON u.id=b.account_id AND u.team_creator_id=p.team_id
        WHERE p.team_id=? AND p.stage='confirmed' AND b.ended_at IS NULL AND b.started_at<?
          AND u.role='team_member' ORDER BY b.account_id""",
        (team, cutoff),
    ).fetchall()


def sweep(db, now):
    """One durable team/day claim in the same transaction as all its closures."""
    day, cutoff = boundary(now)
    if now < cutoff:
        return 0
    teams = db.execute("""SELECT id FROM users WHERE role='team_admin'
        AND is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall()
    total = 0
    for team_row in teams:
        team = team_row['id']
        key = 'handover:' + day + ':' + str(team)
        if (
            not monitored(db, team)
            or db.execute('SELECT 1 FROM staff_sequences WHERE seq_key=?', (key,)).fetchone()
        ):
            continue
        original = candidates(db, team, cutoff)
        hits = checkins(db, team, cutoff)
        before = {r['id']: r['account_id'] for r in original if r['account_id'] not in hits}
        db.rollback()  # keep expensive scrypt outside the lock/transaction budget
        prepared = dict(zip(before, credentials(len(before))))
        lock_users(db, team, *before.values(), *(r['lead_id'] for r in original))
        if (
            not monitored(db, team)
            or not db.execute(
                """INSERT INTO staff_sequences(seq_key,next_val)
                VALUES (?,1) ON CONFLICT DO NOTHING""",
                (key,),
            ).rowcount
        ):
            db.rollback()
            continue
        hits = checkins(db, team, cutoff)
        rows = [
            r
            for r in candidates(db, team, cutoff)
            if before.get(r['id']) == r['account_id'] and r['account_id'] not in hits
        ]
        for start in range(0, len(rows), 400):
            end_rows(db, [r['id'] for r in rows[start : start + 400]], None, 'no_checkin_unbind', now)
        for start in range(0, len(rows), 400):
            chunk = rows[start : start + 400]
            rotate(db, chunk, None, 'no_checkin_unbind', now, [prepared[r['id']] for r in chunk], hits)
        db.commit()
        total += len(rows)
    db.rollback()  # End reads for disabled or already completed teams.
    return total


def daily(application, previous):
    now = clock()
    day, cutoff = boundary(now)
    if now < cutoff or previous == day:
        return previous
    with application.app.app_context():
        sweep(application.get_db(), now)
    return day
