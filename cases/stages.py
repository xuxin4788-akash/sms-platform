"""Team-locked account stage changes and read-only historical attribution."""

from collections import defaultdict
from datetime import date, datetime
import re
from uuid import uuid4

from core.time_utils import ve_day_utc_bounds
from staff.attribution import active_accounts, case_bindings
from .imports import insert
from .rules import label, require

UNASSIGNED = 'SIN_ETAPA'


class Conflict(Exception):
    pass


def dictionary(db, team):
    now = datetime.utcnow()
    return [
        dict(r)
        for r in db.execute(
            """SELECT s.id,s.code,s.name,s.sort_order,s.is_active,
        (SELECT count(*) FROM case_account_stages h JOIN users u ON u.id=h.account_id
         WHERE h.team_id=s.team_id AND h.stage_id=s.id AND h.started_at<=?
         AND (h.ended_at IS NULL OR h.ended_at>?) AND u.team_creator_id=s.team_id
         AND u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL) AS account_count
        FROM case_stages s WHERE s.team_id=? ORDER BY s.sort_order,s.code""",
            (now, now, team),
        ).fetchall()
    ]


def save(db, team, actor, body, old):
    allowed = {'name', 'sort_order', 'team_id'} | ({'is_active'} if old else {'code'})
    require(set(body) <= allowed)
    name = label(body.get('name', old.get('name')))
    order = body.get('sort_order', old.get('sort_order', 0))
    enabled = body.get('is_active', bool(old.get('is_active', True)))
    require(len(name) <= 100 and type(order) is int and -(2**31) <= order < 2**31 and type(enabled) is bool)
    now = datetime.utcnow()
    if old:
        db.execute(
            """UPDATE case_stages SET name=?,sort_order=?,is_active=?,updated_at=?
            WHERE team_id=? AND id=?""",
            (name, order, enabled, now, team, old['id']),
        )
        return old['id']
    code = body['code']
    require(
        isinstance(code, str) and re.fullmatch('[A-Za-z0-9_.-]{1,32}', code) and code.upper() != UNASSIGNED
    )
    sid = uuid4().hex
    if not db.execute(
        """INSERT INTO case_stages(id,team_id,code,name,sort_order,created_by,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
        (sid, team, code, name, order, actor, now, now),
    ).rowcount:
        raise Conflict
    return sid


def accounts(db, team, args):
    now = datetime.utcnow()
    stage = args.get('stage_id', '')
    keyword = args.get('q', '').strip().casefold()
    people = active_accounts(db, team)
    rows = db.execute(
        """SELECT u.id AS account_id,u.username,u.full_name,s.id AS stage_id,
        s.code AS stage_code,s.name AS stage_name,h.started_at
        FROM users u LEFT JOIN case_account_stages h ON h.team_id=u.team_creator_id AND h.account_id=u.id
        AND h.started_at<=? AND (h.ended_at IS NULL OR h.ended_at>?)
        LEFT JOIN case_stages s ON s.team_id=h.team_id AND s.id=h.stage_id
        WHERE u.team_creator_id=? AND u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL
        ORDER BY u.username,u.id""",
        (now, now, team),
    ).fetchall()
    result = []
    for r in rows:
        if stage and (r['stage_id'] or UNASSIGNED) != stage:
            continue
        row = dict(r)
        row.update(people.get(row['account_id'], dict(staff_number=None, lead_id=None, lead_name=None)))
        if keyword and not any(
            keyword in (row[k] or '').casefold()
            for k in ('username', 'full_name', 'staff_number', 'lead_name')
        ):
            continue
        if row['started_at']:
            row['started_at'] = str(row['started_at'])
        result.append(row)
    return result


def history(db, team, account):
    if not db.execute(
        "SELECT 1 FROM users WHERE team_creator_id=? AND role='team_member' AND id=?", (team, account)
    ).fetchone():
        raise PermissionError
    rows = db.execute(
        """SELECT h.stage_id,s.code,s.name,h.started_at,h.ended_at,h.note,h.assigned_by
            FROM case_account_stages h JOIN case_stages s ON s.id=h.stage_id AND s.team_id=h.team_id
            WHERE h.team_id=? AND h.account_id=? ORDER BY h.started_at DESC,h.created_at DESC,h.id""",
        (team, account),
    ).fetchall()
    return [
        dict(r, started_at=str(r['started_at']), ended_at=str(r['ended_at']) if r['ended_at'] else None)
        for r in rows
    ]


def account_ids(body):
    ids = body['account_ids']
    require(
        isinstance(ids, list) and 1 <= len(ids) <= 500 and all(type(i) is int and 0 < i < 2**31 for i in ids)
    )
    return sorted(set(ids))


def checked_accounts(db, team, body):
    """Reject unrelated lock targets before taking any user locks."""
    ids = account_ids(body)
    marks = ','.join('?' for _ in ids)
    row = db.execute(
        f"""SELECT count(*) AS n FROM users WHERE team_creator_id=? AND role='team_member'
            AND is_active=1 AND deleted_at IS NULL AND id IN ({marks})""",
        (team, *ids),
    ).fetchone()
    if row['n'] != len(ids):
        raise PermissionError
    return ids


def assign(db, team, actor, body):
    # The route already locked team, actor and every requested account in ID order.
    ids = account_ids(body)
    sid = body['stage_id']
    if sid is not None:
        label(sid)
        if not db.execute(
            "SELECT 1 FROM case_stages WHERE team_id=? AND id=? AND is_active=1", (team, sid)
        ).fetchone():
            raise PermissionError
    note = body.get('note', '')
    require(isinstance(note, str) and len(note) <= 500 and '\x00' not in note)
    now = at = datetime.utcnow()
    day = body.get('effective_date')
    if day is not None:
        require(date.fromisoformat(day).isoformat() == day)
        at = datetime.fromisoformat(ve_day_utc_bounds(day, None)[0])
    new = []
    closing = []
    for offset in range(0, len(ids), 400):
        part = ids[offset : offset + 400]
        marks = ','.join('?' for _ in part)
        rows = db.execute(
            f"""SELECT u.id,h.id AS current_id,h.stage_id,h.started_at,
              (SELECT max(prev.ended_at) FROM case_account_stages prev
               WHERE prev.team_id=u.team_creator_id AND prev.account_id=u.id) AS last_end
            FROM users u LEFT JOIN case_account_stages h ON h.team_id=u.team_creator_id
              AND h.account_id=u.id AND h.ended_at IS NULL
            WHERE u.team_creator_id=? AND u.role='team_member' AND u.is_active=1
              AND u.deleted_at IS NULL AND u.id IN ({marks})""",
            (team, *part),
        ).fetchall()
        if len(rows) != len(part):
            raise PermissionError
        for row in rows:
            lower = row['started_at'] or row['last_end']
            if lower and at < datetime.fromisoformat(str(lower)):
                raise Conflict
            if row['stage_id'] == sid:
                continue
            if row['current_id']:
                closing.append(row['current_id'])
            if sid:
                new.append(
                    dict(
                        id=uuid4().hex,
                        team_id=team,
                        account_id=row['id'],
                        stage_id=sid,
                        started_at=at,
                        assigned_by=actor,
                        note=note.strip(),
                        created_at=now,
                    )
                )
    for offset in range(0, len(closing), 400):
        part = closing[offset : offset + 400]
        marks = ','.join('?' for _ in part)
        if (
            db.execute(
                f"""UPDATE case_account_stages SET ended_at=? WHERE team_id=?
            AND ended_at IS NULL AND id IN ({marks})""",
                (at, team, *part),
            ).rowcount
            != len(part)
        ):
            raise Conflict
    insert(db, 'case_account_stages', new)
    return dict(changed=len(new) if sid else len(closing), effective_at=str(at))


def matcher(db, team, lo, hi):
    start, end = ve_day_utc_bounds(lo, hi)
    rows = db.execute(
        """SELECT h.account_id,h.started_at,h.ended_at,s.code FROM case_account_stages h
        JOIN case_stages s ON s.team_id=h.team_id AND s.id=h.stage_id
        WHERE h.team_id=? AND h.started_at<? AND (h.ended_at IS NULL OR h.ended_at>?)
          AND (h.ended_at IS NULL OR h.ended_at>h.started_at)""",
        (team, end, start),
    ).fetchall()
    spans = defaultdict(list)
    for r in rows:
        spans[r['account_id']].append(
            (
                datetime.fromisoformat(str(r['started_at'])),
                datetime.fromisoformat(str(r['ended_at'])) if r['ended_at'] else None,
                r['code'],
            )
        )
    bounds = {}
    bindings = None
    memo = {}

    def match(account, day, profile=None):
        nonlocal bindings
        if account is None and not profile:
            return UNASSIGNED
        key = (day, account, profile if account is None else None)
        if key in memo:
            return memo[key]
        if day not in bounds:
            bounds[day] = tuple(map(datetime.fromisoformat, ve_day_utc_bounds(day, day)))
        left, right = bounds[day]
        if account is not None:
            codes = {code for a, b, code in spans[account] if a < right and (not b or b > left)}
        else:
            if bindings is None:
                bindings = case_bindings(db, team, start, end)
            # Keep unconfigured accounts in the vote, even alongside a known stage.
            codes = {
                match(uid, day)
                for a, b, uid in bindings.get(profile, ())
                if a < right and (not b or b > left)
            }
        memo[key] = next(iter(codes)) if len(codes) == 1 else UNASSIGNED
        return memo[key]

    return match
