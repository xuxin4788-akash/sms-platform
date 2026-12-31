"""Employee routes use a desktop token. Management reads require the web session."""
from datetime import date, datetime, timedelta
import re

from flask import g, jsonify, request

from staff.directory import teams
from staff.accounts import desktop_people
from . import activity, sessions


def stats(db, permissions):
    user = g.user
    team = lead = None
    if user['role'] == 'admin':
        raw = request.args.get('team_id')
        if raw is not None:
            if not re.fullmatch('[1-9][0-9]{0,9}', raw) or int(raw) > 2147483647:
                return jsonify(error='Equipo inválido'), 400
            team = int(raw)
    elif 'team_id' in request.args:
        return jsonify(error='Acceso denegado'), 403
    elif user['role'] == 'team_admin' and 'work-quality' in permissions(user):
        team = user['id']
    elif user['role'] == 'data_agent' and teams(db, user, permissions):
        team, lead = user['team_creator_id'], user['id']
    else:
        return jsonify(error='Acceso denegado'), 403
    now = datetime.utcnow()
    day = request.args.get('date', (now - activity.VE_OFFSET).date().isoformat())
    try:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError
    except ValueError:
        return jsonify(error='Fecha inválida'), 400
    pid = request.args.get('profile_id')
    if pid is not None and (not pid or len(pid) > 128 or not pid.isprintable()):
        return jsonify(error='Perfil inválido'), 400
    people = desktop_people(db, team, lead, pid)
    if pid and pid not in people:
        return jsonify(error='Perfil no disponible'), 404

    # Require both current ownership and the scope stored at collection.
    where, args = 'work_date_ve=?', [day]
    for column, value in [('team_id',team), ('lead_id',lead), ('profile_id',pid)]:
        if value is not None:
            where += ' AND '+column+'=?'
            args.append(value)
    rows = []
    query = """SELECT d.*, EXISTS(SELECT 1 FROM desktop_sessions s
        WHERE s.profile_id=d.profile_id AND s.revoked_at IS NULL AND s.last_seen_at>=?
        AND s.created_at<=d.last_seen_at) AS connected
        FROM desktop_activity_daily d WHERE """ + where + ' ORDER BY staff_number'
    for row in db.execute(query, [now - timedelta(seconds=90), *args]).fetchall():
        if row['profile_id'] not in people:
            continue
        item = dict(row)
        last = datetime.fromisoformat(str(item.pop('last_seen_at')))
        if not item.pop('connected') or now - last > timedelta(seconds=90):
            item.update(online_state='offline', focused_state='unknown')
        item.pop('first_seen_at')
        item.pop('updated_at')
        rows.append({**item, **people[row['profile_id']]})
    result = dict(date=day, rows=rows)
    if pid:
        result['sites'] = []
        for row in db.execute("""SELECT host,path_group,visit_count,stay_sec,active_sec,first_seen_at,last_seen_at
            FROM desktop_site_daily WHERE """+where+' ORDER BY stay_sec DESC,host,path_group', args).fetchall():
            site = dict(row)
            for key in ('first_seen','last_seen'):
                stamp = datetime.fromisoformat(str(site.pop(key+'_at')))
                site[key+'_ve'] = (stamp - activity.VE_OFFSET).isoformat(' ', timespec='seconds')
            result['sites'].append(site)
    return jsonify(result)


def install(app, get_db, login_required, permissions):
    @app.post('/api/work/desktop-login')
    def desktop_login():
        return sessions.authenticate(get_db())

    @app.post('/api/work/desktop-change-password')
    def desktop_change_password():
        return sessions.authenticate(get_db(), change=True)

    @app.get('/api/work/desktop-session')
    def desktop_session():
        p = sessions.current(get_db())
        if not p:
            return jsonify(revoked=True), 401
        return jsonify(profile=sessions.public(p), revoked=False)

    @app.post('/api/work/desktop-logout')
    def desktop_logout():
        db = get_db()
        p = sessions.current(db, write=True)
        if not p:
            return jsonify(revoked=True), 401
        db.execute("UPDATE desktop_sessions SET revoked_at=?,revoke_reason='logout' WHERE id=?",
                   (datetime.utcnow(), p['session_id']))
        db.commit()
        return jsonify(ok=True)

    @app.post('/api/work/desktop-pulse')
    def desktop_pulse():
        data = request.get_json(silent=True)
        db = get_db()
        p = sessions.current(db, write=True)
        if not p:
            return jsonify(revoked=True), 401
        try:
            pulse = activity.parse(data)
        except ValueError:
            return jsonify(error='Pulso inválido'), 400
        return jsonify(ok=True, work_date_ve=activity.record(db, p, pulse))

    @app.get('/api/work/desktop-stats')
    @login_required
    def desktop_stats():
        return stats(get_db(), permissions)
