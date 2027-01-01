"""Explicit registration. All payroll mutations serialize on the actor and team."""

from auth.session import actor_lock_ids, verify_actor
from datetime import datetime
from functools import wraps
import re
from uuid import uuid4
from flask import g, jsonify, request, Response

import business_policy
from cases.analytics import portable
from cases.rules import require, integer, label
from database.locks import lock_users
from staff.accounts import eligible
from staff.directory import leaders
from staff.attribution import payroll_people
from core.spreadsheet import InvalidSheet
from . import calc, reports, rates as bases


def version(db):
    return (
        db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='payroll'").fetchone()['v']
        == 4
    )


def write_ruling(db, team, pid, day, ruling, uid, now, custom_base_micros=None):
    if ruling != 'half':
        custom_base_micros = None
    installed = version(db)
    if custom_base_micros is not None:
        require(installed)
        records, _ = calc.ledger(db, team, dict(date_from=day, date_to=day), employee(db, team, pid), as_of=day)
        integer(custom_base_micros, records[0]['items'][0]['rate_micros'])
    if installed:
        db.execute(
            """INSERT INTO payroll_unbind_rulings
            (id,team_id,profile_id,work_date_ve,ruling,ruled_by,ruled_at,custom_base_micros) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(team_id,profile_id,work_date_ve) DO UPDATE SET ruling=excluded.ruling,
            custom_base_micros=excluded.custom_base_micros, ruled_by=excluded.ruled_by,ruled_at=excluded.ruled_at""",
            (uuid4().hex, team, pid, day, ruling, uid, now, custom_base_micros),
        )


def can_export(db, team):
    return (
        g.user['role'] == 'admin' or business_policy.allowed(business_policy.load(db, team), 'export') is True
    )


def employee(db, team, pid):
    found = payroll_people(db, team).get(label(pid))
    if not found:
        raise LookupError
    return found


def selection():
    return calc.selected(request.args, calc.today())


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
                    if path == 'rates/import':
                        data = request.form.to_dict()
                    else:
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
                        lock_users(db, *actor_lock_ids(g.user), team)
                        if not verify_actor(db, g.user, role=role):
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
                except InvalidSheet as exc:
                    return exc.response()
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
            if not db.execute(
                '''SELECT s.id FROM case_stages s LEFT JOIN case_clients c ON c.team_id=s.team_id AND c.id=s.client_id
                   WHERE s.team_id=? AND s.id=? AND s.is_active AND (s.client_id IS NULL OR c.is_active)''',
                (team, sid),
            ).fetchone():
                raise PermissionError
            bases.save(db, team, g.user['id'], sid, cc, day, data['daily_base_micros'])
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

    @route('rates/template')
    def rate_template(db, team, data):
        if not can_export(db, team):
            raise PermissionError
        return bases.template(db, team)

    @route('rates/import', ('POST',))
    def rate_import(db, team, data):
        return bases.import_sheet(db, team, g.user['id'], request.files.get('file'))

    @route('periods')
    def periods(db, team, data):
        today = calc.today()
        return dict(
            periods=calc.periods(request.args.get('cycle', 'weekly'), today),
            today=today.isoformat(),
            can_export=can_export(db, team),
        )

    @route('report')
    def overview(db, team, data):
        return reports.report(db, team, selection(), request.args, can_export(db, team))

    @route('export')
    def export(db, team, data):
        if not can_export(db, team):
            raise PermissionError
        return reports.sheet(reports.report(db, team, selection(), request.args, True, include_days=True))

    @route('employees/<profile_id>/days')
    def days(db, team, data, profile_id):
        person = employee(db, team, profile_id)
        period = selection()
        # Rank candidates must see the whole team's comparison set.
        records, _ = calc.ledger(db, team, period)
        return dict(period=period, **next(r for r in records if r['entry']['profile_id'] == person['id']))

    @route('marks', ('PUT',))
    def mark(db, team, data):
        person = employee(db, team, data['profile_id'])
        pid = person['id']
        day = data['work_date_ve']
        require(calc.calendar_day(day) <= calc.today())
        require(
            set(data)
            <= {
                'team_id',
                'profile_id',
                'work_date_ve',
                'attendance',
                'rank_type',
                'rank_bonus_micros',
                'acta_halves',
            }
        )
        old = db.execute(
            'SELECT * FROM payroll_daily_marks WHERE team_id=? AND profile_id=? AND work_date_ve=?',
            (team, pid, day),
        ).fetchone()
        prior = dict(old) if old else {}
        # Editing just ACTA or rank must not silently undo an automatic absence.
        if 'attendance' not in data and not prior:
            records, _ = calc.ledger(db, team, dict(date_from=day, date_to=day), person)
            prior['attendance'] = records[0]['items'][0]['attendance']
        attendance = data.get('attendance', prior.get('attendance', 'present'))
        rank = data.get('rank_type', prior.get('rank_type', ''))
        require(attendance in ('present', 'off', 'absent') and rank in ('', 'top1', 'top2'))
        halves = integer(data.get('acta_halves', prior.get('acta_halves', 0)), 2**31 - 1)
        bonus = 0
        if rank:
            records, _ = calc.ledger(db, team, dict(date_from=day, date_to=day), person)
            item = records[0]['items'][0]
            bonus = item[rank + '_micros'] if 'rank_type' in data else prior['rank_bonus_micros']
        bonus = integer(data.get('rank_bonus_micros', bonus))
        require(rank or not bonus)
        db.execute(
            '''INSERT INTO payroll_daily_marks(team_id,profile_id,work_date_ve,attendance,rank_type,
            rank_bonus_micros,acta_halves,updated_by,updated_at) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(team_id,profile_id,work_date_ve) DO UPDATE SET attendance=excluded.attendance,
            rank_type=excluded.rank_type,rank_bonus_micros=excluded.rank_bonus_micros,
            acta_halves=excluded.acta_halves,updated_by=excluded.updated_by,updated_at=excluded.updated_at''',
            (team, pid, day, attendance, rank, bonus, halves, g.user['id'], datetime.utcnow()),
        )
        for cycle in ('weekly', 'semimonthly'):
            calc.ledger(db, team, calc.period(cycle, calc.calendar_day(day)), person)
        return dict(ok=True)

    @route('stage-settings', ('GET', 'PUT'))
    def stage_settings(db, team, data):
        if request.method == 'PUT':
            sid, cc = label(data['stage_id']), data['country']
            require(cc in calc.CURRENCY)
            if not db.execute(
                '''SELECT 1 FROM case_stages s JOIN case_clients c ON c.id=s.client_id
                  AND c.team_id=s.team_id WHERE s.team_id=? AND s.id=? AND s.is_active AND c.is_active''',
                (team, sid),
            ).fetchone():
                raise PermissionError
            db.execute(
                '''INSERT INTO payroll_stage_settings(team_id,stage_id,country,top1_micros,top2_micros,
               points_weight_hundredths,updated_by,updated_at) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(team_id,stage_id,country) DO UPDATE SET top1_micros=excluded.top1_micros,
               top2_micros=excluded.top2_micros,points_weight_hundredths=excluded.points_weight_hundredths,
               updated_by=excluded.updated_by,updated_at=excluded.updated_at''',
                (
                    team,
                    sid,
                    cc,
                    integer(data['top1_micros']),
                    integer(data['top2_micros']),
                    integer(data['points_weight_hundredths'], 2**31 - 1),
                    g.user['id'],
                    datetime.utcnow(),
                ),
            )
        return dict(
            settings=[
                dict(r)
                for r in db.execute(
                    '''SELECT stage_id,country,top1_micros,top2_micros,
                points_weight_hundredths FROM payroll_stage_settings WHERE team_id=?''',
                    (team,),
                ).fetchall()
            ]
        )

    @route('lead-configs', ('GET', 'PUT'))
    def lead_configs(db, team, data):
        if request.method == 'PUT':
            lid = integer(data['lead_id'], 2**31 - 1)
            cc, cycle, day = data['country'], data['cycle_type'], data['effective_from']
            calc.calendar_day(day)
            require(cc in calc.CURRENCY and cycle in ('weekly', 'semimonthly'))
            mode = data.get('pay_mode', 'points')
            require(mode in ('points', 'protected'))
            target = 0 if mode == 'protected' else integer(data['daily_points_target_hundredths'], 2**31 - 1)
            require(mode == 'protected' or target > 0)
            if lid not in {r['id'] for r in leaders(db, team)}:
                raise PermissionError
            db.execute(
                '''INSERT INTO payroll_lead_configs(team_id,lead_id,country,cycle_type,effective_from,
                pay_mode,daily_points_target_hundredths,period_base_micros,updated_by,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(team_id,lead_id,country,cycle_type,effective_from) DO UPDATE SET
                pay_mode=excluded.pay_mode,daily_points_target_hundredths=excluded.daily_points_target_hundredths,
                period_base_micros=excluded.period_base_micros,updated_by=excluded.updated_by,updated_at=excluded.updated_at''',
                (
                    team,
                    lid,
                    cc,
                    cycle,
                    day,
                    mode,
                    target,
                    integer(data['period_base_micros']),
                    g.user['id'],
                    datetime.utcnow(),
                ),
            )
        return dict(
            leaders={str(r["id"]): r["username"] for r in leaders(db, team)},
            configs=[
                dict(r)
                for r in db.execute(
                    '''SELECT lead_id,country,cycle_type,effective_from,pay_mode,
            daily_points_target_hundredths,period_base_micros FROM payroll_lead_configs
            WHERE team_id=? ORDER BY effective_from DESC''',
                    (team,),
                ).fetchall()
            ],
        )

    def check_lead(db, team, lid, configured):
        if lid in {r['id'] for r in leaders(db, team)}:
            return
        if not db.execute(
            "SELECT 1 FROM users WHERE id=? AND team_creator_id=? AND role='data_agent'", (lid, team)
        ).fetchone():
            raise PermissionError
        if not configured and not any(p['lead_id'] == lid for p in payroll_people(db, team).values()):
            raise PermissionError

    @route('leads/<int:lead_id>/days')
    def lead_days(db, team, data, lead_id):
        integer(lead_id, 2**31 - 1)
        period = selection()
        configs, marks = calc.lead_inputs(db, team, period, lead_id)
        check_lead(db, team, lead_id, configs)
        country = request.args.get('country', '')
        require(not country or country in calc.CURRENCY)
        starts = [
            r['effective_from']
            for (_, cc), r in configs.items()
            if r['pay_mode'] == 'protected' and (not country or cc == country)
        ]
        today = calc.today().isoformat()
        return dict(
            period=period,
            items=[
                dict(
                    work_date_ve=day,
                    attendance=marks.get((lead_id, day), 'present'),
                    payable=any(start <= day <= today for start in starts),
                    editable=day <= today,
                )
                for day in calc.lead_calendar(period)
            ],
        )

    @route('lead-marks', ('PUT',))
    def lead_mark(db, team, data):
        lid = integer(data['lead_id'], 2**31 - 1)
        day, attendance = data['work_date_ve'], data['attendance']
        require(calc.calendar_day(day) <= calc.today() and attendance in calc.LEAD_HALVES)
        configured = db.execute(
            'SELECT 1 FROM payroll_lead_configs WHERE team_id=? AND lead_id=? AND effective_from<=?',
            (team, lid, day),
        ).fetchone()
        check_lead(db, team, lid, configured)
        db.execute(
            """INSERT INTO payroll_lead_daily_marks(team_id,lead_id,work_date_ve,attendance,updated_by,updated_at)
               VALUES (?,?,?,?,?,?) ON CONFLICT(team_id,lead_id,work_date_ve) DO UPDATE SET
               attendance=excluded.attendance, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (team, lid, day, attendance, g.user['id'], datetime.utcnow()),
        )
        return dict(ok=True)

    @route('rulings', ('PUT',))
    def rule_day(db, team, data):
        person = employee(db, team, data['profile_id'])
        day, ruling = data['work_date_ve'], data['ruling']
        calc.calendar_day(day)
        require(ruling in ('none', 'half', 'full'))
        records, _ = calc.ledger(db, team, dict(date_from=day, date_to=day), person)
        if not records[0]['items'][0]['unbound_today']:
            raise calc.Conflict('Sin desvinculación en esta fecha / 当天没有解绑记录')
        custom = data.get('custom_base_micros')
        require(custom is None or ruling == 'half')
        write_ruling(db,team,person['id'],day,ruling,g.user['id'],datetime.utcnow(),custom)
        return dict(ok=True)

    @route('adjustments', ('POST',))
    def adjust(db, team, data):
        person = employee(db, team, data['profile_id'])
        day, kind = data['work_date_ve'], data['kind']
        date = calc.calendar_day(day)
        require(date <= calc.today() and kind in ('allowance', 'deduction'))
        value = integer(data['amount_micros'])
        require(value > 0 and isinstance(data['reason'], str))
        reason = data['reason'].strip()
        require(1 <= len(reason) <= 200 and '\0' not in reason)
        key = uuid4().hex
        cc = person['country']
        db.execute(
            """INSERT INTO payroll_adjustments
            (id,team_id,profile_id,work_date_ve,kind,amount_micros,country,currency,reason,created_by,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                key,
                team,
                person['id'],
                day,
                kind,
                value,
                cc,
                calc.CURRENCY[cc],
                reason,
                g.user['id'],
                datetime.utcnow(),
            ),
        )
        # Reject overflow before committing an adjustment in either view.
        for cycle in ('weekly', 'semimonthly'):
            calc.ledger(db, team, calc.period(cycle, date), person)
        return dict(id=key)

    @route('adjustments/<aid>/void', ('POST',))
    def void(db, team, data, aid):
        row = db.execute('SELECT * FROM payroll_adjustments WHERE team_id=? AND id=?', (team, aid)).fetchone()
        if not row:
            raise LookupError
        if (
            db.execute(
                """UPDATE payroll_adjustments SET voided_by=?,voided_at=?
            WHERE team_id=? AND id=? AND voided_at IS NULL""",
                (g.user['id'], datetime.utcnow(), team, aid),
            ).rowcount
            != 1
        ):
            raise calc.Conflict
        return dict(ok=True)

    @app.get('/api/staff-portal/payroll')
    @login_required
    def portal_payroll():
        db = get_db()
        uid = g.user['id']
        if g.user['role'] != 'staff_member' or g.user['must_change_password'] or not eligible(db, uid):
            return jsonify(error='Acceso denegado'), 403
        if not version(db):
            return jsonify(error='Nómina no instalada'), 503
        p = next(iter(payroll_people(db, portal_user=uid).values()), None)
        if not p or set(request.args) - {'cycle', 'period', 'period_key', 'date_from', 'date_to'}:
            return jsonify(error='Acceso denegado'), 403
        try:
            today = calc.today()
            period = calc.selected(request.args, today)
            records, _ = calc.ledger(db, p['team_id'], period, p, portal=True)
            return jsonify(
                portable(dict(periods=calc.periods(period['cycle'], today), period=period, **records[0]))
            )
        except calc.Conflict:
            return jsonify(error='Moneda incompatible / 币种不一致'), 409
        except (ValueError, TypeError, OverflowError):
            return jsonify(error='Revise los datos / 请检查输入'), 400
