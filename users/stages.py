"""Optional cases integration. Caller owns the user transaction and locks."""

from datetime import datetime
from flask import g, jsonify, session
import business_policy
from cases import stages


def enabled(db, actor):
    return (
        actor['role'] == 'admin'
        or (actor['role'] == 'team_admin' and business_policy.case_access(db, actor['id']))
    ) and db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='cases'").fetchone()[
        'v'
    ] == 2


def annotate(db, actor, users):
    if not enabled(db, actor):
        return False
    now = datetime.utcnow()
    rows = db.execute(
        """SELECT h.team_id,h.account_id,s.id AS stage_id,s.code AS stage_code,s.name AS stage_name,
       s.client_id AS stage_client_id,c.code AS stage_client_code,c.name AS stage_client_name
       FROM case_account_stages h JOIN case_stages s ON s.team_id=h.team_id AND s.id=h.stage_id
       LEFT JOIN case_clients c ON c.team_id=s.team_id AND c.id=s.client_id
       WHERE h.started_at<=? AND (h.ended_at IS NULL OR h.ended_at>?) AND (?='admin' OR h.team_id=?)""",
        (now, now, actor['role'], actor['id']),
    ).fetchall()
    lookup = {(r['team_id'], r['account_id']): dict(r) for r in rows}
    for u in users:
        if u['role'] == 'team_member':
            row = lookup.get((u['team_creator_id'], u['id']), {})
            for field in (
                'stage_id',
                'stage_code',
                'stage_name',
                'stage_client_id',
                'stage_client_code',
                'stage_client_name',
            ):
                u[field] = row.get(field)
    return True


def available(db, team):
    return (
        team
        and (g.user['role'] == 'admin' or team == g.user['id'])
        and enabled(db, g.user)
        and db.execute(
            """SELECT 1 FROM users WHERE id=? AND role='team_admin' AND is_active=1 AND deleted_at IS NULL""",
            (team,),
        ).fetchone()
    )


def authorize(db, team):
    return (
        available(db, team)
        and db.execute(
            """SELECT 1 FROM users WHERE id=? AND role=? AND session_token=?
        AND is_active=1 AND deleted_at IS NULL""",
            (g.user['id'], g.user['role'], session.get('session_token')),
        ).fetchone()
    )


def change(db, team, uid, role, data):
    if 'stage_id' not in data:
        return
    sid = data['stage_id']
    if role != 'team_member' or not authorize(db, team):
        db.rollback()
        return jsonify(error='Acceso denegado / 无权访问'), 403
    try:
        if sid is not None and not isinstance(sid, str):
            raise ValueError
        stages.assign(db, team, g.user['id'], dict(stage_id=sid or None, account_ids=[uid]))
    except stages.Conflict:
        db.rollback()
        return jsonify(error='Conflicto de fechas / 阶段时间冲突'), 409
    except (ValueError, PermissionError):
        db.rollback()
        return jsonify(error='Etapa no disponible / 阶段不可用'), 400


def assign_created(db, team, actor, uid, sid):
    # batch() already checked the active client under the team lock.
    stages.switch(db, team, actor, {uid: dict(stage_id=sid, note='')}, None)


def batch(db, team, users, defaults):
    if 'stage_id' not in defaults and not any(
        u.get('cliente') or u.get('etapa') or 'stage_id' in u for u in users
    ):
        return
    if not authorize(db, team):
        db.rollback()
        return jsonify(error='Acceso denegado / 无权访问'), 403
    lookup = stages.catalog(db, team)
    allowed = {s['id'] for s in lookup.values()}
    default = defaults.get('stage_id')
    if default not in (None, '') and (not isinstance(default, str) or default not in allowed):
        db.rollback()
        return jsonify(error='Etapa no disponible / 阶段不可用'), 400
    errors = []
    for i, u in enumerate(users):
        client, code = u.get('cliente', ''), u.get('etapa', '')
        sid = u.get('stage_id', defaults.get('stage_id'))
        if client or code:
            sid = (
                lookup.get((client, code), {}).get('id')
                if isinstance(client, str) and isinstance(code, str)
                else None
            )
            if not sid:
                sid = False
        if sid not in (None, '') and (not isinstance(sid, str) or sid not in allowed):
            errors.append(
                dict(
                    index=i,
                    row=u.get('_sheet_row', i + 2),
                    field='etapa',
                    error='Etapa no disponible / 阶段不可用',
                )
            )
        u['stage_id'] = sid
    if errors:
        db.rollback()
        return jsonify(error='Etapa no disponible / 阶段不可用', errors=errors), 400


def template(db, ws, team):
    if not available(db, team):
        return False
    from openpyxl.worksheet.datavalidation import DataValidation

    sheet = ws.parent.create_sheet('Etapas')
    sheet.protection.sheet = True
    sheet.append(['Cliente', 'Etapa', 'Nombre'])
    for i, ((client, code), s) in enumerate(stages.catalog(db, team).items(), 2):
        for j, val in enumerate((client, code, s['name']), 1):
            sheet.cell(i, j, val).data_type = 's'
    for col, ref, title in [('E', 'A', 'cliente'), ('F', 'B', 'etapa')]:
        ws[col + '1'] = title
        ws.column_dimensions[col].width = 24
        ws.column_dimensions[col].number_format = '@'
        if sheet.max_row > 1:
            dv = DataValidation(
                type='list', formula1=f"'Etapas'!${ref}$2:${ref}${sheet.max_row}", allow_blank=True
            )
            ws.add_data_validation(dv)
            dv.add(col + '2:' + col + '501')
    return True
