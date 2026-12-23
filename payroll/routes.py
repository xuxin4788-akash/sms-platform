"""Explicit registration. All payroll mutations serialize on the actor and team."""

from datetime import datetime
from functools import wraps
import re
from uuid import uuid4
from flask import g, jsonify, request, session, Response

import business_policy
from cases.analytics import portable
from cases.rules import require, integer, label
from database.locks import lock_users
from staff.accounts import eligible
from staff.attribution import payroll_people
from . import calc, reports


def version(db):
    return (
        db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='payroll'").fetchone()['v']
        == 1
    )


def period(db, team, pid):
    row = db.execute("SELECT * FROM payroll_periods WHERE team_id=? AND id=?", (team, pid)).fetchone()
    if not row:
        raise LookupError
    return dict(row)


def can_export(db, team):
    return (
        g.user['role'] == 'admin' or business_policy.allowed(business_policy.load(db, team), 'export') is True
    )


def transition(db, team, body):
    ids, action = body['entry_ids'], body['action']
    require(
        isinstance(ids, list)
        and 1 <= len(ids) <= 500
        and all(isinstance(i, str) and i for i in ids)
        and len(set(ids)) == len(ids)
    )
    before, after, fields = {
        'verify': ('draft', 'verified', 'verified_by=?,verified_at=?'),
        'pay': ('verified', 'paid', 'paid_by=?,paid_at=?'),
        'reopen': ('verified', 'draft', 'verified_by=NULL,verified_at=NULL'),
    }[action]
    marks = ','.join('?' for _ in ids)
    where = f'team_id=? AND id IN ({marks})'
    rows = db.execute(
        'SELECT status,pending_unbind_count,missing_fx FROM payroll_entries WHERE ' + where, (team, *ids)
    ).fetchall()
    if len(rows) != len(ids):
        raise LookupError
    if any(r['status'] != before for r in rows):
        raise calc.Conflict
    if action != 'reopen' and any(r['missing_fx'] or r['pending_unbind_count'] for r in rows):
        raise calc.Conflict(
            'Resuelva las bajas de cuenta y complete las tasas de cambio / 请先裁定解绑并补齐汇率'
        )
    now = datetime.utcnow()
    audit = [] if action == 'reopen' else [g.user['id'], now]
    changed = db.execute(
        f'UPDATE payroll_entries SET status=?,updated_at=?,{fields} WHERE ' + where + ' AND status=?',
        (after, now, *audit, team, *ids, before),
    ).rowcount
    if changed != len(ids):
        raise calc.Conflict
    return dict(ok=True, updated=changed)


def edit(db, team, eid, body):
    require(set(body) <= {'team_id', 'rulings', 'allowance_micros', 'deduction_micros', 'note'})
    found = db.execute('SELECT * FROM payroll_entries WHERE team_id=? AND id=?', (team, eid)).fetchone()
    if not found:
        raise LookupError
    if found['status'] != 'draft':
        raise calc.Conflict
    now = datetime.utcnow()
    note = body.get('note', found['note'])
    require(isinstance(note, str) and len(note) <= 500 and '\0' not in note)
    rulings = body.get('rulings', [])
    require(isinstance(rulings, list) and len(rulings) <= 16)
    seen = set()
    for r in rulings:
        day, value = r['work_date_ve'], r['unbind_ruling']
        calc.calendar_day(day)
        require(day not in seen and value in ('none', 'half', 'full'))
        seen.add(day)
        require(
            db.execute(
                """UPDATE payroll_daily_items SET unbind_ruling=?,ruled_by=?,ruled_at=?
            WHERE entry_id=? AND team_id=? AND work_date_ve=? AND unbound_today=1""",
                (value, g.user['id'], now, eid, team, day),
            ).rowcount
            == 1
        )
    db.execute(
        "UPDATE payroll_entries SET allowance_micros=?,deduction_micros=?,note=? WHERE id=? AND team_id=?",
        (
            integer(body.get('allowance_micros', found['allowance_micros'])),
            integer(body.get('deduction_micros', found['deduction_micros'])),
            note,
            eid,
            team,
        ),
    )
    calc.recalculate(db, period(db, team, found['period_id']), found['profile_id'])


def install(app, get_db, login_required):
    def route(path, methods=('GET',)):
        def wrap(fn):
            @app.route('/api/payroll/' + path, methods=methods, endpoint='payroll_' + fn.__name__)
            @login_required
            @wraps(fn)
            def handle(**kw):
                db = get_db()
                uid, role = g.user['id'], g.user['role']
                write = request.method in ('POST', 'PUT')
                try:
                    if (
                        role not in ('admin', 'team_admin')
                        or role == 'team_admin'
                        and not business_policy.case_access(db, uid)
                    ):
                        raise PermissionError
                    data = request.get_json(silent=True) if write and request.data else {}
                    require(isinstance(data, dict))
                    raw = data.get('team_id', request.args.get('team_id', uid if role == 'team_admin' else 0))
                    require(type(raw) in (int, str) and re.fullmatch('[0-9]{1,10}', str(raw)))
                    team = int(raw)
                    require(0 < team < 2**31)
                    if (
                        role == 'team_admin'
                        and team != uid
                        or any(t != str(team) for t in request.args.getlist('team_id'))
                    ):
                        raise PermissionError
                    if write:
                        lock_users(db, uid, team)
                        if not db.execute(
                            """SELECT 1 FROM users WHERE id=? AND role=? AND session_token=?
                            AND is_active=1 AND deleted_at IS NULL""",
                            (uid, role, session['session_token']),
                        ).fetchone():
                            raise PermissionError
                        if role == 'team_admin' and not business_policy.case_access(db, team):
                            raise PermissionError
                    if not db.execute(
                        "SELECT 1 FROM users WHERE role='team_admin' AND id=?"
                        + (" AND is_active=1 AND deleted_at IS NULL" if write else ''),
                        (team,),
                    ).fetchone():
                        raise PermissionError
                    if not version(db):
                        return jsonify(error='Nómina no instalada / 工资模块尚未安装'), 503
                    result = fn(db, team, data, **kw)
                    response = result if isinstance(result, Response) else jsonify(portable(result))
                    if write:
                        db.commit()
                    return response
                except PermissionError:
                    return jsonify(error='Acceso denegado / 无权访问'), 403
                except calc.Conflict as exc:
                    return jsonify(error=str(exc) or 'Estado incompatible / 状态冲突'), 409
                except (TypeError, KeyError, ValueError, OverflowError):
                    return jsonify(error='Revise los datos / 请检查输入'), 400
                except LookupError:
                    return jsonify(error='No disponible / 记录不存在'), 404
                finally:
                    if write:
                        db.rollback()

        return wrap

    @route('rates', ('GET', 'POST'))
    def rates(db, team, data):
        if request.method == 'POST':
            sid = label(data['stage_id'])
            cc = data['country']
            day = data['effective_from']
            calc.calendar_day(day)
            if not db.execute("SELECT id FROM case_stages WHERE team_id=? AND id=?", (team, sid)).fetchone():
                raise PermissionError
            calc.upsert(
                db,
                'payroll_daily_rates',
                dict(
                    id=uuid4().hex,
                    team_id=team,
                    stage_id=sid,
                    country=cc,
                    currency=calc.CURRENCY[cc],
                    effective_from=day,
                    daily_base_micros=integer(data['daily_base_micros']),
                    updated_at=datetime.utcnow(),
                    updated_by=g.user['id'],
                ),
                'team_id,stage_id,country,effective_from',
                {'id'},
            )
        return dict(
            rates=[
                dict(r)
                for r in db.execute(
                    """SELECT d.*,s.code AS stage_code,c.code AS client_code
            FROM payroll_daily_rates d JOIN case_stages s ON s.team_id=d.team_id AND s.id=d.stage_id
            LEFT JOIN case_clients c ON c.team_id=s.team_id AND c.id=s.client_id WHERE d.team_id=? ORDER BY effective_from DESC""",
                    (team,),
                ).fetchall()
            ]
        )

    @route('fx-rates', ('GET', 'POST'))
    def fx(db, team, data):
        if request.method == 'POST':
            src, dst = data['from_currency'], data['to_currency']
            rate = integer(data['rate_micros'])
            require(rate > 0 and re.fullmatch('[A-Z]{3}', src) and dst in calc.CURRENCY.values())
            calc.upsert(
                db,
                'payroll_fx_rates',
                dict(
                    id=uuid4().hex,
                    team_id=team,
                    from_currency=src,
                    to_currency=dst,
                    rate_micros=rate,
                    updated_by=g.user['id'],
                    updated_at=datetime.utcnow(),
                ),
                'team_id,from_currency,to_currency',
                {'id'},
            )
        return dict(
            rates=[
                dict(r)
                for r in db.execute(
                    'SELECT * FROM payroll_fx_rates WHERE team_id=? ORDER BY from_currency,to_currency',
                    (team,),
                ).fetchall()
            ]
        )

    @route('periods', ('GET', 'POST'))
    def periods(db, team, data):
        if request.method == 'GET':
            return dict(
                periods=[
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM payroll_periods WHERE team_id=? ORDER BY date_to DESC", (team,)
                    ).fetchall()
                ],
                can_export=can_export(db, team),
            )
        cycle, lo, hi = data['cycle_type'], data['date_from'], data['date_to']
        key = calc.period_key(cycle, lo, hi)
        row = db.execute(
            'SELECT id FROM payroll_periods WHERE team_id=? AND cycle_type=? AND date_from=? AND date_to=?',
            (team, cycle, lo, hi),
        ).fetchone()
        if row:
            return period(db, team, row['id'])
        pid = uuid4().hex
        now = datetime.utcnow()
        db.execute(
            """INSERT INTO payroll_periods(id,team_id,cycle_type,period_key,date_from,date_to,created_by,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (pid, team, cycle, key, lo, hi, g.user['id'], now, now),
        )
        calc.recalculate(db, period(db, team, pid))
        return period(db, team, pid)

    @route('periods/<pid>/recalculate', ('POST',))
    def recalc(db, team, data, pid):
        calc.recalculate(db, period(db, team, pid))
        return dict(ok=True)

    @route('periods/<pid>')
    def overview(db, team, data, pid):
        return reports.report(db, period(db, team, pid), request.args, can_export(db, team))

    @route('periods/<pid>/export')
    def export(db, team, data, pid):
        if not can_export(db, team):
            raise PermissionError
        return reports.sheet(reports.report(db, period(db, team, pid), request.args, True))

    @route('entries/<eid>', ('GET', 'PUT'))
    def entry(db, team, data, eid):
        if request.method == 'PUT':
            edit(db, team, eid, data)
        return reports.detail(db, team, eid)

    @route('entries/status', ('POST',))
    def status(db, team, data):
        return transition(db, team, data)

    @app.get('/api/staff-portal/payroll')
    @app.get('/api/staff-portal/payroll/<eid>')
    @login_required
    def portal_payroll(eid=None):
        db = get_db()
        uid = g.user['id']
        if g.user['role'] != 'staff_member' or g.user['must_change_password'] or not eligible(db, uid):
            return jsonify(error='Acceso denegado'), 403
        if not version(db):
            return jsonify(error='Nómina no instalada'), 503
        p = next(iter(payroll_people(db, portal_user=uid).values()), None)
        if not p:
            return jsonify(error='Acceso denegado'), 403
        try:
            result = (
                reports.detail(db, p['team_id'], eid, p)
                if eid
                else dict(entries=reports.entries(db, p['team_id'], person=p))
            )
            return jsonify(portable(result))
        except LookupError:
            return jsonify(error='No disponible'), 404
