"""Scoped shift actions and text-only journal downloads."""

from auth.session import actor_lock_ids, verify_actor
from datetime import date, datetime
from io import BytesIO
import re
from uuid import uuid4

from flask import jsonify, request

import business_policy
from access_policy import lead_members
from core.spreadsheet import attachment
from database.locks import lock_users
from . import handover as h
from .bindings import close_bindings
from .directory import teams
from .risk import StaffError


def private(response):
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def validate(db, user, permissions, team, items, previous=None):
    uid = user['id']
    lead = user['role'] == 'data_agent'
    if previous:
        lock_users(db, *actor_lock_ids(user), team, *(i['account'] for i in items), *(r['lead_id'] for r in previous))
        fresh = verify_actor(db, user)
        if not fresh:
            raise StaffError(403)
        user = dict(fresh)
    if team not in {t['id'] for t in teams(db, user, permissions)}:
        raise StaffError(403)
    scope = lead_members(db, uid, team) if lead else None
    marks = ','.join('?' for _ in items)
    rows = db.execute(
        f"""SELECT b.id,b.started_at,b.profile_id,b.account_id,p.team_id,p.lead_id,p.enabled,
        u.username,q.id AS pending,q.requested_by FROM staff_bindings b
        JOIN staff_profiles p ON p.id=b.profile_id AND p.stage='confirmed'
        JOIN users u ON u.id=b.account_id AND u.team_creator_id=p.team_id
        LEFT JOIN staff_requests q ON q.binding_id=b.id AND q.decision IS NULL AND q.requested_at >= ?
        WHERE b.id IN ({marks}) AND u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL
        AND b.ended_at IS NULL ORDER BY b.account_id"""
        + (' FOR UPDATE OF p,b' if previous and db.db_type == 'postgres' else ''),
        (h.request_cutoff(h.clock()), *(i['binding'] for i in items)),
    ).fetchall()
    by_id = {i['binding']: i for i in items}
    for row in rows:
        i = by_id[row['id']]
        if row['team_id'] != team or (
            lead and (row['lead_id'] != uid or not row['enabled'] or row['account_id'] not in scope)
        ):
            raise StaffError(403)
        if (
            row['profile_id'] != i['profile']
            or row['account_id'] != i['account']
            or row['pending'] != i.get('pending')
        ):
            raise StaffError(409, 'Actualice los datos / 绑定或申请已变更，请刷新')
        if not lead and row['requested_by'] == uid:
            raise StaffError(403)
    if len(rows) != len(items) or (
        previous and [r['lead_id'] for r in previous] != [r['lead_id'] for r in rows]
    ):
        raise StaffError(409, 'Actualice los datos / 绑定已变更，请刷新')
    return rows


def unbind(db, user, permissions, team, items, action, write_ruling, *, ruling=None, note='', custom_base_micros=None):
    lead = user['role'] == 'data_agent'
    if (
        user['role'] not in ('admin', 'team_admin', 'data_agent')
        or (lead and action in ('approve', 'reject', 'confirm_absence'))
        or (not lead and action == 'request')
    ):
        raise StaffError(403)
    if type(team) != int or not 0 < team < 2**31 or not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise StaffError()
    fields = {'binding', 'account', 'profile'}
    if action in ('approve', 'reject'):
        fields.add('pending')
    confirming = action == 'confirm_absence'
    if confirming:
        fields.add('late_checkin_ve')
    for i in items:
        if not isinstance(i, dict):
            raise StaffError()
        expected = fields | {'pending'} if (lead or confirming) and 'pending' in i else fields
        if (
            set(i) != expected
            or type(i['account']) != int
            or not 0 < i['account'] < 2**31
            or any(
                not isinstance(i[k], str) or not re.fullmatch('[a-f0-9]{32}', i[k])
                for k in expected - {'account','late_checkin_ve'}
            )
        ):
            raise StaffError()
    if len({i['account'] for i in items}) != len(items):
        raise StaffError()
    original = validate(db, user, permissions, team, items)
    db.rollback()
    before = h.clock()
    prepared = (
        h.credentials(len(items))
        if action != 'reject' and (not lead or before < h.boundary(before)[1])
        else []
    )
    rows = validate(db, user, permissions, team, items, original)
    uid, now = user['id'], h.clock()
    requested = lead and now >= h.boundary(now)[1]
    # Do not apply a decision if the lock wait crossed the shift boundary.
    if any(r['pending'] for r in rows) and h.request_cutoff(before) != h.request_cutoff(now):
        raise StaffError(409, 'Actualice los datos / 绑定或申请已变更，请刷新')
    # Free the unique pending slot even if the background scan has not run.
    marks = ','.join('?' for _ in rows)
    db.execute(
        f"""UPDATE staff_requests SET decision='closed', decided_by=NULL, decided_at=?
        WHERE binding_id IN ({marks}) AND decision IS NULL AND requested_at < ?""",
        (now, *(r['id'] for r in rows), h.request_cutoff(now)),
    )
    receipts = []
    if requested:
        if any(r['pending'] for r in rows):
            raise StaffError(409, 'Solicitud pendiente / 申请待审批')
        for r in rows:
            db.execute(
                """INSERT INTO staff_requests(id,binding_id,requested_by,requested_at)
                VALUES (?,?,?,?)""",
                (uuid4().hex, r['id'], uid, now),
            )
    else:
        alerts = {}
        if not lead and action != 'reject':
            alerts = {a['binding_id']: a['late_checkin_ve']
                      for a in h.overdue_no_checkin(db, [team], now)['items']}
        journal_note = ''
        required = (not lead and action in ('approve', 'release')
                    and (action == 'approve' or now >= h.boundary(now)[1])
                    and any(r['id'] not in alerts for r in rows))
        if not isinstance(note,str) or not note.isprintable() or len(note.strip())>200:
            raise StaffError()
        if custom_base_micros is not None and (not required or ruling != 'half'):
            raise StaffError()
        if required:
            if ruling not in ('none','half','full'):
                raise StaffError()
            journal_note = f'[{ruling}] {note.strip()}'.rstrip()
            if custom_base_micros is not None:
                if type(custom_base_micros) is not int or not 0 <= custom_base_micros <= 2**63-1:
                    raise StaffError()
                journal_note = f'[half {custom_base_micros} micros] {note.strip()}'.rstrip()
            for pid in sorted({r['profile_id'] for r in rows if r['id'] not in alerts}):
                try:
                    write_ruling(db, team, pid, h.boundary(now)[0], ruling, uid, now, custom_base_micros)
                except (ValueError, OverflowError):
                    raise StaffError(400, 'Importe fuera de rango / 金额超出当日底薪范围') from None
        if confirming:
            for item in items:
                bid = item['binding']
                if bid not in alerts or alerts[bid] != item['late_checkin_ve']:
                    raise StaffError(409, 'Entrada actualizada, revise la lista / 打卡状态已变化，请刷新后重新确认')
        if action in ('approve', 'reject') or confirming:
            for r in rows:
                if not r['pending']:
                    continue
                if (
                    db.execute(
                        """UPDATE staff_requests SET decision=?,decided_by=?,decided_at=?
                        WHERE id=? AND decision IS NULL""",
                        ('approve' if confirming else action, uid, now, r['pending']),
                    ).rowcount
                    != 1
                ):
                    raise StaffError(409)
        if action != 'reject':
            if not prepared:
                raise StaffError(409)
            event = 'morning_unbind' if lead else 'approved_unbind'
            hits = h.binding_first_marks(db, rows, now)
            for absent in (False, True):
                group = [(r, pwd) for r, pwd in zip(rows, prepared, strict=True)
                         if (r['id'] in alerts) == absent]
                if not group:
                    continue
                subset, passwords = zip(*group)
                reason = 'no_checkin_unbind' if absent else event
                close_bindings(db, [r['id'] for r in subset], uid, reason, now=now)
                # The reason uses the cutoff, but the journal records activity through unbind.
                receipts.extend(h.rotate(db, subset, uid, reason, now, passwords, hits,
                                         journal_note if not absent else '', receipt=True))
    response = private(jsonify(ok=True, requested=requested, rotated_passwords=receipts))
    db.commit()
    return response


def can_export(db, user, team):
    if business_policy.allowed(business_policy.load(db, team), 'export') is not True:
        return False
    return user['role'] != 'data_agent' or bool(
        db.execute(
            """SELECT 1 FROM access_grants
        WHERE subject_id=? AND team_id=? AND capability='read_export'""",
            (user['id'], team),
        ).fetchone()
    )


def journal(db, user, team, export):
    if user['role'] not in ('admin', 'team_admin', 'data_agent') or (
        export and not can_export(db, user, team)
    ):
        raise StaffError(403)
    args = request.args
    today = h.boundary(h.clock())[0]
    lo, hi = args.get('date_from') or today, args.get('date_to') or today
    try:
        if not all(date.fromisoformat(x).isoformat() == x for x in (lo, hi)) or hi < lo:
            raise ValueError
    except ValueError:
        raise StaffError()
    where = ['l.team_id=?', 'l.work_date_ve BETWEEN ? AND ?']
    params = [team, lo, hi]
    lead = args.get('lead_id')
    if user['role'] == 'data_agent':
        if lead and lead != str(user['id']):
            raise StaffError(403)
        lead = str(user['id'])
        if export:
            where.append("""EXISTS (SELECT 1 FROM access_grants x WHERE x.team_id=l.team_id
                AND x.subject_id=l.lead_id AND x.capability='read_export'
                AND x.resource=CAST(l.account_id AS TEXT))""")
    if lead:
        if not re.fullmatch('[1-9][0-9]{0,9}', lead) or int(lead) >= 2**31:
            raise StaffError()
        where.append('l.lead_id=?')
        params.append(int(lead))
    if args.get('event_type'):
        where.append('l.event_type=?')
        params.append(args['event_type'])
    q = args.get('q', '').strip().lower()
    if q:
        where.append(
            "(lower(p.number) LIKE ? ESCAPE '!' OR lower(p.full_name) LIKE ? ESCAPE '!' OR lower(u.username) LIKE ? ESCAPE '!')"
        )
        params.extend(['%' + q.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'] * 3)
    rows = db.execute(
        """SELECT l.*,p.number,p.full_name,u.username,a.username AS actor,d.username AS leader
        FROM staff_handover_log l JOIN users u ON u.id=l.account_id
        JOIN staff_profiles p ON p.id=coalesce(l.from_profile_id,l.to_profile_id)
        LEFT JOIN users a ON a.id=l.actor_id LEFT JOIN users d ON d.id=l.lead_id WHERE """
        + ' AND '.join(where)
        + ' ORDER BY l.occurred_at DESC,l.id DESC LIMIT 10001',
        tuple(params),
    ).fetchall()
    if len(rows) > 10000:
        raise StaffError(400, 'Reduzca el intervalo / 请缩短查询区间')
    result = [
        dict(
            r,
            occurred_at=str(r['occurred_at']),
            time_ve=h.local(datetime.fromisoformat(str(r['occurred_at']))).strftime('%Y-%m-%d %H:%M:%S'),
        )
        for r in rows
    ]
    if not export:
        return private(jsonify(rows=result))
    from xlsxwriter import Workbook

    stream = BytesIO()
    with Workbook(stream, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False}) as book:
        sheet = book.add_worksheet('Relevos')
        keys = 'time_ve leader number full_name username event_type actor checked_in password_rotated note'.split()
        for j, title in enumerate(
            [
                'Hora VE',
                'Líder',
                'Número',
                'Nombre',
                'Cuenta',
                'Evento',
                'Operador',
                'Entrada',
                'Clave renovada',
                'Nota',
            ]
        ):
            sheet.write_string(0, j, title)
        for n, row in enumerate(result, 1):
            for j, key in enumerate(keys):
                sheet.write_string(n, j, '' if row[key] is None else str(row[key]))
    return attachment(stream, 'relevos.xlsx')
