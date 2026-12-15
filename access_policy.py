"""Delegation settings and isolated, read-only Data Agent reports."""
import json
from datetime import datetime, timedelta, timezone

from flask import g, jsonify, request


def init_policy(db):
    key = 'SERIAL PRIMARY KEY' if db.db_type == 'postgres' else 'INTEGER PRIMARY KEY'
    db.execute("""CREATE TABLE IF NOT EXISTS access_grants (
        subject_id INTEGER NOT NULL REFERENCES users(id),
        team_id INTEGER NOT NULL REFERENCES users(id),
        capability TEXT NOT NULL,
        resource TEXT NOT NULL,
        PRIMARY KEY(subject_id, capability, resource))""")
    db.execute(f"""CREATE TABLE IF NOT EXISTS access_history (
        id {key}, actor_id INTEGER NOT NULL, subject_id INTEGER NOT NULL,
        team_id INTEGER NOT NULL, previous TEXT NOT NULL, current_grants TEXT NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""INSERT INTO role_permissions(role, label, permissions)
        VALUES ('data_agent','Data Agent','[]') ON CONFLICT(role) DO NOTHING""")
    db.commit()


def grants(db, uid):
    return sorted([r['capability'], r['resource']] for r in db.execute(
        'SELECT capability, resource FROM access_grants WHERE subject_id=?', (uid,)).fetchall())


def replace(db, actor, uid, team, rights):
    previous = grants(db, uid)
    if previous == rights:
        return
    db.execute('DELETE FROM access_grants WHERE subject_id=?', (uid,))
    for action, target in rights:
        db.execute('INSERT INTO access_grants(subject_id,team_id,capability,resource) VALUES (?,?,?,?)',
                   (uid, team, action, target))
    audit(db, actor, uid, team, previous, rights)


def audit(db, actor, uid, team, previous, rights):
    db.execute("""INSERT INTO access_history(actor_id,subject_id,team_id,previous,current_grants)
                  VALUES (?,?,?,?,?)""", (actor, uid, team, json.dumps(previous), json.dumps(rights)))


def revoke(db, uid, actor):
    # Called inside the lifecycle transaction, before team/role changes.
    rows = db.execute("""SELECT DISTINCT subject_id,team_id FROM access_grants
        WHERE subject_id=? OR team_id=? OR (capability LIKE 'read_%' AND resource=?)""",
        (uid, uid, str(uid))).fetchall()
    for row in rows:
        subject, team = row['subject_id'], row['team_id']
        # Remove only the affected grants. Never reinsert other employees
        # from a snapshot taken before a concurrent revocation.
        old = grants(db, subject)
        if uid in (subject, team):
            db.execute('DELETE FROM access_grants WHERE subject_id=? AND team_id=?', (subject, team))
        else:
            db.execute('DELETE FROM access_grants WHERE subject_id=? AND team_id=? AND resource=?',
                       (subject, team, str(uid)))
        new = grants(db, subject)
        if old != new:
            audit(db, actor, subject, team, old, new)


COUNTRIES = {'mx': 'México', 'co': 'Colombia', 'pe': 'Perú', 'ar': 'Argentina'}
REPORTS = {
    'read_sms': ('sms_attempts', 'SMS', 'r.status, r.billed_segments AS segmentos, r.retry_index AS reintento'),
    'read_voice': ('voice_records', 'Llamadas locales', 'r.status, r.duration AS segundos'),
    'read_mail': ('email_records', 'Correos', 'r.status'),
    'read_contacts': ('contacts', 'Contactos nuevos', 'r.name AS nombre'),
}


def install(app, get_db, manager_required, login_required, lock, bounds, local_time):
    @app.route('/api/access/<int:uid>', methods=['GET', 'PUT'])
    @manager_required
    def access_settings(uid):
        db = get_db()
        write = request.method == 'PUT'
        if write:
            lock(db, uid)
        target = db.execute("""SELECT role,team_creator_id,username FROM users
            WHERE id=? AND is_active=1 AND deleted_at IS NULL""", (uid,)).fetchone()
        admin = g.user['role'] == 'admin'
        if not target or target['role'] not in ('team_admin', 'data_agent'):
            return jsonify(error='Cuenta no disponible'), 404
        leader = target['role'] == 'team_admin'
        team = uid if leader else target['team_creator_id']
        if not admin and ((leader and write) or team != g.user['id']):
            return jsonify(error='Acceso denegado'), 403
        if not team or not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                AND is_active=1 AND deleted_at IS NULL""", (team,)).fetchone():
            return jsonify(error='Equipo inactivo o ausente'), 409
        if leader:
            options = COUNTRIES
            actions = {'delegate_voice': 'Telefonía', 'delegate_sms': 'SMS'}
        else:
            actions = {k: v[1] for k, v in REPORTS.items()}
            options = {str(r['id']): r['username'] for r in db.execute("""SELECT id,username FROM users
                WHERE team_creator_id=? AND role='team_member' AND is_active=1
                AND deleted_at IS NULL ORDER BY username""", (team,)).fetchall()}
        if write:
            body = request.get_json(silent=True)
            values = body.get('rights') if isinstance(body, dict) else None
            if not isinstance(values, list) or any(
                not isinstance(p, list) or len(p) != 2 or not all(isinstance(x, str) for x in p)
                or p[0] not in actions or p[1] not in options for p in values):
                return jsonify(error='Permisos o destino no válidos'), 400
            # Reject stale forms and serialize changes with member transfers.
            if body.get('previous') != grants(db, uid) or body.get('team') != team:
                return jsonify(error='Los permisos cambiaron. Actualice la página.'), 409
            if not leader:
                lock(db, team)
                for mid in sorted({int(p[1]) for p in values}):
                    lock(db, mid)
                    if not db.execute("""SELECT id FROM users WHERE id=? AND team_creator_id=?
                            AND is_active=1 AND deleted_at IS NULL AND role='team_member'""",
                            (mid, team)).fetchone():
                        return jsonify(error='Miembro no disponible'), 409
                if not db.execute("""SELECT id FROM users WHERE id=? AND role='team_admin'
                        AND is_active=1 AND deleted_at IS NULL""", (team,)).fetchone():
                    return jsonify(error='Equipo no disponible'), 409
            replace(db, g.user['id'], uid, team, [list(p) for p in sorted(set(map(tuple, values)))])
            db.commit()
            return jsonify(ok=True)
        history = db.execute("""SELECT actor_id,created_at,previous,current_grants FROM access_history
            WHERE subject_id=? AND team_id=? ORDER BY id DESC LIMIT 10""", (uid, team)).fetchall()
        return jsonify(team=team, leader=leader, options=options, actions=actions, rights=grants(db, uid),
                       history=[dict(dict(r), created_at=local_time(r['created_at'])) for r in history])

    @app.after_request
    def private_access_response(response):
        if request.endpoint in ('agent_report', 'access_settings'):
            response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.get('/api/agent/report')
    @login_required
    def agent_report():
        if g.user['role'] != 'data_agent':
            return jsonify(error='Acceso denegado'), 403
        db = get_db()
        # Re-check both ends of every grant, even after a transfer or suspension.
        scope = """ FROM access_grants a
            JOIN users d ON d.id=a.subject_id AND d.team_creator_id=a.team_id
            JOIN users t ON t.id=a.team_id
            JOIN users m ON m.team_creator_id=t.id AND CAST(m.id AS TEXT)=a.resource
            WHERE d.id=? AND d.role='data_agent' AND d.is_active=1 AND d.deleted_at IS NULL
            AND t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL
            AND m.role='team_member' AND m.is_active=1 AND m.deleted_at IS NULL"""
        uid = g.user['id']
        today = (datetime.now(timezone.utc) - timedelta(hours=4)).date().isoformat()
        if not request.args:
            rows = db.execute('SELECT m.id,m.username,a.capability' + scope +
                              ' ORDER BY m.username,a.capability', (uid,)).fetchall()
            return jsonify(today=today, options=[dict(dict(r), label=REPORTS[r['capability']][1])
                           for r in rows if r['capability'] in REPORTS])
        key = request.args.get('kind')
        member = request.args.get('member', type=int)
        page = request.args.get('page', 1, type=int)
        if key not in REPORTS or not member or not 1 <= member <= 2147483647 or not 1 <= page <= 100000:
            return jsonify(error='Filtro no válido'), 400
        day = request.args.get('day', today)
        try:
            lo, hi = bounds(day, day)
            if not lo or not hi:
                raise ValueError()
        except (ValueError, OverflowError):
            return jsonify(error='Fecha no válida'), 400
        match = 'SELECT m.id' + scope + ' AND a.capability=? AND m.id=?'
        args = (uid, key, member)
        if not db.execute(match, args).fetchone():
            return jsonify(error='Sin autorización'), 403
        table, _, fields = REPORTS[key]
        order = 'r.created_at DESC,r.id DESC' + (',r.retry_index DESC' if key == 'read_sms' else '')
        rows = db.execute(f"""SELECT r.created_at,{fields},COUNT(*) OVER() AS total FROM {table} r
            WHERE r.created_by IN ({match}) AND r.created_at>=? AND r.created_at<?
            ORDER BY {order} LIMIT 50 OFFSET ?""", args + (lo, hi, (page-1)*50)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.pop('total')
            item['fecha'] = local_time(item.pop('created_at'))
            result.append(item)
        return jsonify(rows=result, total=rows[0]['total'] if rows else 0)
