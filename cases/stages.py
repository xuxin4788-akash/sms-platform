"""Team-locked account stage changes and read-only historical attribution."""

from collections import defaultdict
from datetime import date, datetime
import re
from uuid import uuid4

from core.spreadsheet import InvalidSheet, read, workbook
from core.time_utils import ve_day_utc_bounds
from staff.attribution import active_accounts, case_bindings
from .imports import insert
from .rules import label, require

UNASSIGNED = 'SIN_ETAPA'


class Conflict(Exception):
    pass


def dictionary(db, team, client_id=None, include_inactive=True):
    filters, params = ['s.team_id=?'], [team]
    if client_id is not None:
        filters.append('s.client_id=?')
        params.append(client_id)
    if not include_inactive:
        filters.append('s.is_active')
    now = datetime.utcnow()
    return [
        dict(r)
        for r in db.execute(
            f"""SELECT s.id,s.code,s.name,s.sort_order,s.is_active,
        s.client_id,c.code AS client_code,c.name AS client_name,c.is_active AS client_active,
        (SELECT count(*) FROM case_account_stages h JOIN users u ON u.id=h.account_id
         WHERE h.team_id=s.team_id AND h.stage_id=s.id AND h.started_at<=?
         AND (h.ended_at IS NULL OR h.ended_at>?) AND u.team_creator_id=s.team_id
         AND u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL) AS account_count
        FROM case_stages s LEFT JOIN case_clients c ON c.id=s.client_id AND c.team_id=s.team_id
        WHERE {' AND '.join(filters)} ORDER BY s.sort_order,s.code,c.code""",
            (now, now, *params),
        ).fetchall()
    ]


def valid_code(code):
    return isinstance(code, str) and re.fullmatch('[A-Za-z0-9_.-]{1,32}', code) and code.upper() != UNASSIGNED


def catalog(db, team):
    return {
        (s['client_code'], s['code']): s
        for s in dictionary(db, team, include_inactive=False)
        if s['client_active']
    }


def save(db, team, actor, body, old):
    allowed = {'name', 'sort_order', 'team_id'} | ({'is_active'} if old else {'code', 'client_id'})
    require(set(body) <= allowed)
    name = body.get('name')
    if name is None or (isinstance(name, str) and not name.strip()):
        name = old.get('name') or body.get('code')
    name = label(name)
    order = body.get('sort_order')
    if order is None or (isinstance(order, str) and not order.strip()):
        order = old.get('sort_order', 0)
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
    require(valid_code(code))
    cid = label(body['client_id'])
    if not db.execute(
        "SELECT id FROM case_clients WHERE team_id=? AND id=? AND is_active", (team, cid)
    ).fetchone():
        raise PermissionError
    prior = db.execute(
        "SELECT id,is_active FROM case_stages WHERE team_id=? AND client_id=? AND lower(code)=lower(?)",
        (team, cid, code),
    ).fetchone()
    if prior:
        if prior['is_active']:
            raise Conflict
        db.execute(
            """UPDATE case_stages SET code=?, name=?, sort_order=?, is_active=TRUE,updated_at=?
                       WHERE team_id=? AND id=?""",
            (code, name, order, now, team, prior['id']),
        )
        return prior['id']
    sid = uuid4().hex
    if not db.execute(
        """INSERT INTO case_stages(id,team_id,client_id,code,name,sort_order,created_by,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
        (sid, team, cid, code, name, order, actor, now, now),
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
        s.code AS stage_code,s.name AS stage_name,c.code AS client_code,h.started_at
        FROM users u LEFT JOIN case_account_stages h ON h.team_id=u.team_creator_id AND h.account_id=u.id
        AND h.started_at<=? AND (h.ended_at IS NULL OR h.ended_at>?)
        LEFT JOIN case_stages s ON s.team_id=h.team_id AND s.id=h.stage_id
        LEFT JOIN case_clients c ON c.id=s.client_id AND c.team_id=s.team_id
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
        """SELECT h.stage_id,s.code,s.name,c.code AS client_code,h.started_at,h.ended_at,h.note,h.assigned_by
            FROM case_account_stages h JOIN case_stages s ON s.id=h.stage_id AND s.team_id=h.team_id
            LEFT JOIN case_clients c ON c.id=s.client_id AND c.team_id=s.team_id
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


HEADERS = ['Usuario *', 'Nombre', 'Número de empleado', 'Líder', 'Cliente', 'Etapa *', 'Nota']


def export_sheet(db, team, args):
    rows = accounts(db, team, args)
    data = [
        (
            r['username'],
            r['full_name'],
            r['staff_number'],
            r['lead_name'],
            r['client_code'],
            r['stage_code'] or UNASSIGNED,
            '',
        )
        for r in rows
    ]
    entries = [(cc, code, s['name'], s['sort_order']) for (cc, code), s in catalog(db, team).items()]
    columns = list(
        zip(('Cliente', 'Código', 'Nombre', 'Orden'), *entries, ('', UNASSIGNED, 'Sin etapa / 清除阶段', ''))
    )
    return workbook(
        'etapas_cuentas.xlsx',
        'Cuentas',
        HEADERS,
        data,
        'Etapas',
        columns,
        {4: 'A', 5: 'B'},
        [
            'Edite Cliente y Etapa y vuelva a importar este archivo (máximo 2000 cuentas). No cambie Usuario.',
            'Nombre, número y líder son referencias. Nota es opcional (hasta 500 caracteres).',
            'Una etapa vacía o SIN_ETAPA quita la etapa actual. Use solo códigos activos.',
            'Se reemplaza la etapa conservando el historial. Las cuentas omitidas o sin cambios no se modifican.',
        ],
        max(2001, len(rows) + 501),
    )


def issue(row, field, error):
    return dict(row=row['row'], username=row['username'], field=field, error=error)


def resolve(db, team, rows, errors):
    members = {
        r['username']: r['id']
        for r in db.execute(
            """SELECT id,username FROM users WHERE team_creator_id=? AND role='team_member'
           AND is_active=1 AND deleted_at IS NULL""",
            (team,),
        ).fetchall()
    }
    stages = catalog(db, team)
    for row in rows:
        uid, code = members.get(row['username']), row['code']
        sid = stages.get((row['client'], code), {}).get('id') if code else None
        if not uid or row.setdefault('id', uid) != uid:
            errors.append(issue(row, 'username', 'Cuenta no disponible / 账户不可用'))
        if (code and not sid) or row.setdefault('stage_id', sid) != sid:
            errors.append(issue(row, 'stage', 'Etapa inexistente o inactiva / 阶段不存在或已停用'))
    if errors:
        raise InvalidSheet(errors)


def plan(db, team, body, upload):
    day = body.get('effective_date') or None
    require(day is None or isinstance(day, str))
    default = body.get('note', '')
    require(isinstance(default, str) and len(default) <= 500 and '\x00' not in default)
    if day:
        require(date.fromisoformat(day).isoformat() == day)
    rows, errors, seen = [], [], set()
    for i, values, invalid in read(upload, 2000, HEADERS, required={'Usuario', 'Cliente', 'Etapa'}):
        username, code = values['Usuario'], values['Etapa'].strip()
        note = values.get('Nota', '')
        if not note.strip():
            note = default
        row = dict(
            row=i,
            username=username,
            client=values["Cliente"].strip(),
            code='' if code.upper() == UNASSIGNED else code,
            note=note,
        )
        rows.append(row)
        for key in invalid:
            errors.append(issue(row, key, 'Use formato de texto / 请设为文本格式'))
        if not username or username in seen:
            errors.append(issue(row, 'username', 'Usuario vacío o repetido / 账号为空或重复'))
        seen.add(username)
        if len(note) > 500 or '\x00' in note:
            errors.append(issue(row, 'note', 'Nota no válida / 备注无效'))
    resolve(db, team, rows, errors)
    return dict(rows=rows, effective_date=day)


def import_sheet(db, team, actor, body):
    rows = body['rows']
    resolve(db, team, rows, [])
    targets = {r['id']: r for r in rows}
    return dict(ok=True, total_rows=len(rows), **switch(db, team, actor, targets, body['effective_date']))


def assign(db, team, actor, body):
    # The route already locked team, actor and every requested account in ID order.
    ids = account_ids(body)
    sid = body['stage_id']
    if sid is not None:
        label(sid)
        if not db.execute(
            """SELECT 1 FROM case_stages s JOIN case_clients c ON c.team_id=s.team_id AND c.id=s.client_id WHERE s.team_id=? AND s.id=? AND s.is_active AND c.is_active""",
            (team, sid),
        ).fetchone():
            raise PermissionError
    note = body.get('note', '')
    require(isinstance(note, str) and len(note) <= 500 and '\x00' not in note)
    targets = {uid: dict(stage_id=sid, note=note) for uid in ids}
    result = switch(db, team, actor, targets, body.get('effective_date'))
    return dict(changed=result['updated'] + result['cleared'], effective_at=result['effective_at'])


def switch(db, team, actor, targets, day):
    ids = sorted(targets)
    errors = []
    cleared = 0
    now = at = datetime.utcnow()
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
            target = targets[row['id']]
            sid, note = target['stage_id'], target['note']
            lower = row['started_at'] or row['last_end']
            if lower and at < datetime.fromisoformat(str(lower)):
                if 'row' not in target:
                    raise Conflict
                errors.append(
                    issue(target, 'effective_date', 'Fecha anterior al historial / 生效日期早于已有记录')
                )
                continue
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
            else:
                cleared += 1
    if errors:
        raise InvalidSheet(errors, 409)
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
    return dict(
        updated=len(new), cleared=cleared, unchanged=len(ids) - len(new) - cleared, effective_at=str(at)
    )


def matcher(db, team, lo, hi, client_id=None):
    start, end = ve_day_utc_bounds(lo, hi)
    rows = db.execute(
        """SELECT h.account_id,h.started_at,h.ended_at,s.code FROM case_account_stages h
        JOIN case_stages s ON s.team_id=h.team_id AND s.id=h.stage_id
        WHERE h.team_id=? AND h.started_at<? AND (h.ended_at IS NULL OR h.ended_at>?)
          AND (h.ended_at IS NULL OR h.ended_at>h.started_at)"""
        + (" AND (s.client_id=? OR s.client_id IS NULL)" if client_id is not None else ""),
        (team, end, start) + ((client_id,) if client_id is not None else ()),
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
