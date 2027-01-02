"""Team-scoped imports. All mutations serialize on the same team as policy edits."""

from auth.session import actor_lock_ids, verify_actor
from datetime import date, datetime, timezone
from functools import wraps
from hashlib import sha256
import json
import re
from uuid import uuid4

from flask import Response, g, jsonify, request
import business_policy
from core.spreadsheet import InvalidSheet
from core.time_utils import VE_TZ
from database.locks import lock_users
from staff.risk import StaffError
from . import clients, analytics, imports, parser, rules, stages
from .resolver import Resolver
from .rules import label, require


def safe_numbers(row):
    # JSON.parse must not round a BIGINT to the nearest JS Number.
    return {
        k: str(v) if k.endswith('_micros') and v is not None and abs(v) > 2**53 - 1 else v for k, v in row.items()
    }


class Conflict(Exception):
    pass


def one(db, team, table, uid):
    row = db.execute(f'SELECT * FROM {table} WHERE team_id=? AND id=?', (team, label(uid))).fetchone()
    if not row:
        raise PermissionError
    return dict(row)


def iso_day(value):
    require(isinstance(value, str) and date.fromisoformat(value).isoformat() == value)
    return value


def check_interval_version(db, team, client, spec, effective, previous, replacing=None):
    # The caller holds the team lock. Versions are immutable, so only the
    # newest saved version per key can be used as its explicit predecessor.
    pending = {(e['bucket'], e['country']) for e in spec['entries']}
    found = False
    rows = db.execute(
        """SELECT id,spec_json FROM case_rule_versions
           WHERE team_id=? AND coalesce(client_id,'')=? AND kind='bonus_tiers' AND archived_at IS NULL
           AND effective_from=? ORDER BY version DESC""",
        (team, client or '', effective),
    ).fetchall()
    for row in rows:
        saved = json.loads(row['spec_json'])
        if saved.get('mode') != 'interval':
            continue
        if row['id'] == previous:
            found = True
        overlap = pending.intersection((e['bucket'], e['country']) for e in saved['entries'])
        if overlap:
            # Replacing the newest owner consumes its keys before older versions.
            if row['id'] != replacing and (row['id'] != previous or saved == spec):
                raise rules.DuplicateInterval
            pending -= overlap
            if not pending:
                break
    if previous is not None and not found:
        raise rules.DuplicateInterval


def new_rule(db, team, client, kind, name, spec, minimum=1, effective=None, archived=False):
    version = db.execute(
        """SELECT coalesce(max(version),0)+1 AS v FROM case_rule_versions
        WHERE team_id=? AND coalesce(client_id,'')=? AND kind=?""",
        (team, client or '', kind),
    ).fetchone()['v']
    row = dict(
        id=uuid4().hex,
        team_id=team,
        client_id=client,
        kind=kind,
        name=label(name),
        version=max(minimum, version),
        spec_json=rules.encode(spec),
        effective_from=effective,
        created_by=g.user['id'],
        created_at=datetime.utcnow(),
        is_active=False,
    )
    if archived:
        row.update(archived_at=row['created_at'], archived_by=g.user['id'])
    imports.insert(db, 'case_rule_versions', [row])
    return row


IMPORT_TABLE = dict(assignment='case_assignments', repayment='case_repayments',
                    daily_summary='case_daily_summaries')


def daily_counts(batch, external):
    return dict(external_rows=external, invalid_rows=batch['error_rows'],
                matched_rows=batch['valid_rows'] - batch['unmatched_rows'] - external)


def file_import(db, team, body, commit):
    client = one(db, team, 'case_clients', body['client_id'])
    kind = body['kind']
    require(client['is_active'] and kind in parser.KIND_FIELDS)
    file = request.files['file']
    filename = label(file.filename.replace('\\', '/').split('/')[-1])
    data = file.read(parser.LIMIT + 1)
    digest = sha256(data).hexdigest()
    cid = client['id']
    if commit and (
        body.get('file_sha256', digest) != digest
        or db.execute(
            """SELECT id FROM case_import_batches
        WHERE team_id=? AND client_id=? AND kind=? AND file_sha256=? AND status='committed'""",
            (team, cid, kind, digest),
        ).fetchone()
    ):
        raise Conflict
    rid = body.get('rule_version_id')
    override = body.get('override', body.get('mapping', body.get('override_mapping')))
    if rid:
        require(override is None)
        version = one(db, team, 'case_rule_versions', rid)
        if version['kind'] != 'import_mapping' or version['client_id'] not in (cid, None):
            raise PermissionError
        if commit and version['archived_at']:
            raise Conflict
        spec = version['spec_json']
    elif override is None:
        active = db.execute(
            """SELECT id,spec_json FROM case_rule_versions WHERE team_id=?
            AND (client_id=? OR client_id IS NULL) AND kind='import_mapping' AND is_active=1
            ORDER BY client_id IS NULL LIMIT 1""",
            (team, cid),
        ).fetchone()
        rid, spec = (active['id'], active['spec_json']) if active else (None, {})
    else:
        spec = override
    spec = rules.validate('import_mapping', spec)
    now = datetime.utcnow()
    day = body.get('business_date') or now.replace(tzinfo=timezone.utc).astimezone(VE_TZ).date().isoformat()
    require(parser.stamp(day)[1] == day)
    batch = dict(
        id=uuid4().hex,
        team_id=team,
        client_id=cid,
        kind=kind,
        filename=filename,
        file_sha256=digest,
        business_date=day,
        created_at=now,
        created_by=g.user['id'],
        status='committed',
    )
    mapping, preview, rows, issues = imports.plan(db, batch, data, spec, client['currency'])
    counts = {k: v for k, v in batch.items() if k.endswith(('_rows', '_micros'))}
    if kind == 'daily_summary':
        counts.update(daily_counts(batch, sum(r['status'] == 'external' for r in rows)))
    if not commit:
        return jsonify(
            **safe_numbers(counts),
            preview=[safe_numbers(r) for r in preview],
            mapping=mapping,
            rule_version_id=rid,
            file_sha256=digest,
            business_date=day,
        )
    remember = body.get('remember_mapping', '0')
    require(remember in ('0', '1', 'true', 'false', True, False))
    remember = remember in ('1', 'true', True)
    if not rid or remember:
        rid = new_rule(db, team, cid, 'import_mapping', filename, mapping, archived=not remember)['id']
        if remember:
            db.execute('''UPDATE case_rule_versions SET is_active=FALSE
                        WHERE team_id=? AND client_id=? AND kind='import_mapping' AND is_active=TRUE''',
                       (team, cid))
            db.execute('UPDATE case_rule_versions SET is_active=TRUE WHERE team_id=? AND id=?', (team, rid))
    batch['rule_version_id'] = rid
    imports.insert(db, 'case_import_batches', [batch])
    imports.insert(db, IMPORT_TABLE[kind], rows)
    imports.insert(db, 'case_import_issues', issues)
    return jsonify(safe_numbers({**batch, **counts})), 201


def install(app, get_db, login_required):
    def route(path, methods=('POST',), readonly=False):
        def wrap(fn):
            @app.route(
                "/api/cases/" + path, methods=methods, endpoint=fn.__name__ + ("_item" if "<" in path else "")
            )
            @login_required
            @wraps(fn)
            def handler(**kwargs):
                db = get_db()
                uid, role = g.user['id'], g.user['role']
                write = not readonly and request.method in ('POST', 'PUT')
                try:
                    if role not in ('admin', 'team_admin'):
                        raise PermissionError
                    if role == 'team_admin' and not business_policy.case_access(db, uid):
                        raise PermissionError
                    body = request.get_json() if request.is_json and request.content_length else request.form
                    require(hasattr(body, 'get'))
                    raw = body.get('team_id', request.args.get('team_id', uid if role == 'team_admin' else 0))
                    require(type(raw) in (str, int) and re.fullmatch('[0-9]{1,10}', str(raw)))
                    team = int(raw)
                    team_args = request.args.getlist('team_id') + request.form.getlist('team_id')
                    if any(t != str(team) for t in team_args):
                        raise PermissionError
                    require(0 < team <= 2147483647)
                    if role == 'team_admin' and team != uid:
                        raise PermissionError
                    if (
                        db.execute(
                            "SELECT max(version) AS v FROM module_migrations WHERE module='cases'"
                        ).fetchone()['v']
                        != 6
                    ):
                        return jsonify(error='Módulo no instalado / 模块尚未安装'), 503
                    if write:
                        related = (
                            stages.checked_accounts(db, team, body) if path == 'account-stages/assign' else ()
                        )
                        if path == 'account-stages/import':
                            body = stages.plan(db, team, body, request.files.get('file'))
                            related = sorted(r['id'] for r in body['rows'])
                        if path == 'clients/import':
                            body = clients.parse(request.files.get('file'))
                        lock_users(db, *actor_lock_ids(g.user), team, *related)
                        if not verify_actor(db, g.user, role=role):
                            raise PermissionError
                    if write and role == 'team_admin' and not business_policy.case_access(db, team):
                        raise PermissionError
                    team_sql = "SELECT id FROM users WHERE id=? AND role='team_admin'"
                    if write:
                        team_sql += " AND is_active=1 AND deleted_at IS NULL"
                    if not db.execute(team_sql, (team,)).fetchone():
                        raise PermissionError
                    result = fn(db, team, body, **kwargs)
                    if write:
                        db.commit()
                    return result
                except InvalidSheet as exc:
                    return exc.response()
                except PermissionError:
                    return jsonify(error='Acceso denegado / 无权访问'), 403
                except rules.DuplicateInterval:
                    return jsonify(error=(
                        'No se permiten dos reglas para el mismo cliente, etapa, país del empleado y fecha de vigencia. '
                        'Cambie el cliente, la etapa o el país del empleado. / '
                        '同甲方、同阶段、同员工国家、同生效日期不可保存两套规则，请修改甲方、阶段或员工国家中的至少一项'
                    )), 409
                except (Conflict, stages.Conflict):
                    return jsonify(error='Registro duplicado o en conflicto / 重复或存在关联记录'), 409
                except StaffError:
                    return jsonify(error='Identidad no disponible / 证件处理不可用'), 503
                except (ValueError, TypeError, KeyError, OverflowError, RecursionError, StopIteration):
                    return (
                        jsonify(error='Revise los campos, el archivo y la regla / 请检查输入、文件及规则'),
                        400,
                    )
                finally:
                    db.rollback()

            return fn

        return wrap

    def report(db, team, details=False):
        cid = one(db, team, 'case_clients', request.args['client_id'])['id']
        return analytics.performance(db, team, cid, request.args, datetime.utcnow(), details=details)

    @route('stages', ('GET', 'POST'))
    @route('stages/<sid>', ('PUT',))
    def case_stages(db, team, body, sid=None):
        if request.method in ('GET', 'HEAD'):
            cid = request.args.get('client_id')
            if cid is not None:
                one(db, team, 'case_clients', cid)
            include = request.args.get('include_inactive', 'true').lower() not in ('0', 'false')
            return jsonify(stages=stages.dictionary(db, team, cid, include))
        old = one(db, team, 'case_stages', sid) if sid else {}
        key = stages.save(db, team, g.user['id'], body, old)
        return jsonify(one(db, team, 'case_stages', key)), 200 if sid else 201

    @route('account-stages', ('GET',))
    def case_accounts(db, team, body):
        return jsonify(accounts=stages.accounts(db, team, request.args))

    @route('account-stages/<int:account_id>/history', ('GET',))
    def case_stage_history(db, team, body, account_id):
        require(0 < account_id < 2**31)
        return jsonify(history=stages.history(db, team, account_id))

    @route('account-stages/export', ('GET',))
    def case_stage_export(db, team, body):
        return stages.export_sheet(db, team, request.args)

    @route('account-stages/import')
    def case_stage_import(db, team, body):
        return jsonify(stages.import_sheet(db, team, g.user['id'], body))

    @route('account-stages/assign')
    def case_stage_assign(db, team, body):
        return jsonify(stages.assign(db, team, g.user['id'], body))

    @route('performance', ('GET',))
    def case_performance(db, team, body):
        return jsonify(analytics.portable(report(db, team)))

    @route('performance/details', ('GET',))
    def case_details(db, team, body):
        result = report(db, team, True)
        return jsonify(analytics.portable({k: result[k] for k in ('daily', 'sources')}))

    @route('performance/export', ('GET',))
    def case_performance_export(db, team, body):
        fmt = request.args.get('format', 'csv')
        require(fmt in ('csv', 'xlsx'))
        if fmt == 'xlsx':
            from .export_xlsx import workbook
            result = report(db, team, True)
            code = re.sub('[^a-zA-Z0-9_-]', '_', result['client']['code'])
            name = f"rendimiento_{code}_{result['date_from']}_{result['date_to']}.xlsx"
            return Response(workbook(result),
                            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                            headers={'Content-Disposition': f'attachment; filename="{name}"', 'Cache-Control': 'no-store'})
        data = analytics.csv_export(report(db, team))
        return Response(
            data,
            mimetype='text/csv',
            headers={
                'Content-Disposition': 'attachment; filename="performance.csv"',
                'Cache-Control': 'no-store',
            },
        )

    @route('clients/import-template', ('GET',))
    def case_client_template(db, team, body):
        return clients.template()

    @route('clients/import')
    def case_client_import(db, team, body):
        return jsonify(clients.apply(db, team, g.user['id'], body)), 201

    @route('clients', ('GET', 'POST'))
    @route('clients/<cid>', ('PUT',))
    def case_clients(db, team, body, cid=None):
        if request.method in ('GET', 'HEAD'):
            now = datetime.utcnow()
            return jsonify(
                clients=[
                    dict(r)
                    for r in db.execute(
                        """SELECT c.*,
                        (SELECT count(DISTINCT h.account_id) FROM case_account_stages h
                         JOIN case_stages s ON s.team_id=h.team_id AND s.id=h.stage_id
                         JOIN users u ON u.id=h.account_id AND u.team_creator_id=h.team_id
                         WHERE h.team_id=c.team_id AND s.client_id=c.id AND h.started_at<=?
                         AND (h.ended_at IS NULL OR h.ended_at>?) AND u.role='team_member'
                         AND u.is_active=1 AND u.deleted_at IS NULL) AS active_account_count,
                        (SELECT count(*) FROM case_import_batches b
                         WHERE b.team_id=c.team_id AND b.client_id=c.id) AS batch_count
                        FROM case_clients c WHERE c.team_id=? ORDER BY c.code""", (now, now, team)
                    ).fetchall()
                ]
            )
        old = one(db, team, 'case_clients', cid) if cid else {}
        values = {k: label(body.get(k, old.get(k))) for k in ('code', 'name', 'country', 'currency')}
        require(re.fullmatch('[A-Za-z]{3}', values['currency']))
        values['currency'] = values['currency'].upper()
        require(
            re.fullmatch('[A-Za-z]{2}', values['country']) and re.fullmatch('[A-Z]{3}', values['currency'])
        )
        active = body.get('is_active', bool(old.get('is_active', True)))
        require(type(active) is bool)
        if db.execute(
            "SELECT id FROM case_clients WHERE team_id=? AND code=? AND id<>?",
            (team, values['code'], cid or ''),
        ).fetchone():
            raise Conflict
        now = datetime.utcnow()
        if cid:
            if values['currency'] != old['currency'] or values['country'] != old['country']:
                raise Conflict
            db.execute(
                'UPDATE case_clients SET code=?, name=?, is_active=?, updated_at=? WHERE team_id=? AND id=?',
                (values['code'], values['name'], active, now, team, cid),
            )
        else:
            cid = uuid4().hex
            imports.insert(
                db,
                'case_clients',
                [
                    dict(
                        values,
                        id=cid,
                        team_id=team,
                        created_at=now,
                        updated_at=now,
                        created_by=g.user['id'],
                        is_active=active,
                    )
                ],
            )
            initial = body.get('stages', [])
            require(isinstance(initial, list))
            for stage in initial:
                require(isinstance(stage, dict) and set(stage) <= {'code', 'name', 'sort_order'})
                stages.save(db, team, g.user['id'], dict(stage, client_id=cid), {})
        return jsonify(one(db, team, 'case_clients', cid)), 200 if old else 201

    @route('bonus-overrides', ('GET', 'POST'))
    def case_overrides(db, team, body):
        if request.method != 'POST':
            args = request.args
            cid = args.get('client_id')
            if cid:
                one(db, team, 'case_clients', cid)
            lo = iso_day(args.get('date_from', '0001-01-01'))
            hi = iso_day(args.get('date_to', '9999-12-31'))
            require(lo <= hi)
            return jsonify(overrides=analytics.overrides(db, team, cid, lo, hi, args.get('include_inactive') == '1'))
        client = one(db, team, 'case_clients', body['client_id'])
        require(client['is_active'])
        day = iso_day(body['work_date_ve'])
        bucket = body.get('bucket', '')
        require(bucket == '' or stages.valid_code(bucket))
        reduction = rules.integer(body['reduction_bps'], 10000)
        reason = body.get('reason', '')
        require(reduction and isinstance(reason, str) and len(reason) <= 200)
        key = (team, client['id'], day, bucket)
        old = db.execute("""SELECT id FROM case_bonus_day_overrides WHERE team_id=? AND client_id=?
                         AND work_date_ve=? AND lower(bucket)=lower(?) AND is_active=TRUE""", key).fetchone()
        actor, now = g.user['id'], datetime.utcnow()
        if old:
            db.execute("""UPDATE case_bonus_day_overrides SET reduction_bps=?, reason=?, updated_by=?, updated_at=?
                         WHERE team_id=? AND id=?""", (reduction, reason, actor, now, team, old['id']))
            return jsonify(id=old['id'])
        uid = uuid4().hex
        imports.insert(db, 'case_bonus_day_overrides', [dict(
            id=uid, team_id=team, client_id=client['id'], work_date_ve=day, bucket=bucket,
            reduction_bps=reduction, reason=reason, created_by=actor, updated_by=actor,
            created_at=now, updated_at=now)])
        return jsonify(id=uid), 201

    @route('bonus-overrides/<oid>/deactivate')
    def deactivate_override(db, team, body, oid):
        one(db, team, 'case_bonus_day_overrides', oid)
        db.execute("""UPDATE case_bonus_day_overrides SET is_active=FALSE, updated_by=?, updated_at=?
                    WHERE team_id=? AND id=?""", (g.user['id'], datetime.utcnow(), team, oid))
        return jsonify(ok=True)

    @route('rules', ('GET', 'POST'))
    def case_rules(db, team, body):
        if request.method in ('GET', 'HEAD'):
            kind = request.args.get('kind')
            require(kind in (None, 'bonus_tiers', 'import_mapping', 'priority_scoring'))
            return jsonify(
                rules=[
                    dict(r)
                    for r in db.execute(
                        'SELECT * FROM case_rule_versions WHERE team_id=?'
                        + ('' if request.args.get('include_archived')=='1' else ' AND archived_at IS NULL')
                        + (' AND kind=?' if kind else '')
                        + ' ORDER BY created_at DESC', (team, kind) if kind else (team,)
                    ).fetchall()
                ]
            )
        cid = body.get('client_id') or None
        if cid and not one(db, team, 'case_clients', cid)['is_active']:
            return jsonify(error='Cliente inactivo / 甲方已停用'), 409
        spec = rules.validate(body['kind'], body.get('spec', body.get('spec_json')))
        effective = iso_day(body.get('effective_from', '2000-01-01')) if body['kind'] == 'bonus_tiers' else None
        activate = body.get('activate_new', False)
        require(type(activate) is bool)
        old = None
        if 'replace_version_id' in body:
            require('previous_version_id' not in body)
            old = one(db, team, 'case_rule_versions', body['replace_version_id'])
            require(old['kind'] == body['kind'])
            if old['archived_at']:
                raise Conflict
            activate = body.get('activate_new', old['is_active'])
        if spec.get('mode') == 'interval':
            check_interval_version(db, team, cid, spec, effective, body.get('previous_version_id'), body.get('replace_version_id'))
        if old:
            archive(db, team, old['id'])
        row = new_rule(db, team, cid, body['kind'], body['name'], spec, old['version']+1 if old else 1, effective)
        if activate:
            activate_rule(db, team, row)
            row['is_active'] = True
        return jsonify(row), 201

    def archive(db, team, rid):
        db.execute('''UPDATE case_rule_versions SET is_active=FALSE, archived_at=?, archived_by=?
                   WHERE team_id=? AND id=? AND archived_at IS NULL''', (datetime.utcnow(), g.user['id'], team, rid))

    @route('rules/<rid>/deactivate')
    def case_deactivate(db, team, body, rid):
        row = one(db, team, 'case_rule_versions', rid)
        db.execute('UPDATE case_rule_versions SET is_active=FALSE WHERE team_id=? AND id=?', (team, row['id']))
        return jsonify(ok=True)

    @route('rules/<rid>/archive')
    def case_archive(db, team, body, rid):
        row = one(db, team, 'case_rule_versions', rid)
        if row['is_active'] and body.get('deactivate') is not True:
            return jsonify(error='Desactive la regla primero / 请先停用规则'), 409
        archive(db, team, row['id'])
        return jsonify(ok=True)

    @route('rules/validate', readonly=True)
    def case_validate(db, team, body):
        spec = rules.validate(body['kind'], body.get('spec', body.get('spec_json')))
        result = dict(valid=True)
        if 'sample' in body:
            require(body['kind'] == 'bonus_tiers')
            result['bonus_micros'] = rules.simulate(spec, body['sample'])
            if spec.get('mode') == 'interval':
                result['bonus_currency'] = rules.BONUS_CURRENCY.get(str(body['sample'].get('country')))
        return jsonify(safe_numbers(result))

    @route('rules/<rid>/activate')
    def case_activate(db, team, body, rid):
        row = one(db, team, 'case_rule_versions', rid)
        if row['archived_at']:
            raise Conflict
        activate_rule(db, team, row)
        return jsonify(ok=True)

    def activate_rule(db, team, row):
        # The team lock serializes the read / compare / activate sequence.
        scope = (team, row['client_id'] or '', row['kind'], row['id'])
        where = "team_id=? AND coalesce(client_id,'')=? AND kind=? AND id<>? AND is_active=TRUE"
        if row['kind'] == 'bonus_tiers':
            where += ' AND effective_from=?'
            scope += (row['effective_from'],)
        spec = json.loads(row['spec_json']) if row['kind'] == 'bonus_tiers' else {}
        if spec.get('mode') == 'interval':
            targets = {(e['bucket'], e['country']) for e in spec['entries']}
            active = db.execute('SELECT id,spec_json FROM case_rule_versions WHERE ' + where, scope)
            for other in active.fetchall():
                saved = json.loads(other['spec_json'])
                if saved.get('mode') != 'interval' or any(
                    (e['bucket'], e['country']) in targets for e in saved['entries']
                ):
                    db.execute('UPDATE case_rule_versions SET is_active=FALSE WHERE team_id=? AND id=?',
                               (team, other['id']))
        else:
            db.execute('UPDATE case_rule_versions SET is_active=FALSE WHERE ' + where, scope)
        db.execute('UPDATE case_rule_versions SET is_active=TRUE WHERE team_id=? AND id=?', (team, row['id']))

    @route('imports/headers', readonly=True)
    def case_headers(db, team, body):
        file = request.files['file']
        spec = {}
        if body.get('sheet_name'):
            spec['sheet_name'] = label(body['sheet_name'])
        if body.get('header_row'):
            require(re.fullmatch('[0-9]{1,5}', body['header_row']))
            spec['header_row'] = int(body['header_row'])
            require(1 <= spec['header_row'] <= 50000)
        case_aliases = None
        if body.get('rule_version_id'):
            version = one(db, team, 'case_rule_versions', body['rule_version_id'])
            require(version['kind'] == 'import_mapping')
            saved = rules.validate('import_mapping', version['spec_json'])
            case_aliases = saved.get('columns', {}).get(parser.anchor(body.get('kind')))
        response = jsonify(parser.headers(
            file.read(parser.LIMIT + 1), file.filename, spec, body.get('kind') or None, case_aliases
        ))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @route('imports/preview', readonly=True)
    def case_preview(db, team, body):
        return file_import(db, team, body, False)

    @route('imports/commit')
    def case_commit(db, team, body):
        return file_import(db, team, body, True)

    @route('imports', ('GET',))
    @route('imports/<bid>', ('GET',))
    def case_batches(db, team, body, bid=None):
        # Preserve the original batch counts after manual resolution and voids.
        external = {r['batch_id']: r['n'] for r in db.execute(
            '''SELECT s.batch_id,count(*) AS n FROM case_daily_summaries s
               WHERE s.team_id=? AND s.staff_profile_id IS NULL AND NOT EXISTS (
                   SELECT 1 FROM case_import_issues i WHERE i.team_id=s.team_id AND i.id=s.id)'''
            + (' AND s.batch_id=?' if bid else '') + ' GROUP BY s.batch_id',
            (team, bid) if bid else (team,)).fetchall()}

        def summary(batch):
            if batch['kind'] == 'daily_summary':
                batch.update(daily_counts(batch, external.get(batch['id'], 0)))
            return safe_numbers(batch)

        if not bid:
            return jsonify(
                batches=[
                    summary(dict(r))
                    for r in db.execute(
                        'SELECT * FROM case_import_batches WHERE team_id=? ORDER BY created_at DESC', (team,)
                    ).fetchall()
                ]
            )
        batch = one(db, team, 'case_import_batches', bid)
        issues = db.execute(
            'SELECT * FROM case_import_issues WHERE team_id=? AND batch_id=? ORDER BY row_num', (team, bid)
        ).fetchall()
        return jsonify(batch=summary(batch), issues=[dict(i) for i in issues])

    @route('imports/<bid>/void')
    def case_void(db, team, body, bid):
        batch = one(db, team, 'case_import_batches', bid)
        reason = label(body['void_reason'])
        if batch['status'] != 'committed':
            raise Conflict
        now = datetime.utcnow()
        if batch['kind'] == 'daily_summary':
            db.execute(
                "UPDATE case_daily_summaries SET status='voided',updated_at=? WHERE team_id=? AND batch_id=?",
                (now, team, bid),
            )
        elif batch['kind'] == 'assignment':
            if db.execute(
                """SELECT 1 FROM case_repayments r JOIN case_assignments a ON a.id=r.assignment_id
                WHERE a.team_id=? AND a.batch_id=? AND r.match_status<>'voided' LIMIT 1""",
                (team, bid),
            ).fetchone():
                raise Conflict
            db.execute(
                "UPDATE case_assignments SET status='voided',updated_at=? WHERE team_id=? AND batch_id=?",
                (now, team, bid),
            )
        else:
            db.execute(
                "UPDATE case_repayments SET match_status='voided' WHERE team_id=? AND batch_id=?", (team, bid)
            )
        db.execute(
            """UPDATE case_import_batches SET status='voided',voided_at=?,voided_by=?,void_reason=?
            WHERE team_id=? AND id=?""",
            (now, g.user['id'], reason, team, bid),
        )
        return jsonify(ok=True)

    @route('issues/<iid>/resolve')
    def case_resolve(db, team, body, iid):
        issue = one(db, team, 'case_import_issues', iid)
        batch = one(db, team, 'case_import_batches', issue['batch_id'])
        if (
            issue['resolved_at']
            or not issue['issue_code'].startswith('unmatched_')
            or batch['status'] != 'committed'
        ):
            raise Conflict
        now = datetime.utcnow()
        payment = batch['kind'] == 'repayment'
        row = one(db, team, IMPORT_TABLE[batch['kind']], iid)
        if batch['kind'] == 'daily_summary':
            if row['status'] != 'unmatched_staff' or row['batch_id'] != batch['id']:
                raise Conflict
            at = row['work_date_ve']
        elif not payment:
            at = row['assigned_date']
        elif (issue['detail'] or '').endswith(':date_only'):
            at = row['paid_date_ve']
        else:
            at = datetime.fromisoformat(str(row['paid_at_utc']))
        owner = Resolver(db, team).resolve(label(body.get('staff_number')), at, number_only=True)
        if not owner:
            raise PermissionError
        args = (owner['staff_profile_id'], owner['lead_id'], team, iid)
        if batch['kind'] == 'daily_summary':
            db.execute(
                '''UPDATE case_daily_summaries SET status='matched',updated_at=?,
                   staff_profile_id=?,lead_id=? WHERE team_id=? AND id=?''', (now, *args))
        elif payment:
            aid = row['assignment_id']
            if not aid:
                source = db.execute(
                    """SELECT id FROM case_assignments WHERE team_id=? AND client_id=? AND
                    external_case_id=? AND assigned_date<=? AND status<>'voided' ORDER BY assigned_date DESC LIMIT 1""",
                    (team, row['client_id'], row['external_case_id'], row['paid_date_ve']),
                ).fetchone()
                if not source:
                    raise Conflict
                aid = source['id']
            db.execute(
                """UPDATE case_repayments SET match_status='matched',assignment_id=?,account_id=NULL,
                staff_profile_id=?,lead_id=? WHERE team_id=? AND id=?""",
                (aid, *args),
            )
        else:
            db.execute(
                """UPDATE case_assignments SET status='active',updated_at=?,account_id=NULL,
                staff_profile_id=?,lead_id=? WHERE team_id=? AND id=?""",
                (now, *args),
            )
        db.execute(
            "UPDATE case_import_issues SET resolved_at=?,resolved_by=? WHERE team_id=? AND id=?",
            (now, g.user['id'], team, iid),
        )
        return jsonify(ok=True)
