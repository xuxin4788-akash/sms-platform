from flask import g, request, jsonify
from core.http_utils import date_range_params, pagination_params
from core.time_utils import ve_day_utc_bounds
from database.core import translate
import re
import business_policy
import infinity_archive
from types import SimpleNamespace


def install(app, deps):
    _export_filename = deps._export_filename
    _real_infin8linx_rows = deps._real_infin8linx_rows
    _record_scope_ids = deps._record_scope_ids
    _row_with_dates = deps._row_with_dates
    _scope_where = deps._scope_where
    _sms_report_source = deps._sms_report_source
    _team_scope_owner_id = deps._team_scope_owner_id
    _utc_to_ve = deps._utc_to_ve
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    has_page_permission = deps.has_page_permission
    login_required = deps.login_required

    @app.route('/api/records/filters', methods=['GET'])
    @login_required
    def records_filters_api():
        """Options for the team / account (sender) filter dropdowns used on the
        team-scoped pages. An optional team narrows the caller-visible accounts."""
        db = get_db()
        uid = g.user['id']
        role = g.user['role']
        teams = []
        accounts = []

        if role == 'admin':
            # teams: each team_admin unit (+ the admin account itself), accounts: all users
            team_rows = db.execute(
                "SELECT u.id, u.username, u.full_name FROM users u "
                "WHERE u.role='team_admin' ORDER BY u.full_name, u.username").fetchall()
            for t in team_rows:
                teams.append({'id': t['id'], 'label': (t['full_name'] or t['username'])})
            all_users = db.execute(
                "SELECT id, username, full_name, role FROM users "
                "WHERE is_active=1 AND role<>'staff_member' ORDER BY full_name, username").fetchall()
        else:
            # non-admin: only their own team unit
            if role == 'team_admin':
                owner = uid
            else:
                owner = _team_scope_owner_id(uid, role)
            if owner is not None:
                owner_row = db.execute(
                    "SELECT id, username, full_name FROM users WHERE id=?", (owner,)).fetchone()
                if owner_row:
                    teams.append({'id': owner, 'label': (owner_row['full_name'] or owner_row['username'])
                                  + (' (Equipo)' if role == 'team_admin' else '')})
                all_users = db.execute(
                    "SELECT id, username, full_name, role FROM users WHERE is_active=1 "
                    "AND role<>'staff_member' AND (id=? OR team_creator_id=?)", (owner, owner)).fetchall()
            else:
                all_users = db.execute(
                    "SELECT id, username, full_name, role FROM users WHERE id=?", (uid,)).fetchall()

        # Activity keeps the team picker intact and narrows only visible senders.
        selected = request.args.get('team', '').strip()
        if selected:
            members = set(_team_user_ids(selected)) if any(str(t['id']) == selected for t in teams) else set()
            all_users = [u for u in all_users if u['id'] in members]

        for u in all_users:
            accounts.append({
                'id': u['id'],
                'username': u['username'],
                'label': (u['full_name'] or u['username'])
                         + (' [' + (u['role'] or '') + ']' if u['role'] in ('admin', 'team_admin') else ''),
            })
        return jsonify({'teams': teams, 'accounts': accounts, 'role': role})


    @app.route('/api/sms/records', methods=['GET'])
    @login_required
    def list_sms_records():
        return _record_list('sms')


    def _record_query(channel):
        """Single filter and sort definition for count, paged rows and full CSV."""
        sms = channel == 'sms'
        uid, role = g.user['id'], g.user['role']
        where, params = _scope_where('r', uid, role, request.args.get('scope', '').strip())
        if any(k in request.args for k in ('team', 'sender', 'account')):
            ids = _record_scope_ids(uid, role)
            if ids is not None:
                placeholders = ','.join('?' * len(ids))
                where += f' AND r.created_by IN ({placeholders})' if ids else ' AND 1=0'
                params.extend(ids)
        lo, hi = ve_day_utc_bounds(*date_range_params())
        for condition, value in [('r.status = ?', request.args.get('status', '').strip()),
                                 ('r.created_at >= ?', lo), ('r.created_at < ?', hi)]:
            if value:
                where += ' AND ' + condition
                params.append(value)
        search = request.args.get('search', '').strip()
        if search:
            fields = ['r.contact_name', 'u.username']
            fields.extend(['r.phone', 'r.content'] if sms else ['r.recipient_email', 'r.subject'])
            where += ' AND (' + ' OR '.join(field + ' LIKE ?' for field in fields) + ')'
            params.extend([f'%{search}%'] * len(fields))
        source = f' r LEFT JOIN users u ON u.id=r.created_by WHERE {where}'
        order = ' ORDER BY r.created_at DESC, r.id DESC' + (', r.retry_index DESC' if sms else '')
        return source, params, order


    def _pg_sms_page(db, source, params, order, limit, offset):
        """Keep exact page numbers even when a concurrent insert shifts a cursor."""
        matches = f"""SELECT r.created_at,r.id,r.retry_index FROM {_sms_report_source()} {source}"""
        # A cursor is only a hint. Resolve its timestamp (including microseconds)
        # inside the authorized result. Ignore missing, stale and out-of-scope hints.
        hint = re.fullmatch(r'(after|before):(\d{1,10}):(\d{1,10})',
                            request.args.get('sms_cursor', ''), re.ASCII)
        if hint:
            after = hint[1] == 'after'
            key = '(r.created_at,r.id,r.retry_index)'
            boundary = '(b.created_at,b.id,b.retry_index)'
            comparison = '<' if after else '>'
            page_order = order if after else order.replace(' DESC', ' ASC')
            # Number of rows up to (after) or strictly before (before) the anchor.
            rank_op = '>=' if after else '>'
            rank = offset if after else offset + limit
            plan = f"""boundary AS (
                           SELECT * FROM matches WHERE id=? AND retry_index=? LIMIT 1
                       ), totals AS (
                           SELECT count(*) AS n, count(*) FILTER (WHERE {key} {rank_op} {boundary}) = ?
                                  AND count(r.created_at)=count(*) AND count(b.created_at)>0 AS valid
                           FROM matches r LEFT JOIN boundary b ON true
                       ), page AS (
                           SELECT r.* FROM matches r CROSS JOIN boundary b
                           WHERE {key} {comparison} {boundary} {page_order} LIMIT ?
                       )"""
            extra = [int(hint[2]), int(hint[3]), rank, limit]
        else:
            plan = ''
        while True:
            if not plan:
                plan = f"""totals AS (SELECT count(*) AS n,true AS valid FROM matches),
                           page AS (SELECT * FROM matches r {order} LIMIT ? OFFSET ?)"""
                extra = [limit, offset]
            sql = f"""WITH matches AS MATERIALIZED ({matches}), {plan}
                      SELECT totals.n AS report_total,totals.valid AS cursor_valid,r.*,
                             u.username AS sender_username,u.full_name AS sender_full_name,u.role AS sender_role
                      FROM totals LEFT JOIN page k ON true
                      LEFT JOIN LATERAL (
                          SELECT * FROM sms_attempts a
                          WHERE a.id=k.id AND a.retry_index=k.retry_index LIMIT 1
                      ) r ON true
                      LEFT JOIN users u ON u.id=r.created_by {order}"""
            rows = db.execute(sql, params + extra).fetchall()
            if rows[0]['cursor_valid']:
                break
            plan = ''
        total = rows[0]['report_total']
        for row in rows:
            row.pop('report_total')
            row.pop('cursor_valid')
        return ([] if rows[0]['id'] is None else rows), total


    def _record_list(channel):
        page, per_page, offset = pagination_params(max_per_page=500 if channel == 'sms' else 200)
        source, params, order = _record_query(channel)
        columns = 'SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name'
        dates = ('created_at', 'sent_at')
        if channel == 'sms':
            columns += ', u.role AS sender_role'
            dates += ('delivered_at', 'scheduled_at', 'dr_checked_at')
        db = get_db()
        if channel == 'sms' and db.db_type == 'postgres':
            rows, total = _pg_sms_page(db, source, params, order, per_page, offset)
        else:
            source = (' FROM sms_attempts' if channel == 'sms' else ' FROM email_records') + source
            total = db.execute('SELECT COUNT(*) AS total' + source, params).fetchone()['total']
            rows = db.execute(columns + source + order + ' LIMIT ? OFFSET ?', params + [per_page, offset]).fetchall()
        can_export = business_policy.user_actions(get_db(), g.user).get('export', True)
        if channel == 'email':
            can_export = (can_export and g.user['role'] in ('admin', 'team_admin')
                          and has_page_permission(g.user, 'email-records-team'))
        return jsonify(records=[_row_with_dates(row, dates) for row in rows], total=total, can_export=can_export,
                       page=page, per_page=per_page, total_pages=(total + per_page - 1) // per_page)


    @app.route('/api/sms/records/export', methods=['GET'])
    @login_required
    def export_sms_records():
        return _export_records('sms')



    def _export_records(channel):
        import io as _io
        import csv as _csv
        from flask import Response

        sms = channel == 'sms'
        source, params, order = _record_query(channel)
        # Large downloads stream the exact projection in one ordered pass. Avoid
        # random lookups for each exported ID and keep the header count in snapshot.
        source = (' FROM sms_attempts' if sms else ' FROM email_records') + source
        columns = ('r.created_at,r.phone,r.contact_name,r.content,r.status,r.billed_segments,'
                   'r.msgid,r.api_code,r.api_msg' if sms else
                   'r.created_at,r.app_name,r.from_email,r.recipient_email,r.contact_name,r.subject,r.status')
        sql = f'SELECT {columns}, u.username AS sender_username, u.full_name AS sender_full_name' + source + order + ' LIMIT ?'
        export_limit = deps.export_limit()
        filename = _export_filename('registros_sms' if sms else 'registros_correo')

        def generate():
            pg = get_db_type() == 'postgres'
            if pg:
                import psycopg2 as _pg
                from psycopg2.extras import RealDictCursor
                conn = _pg.connect(app.config['DATABASE_URL'])
            else:
                import sqlite3 as _sqlite
                conn = _sqlite.connect(app.config['DATABASE'])
            try:
                count_sql = 'SELECT count(*)' + source
                if pg:
                    conn.set_session(isolation_level='REPEATABLE READ', readonly=True)
                    with conn.cursor() as pcur:
                        pcur.execute("SET LOCAL TIME ZONE 'UTC'")
                        pcur.execute("SET LOCAL statement_timeout='60s'")
                        pcur.execute(*translate(count_sql, params))
                        count = pcur.fetchone()[0]
                    cursor = conn.cursor(name='record_export', cursor_factory=RealDictCursor)
                    cursor.execute(*translate(sql, params + [export_limit]))
                else:
                    conn.row_factory = _sqlite.Row
                    conn.execute('BEGIN')
                    count = conn.execute(count_sql, params).fetchone()[0]
                    cursor = conn.execute(sql, params + [export_limit])
                yield count
                buf = _io.StringIO()
                buf.write('\ufeff')
                writer = _csv.writer(buf)
                writer.writerow(['Fecha', 'Usuario', 'Nombre completo'] + (
                    ['Telefono', 'Contacto', 'Contenido', 'Estado', 'Caracteres', 'Segmentos facturados',
                     'Simulado', 'ID Mensaje', 'Codigo API', 'Respuesta API'] if sms else
                    ['APP', 'Remitente', 'Correo', 'Nombre', 'Asunto', 'Estado']))
                yield buf.getvalue()
                while True:
                    rows = cursor.fetchmany(2000)
                    if not rows:
                        break
                    buf = _io.StringIO()
                    writer = _csv.writer(buf)
                    for r in rows:
                        if not sms:
                            values = [r[k] or '' for k in ('sender_username', 'sender_full_name', 'app_name',
                                      'from_email', 'recipient_email', 'contact_name', 'subject', 'status')]
                            writer.writerow([_utc_to_ve(r['created_at'])] + [
                                "'" + v if v.lstrip().startswith(('=', '+', '-', '@')) else v for v in values])
                            continue
                        api_msg = r['api_msg'] or ''
                        simulated = 'simulado' in api_msg.lower()
                        writer.writerow([
                            _utc_to_ve(r['created_at']),
                            r['sender_username'] or '',
                            r['sender_full_name'] or '',
                            r['phone'] or '',
                            r['contact_name'] or '',
                            r['content'] or '',
                            r['status'] or '',
                            len(r['content'] or ''),
                            r['billed_segments'] if r['billed_segments'] is not None else 1,
                            'SI' if simulated else 'NO',
                            r['msgid'] or '',
                            '' if r['api_code'] is None else r['api_code'],
                            api_msg,
                        ])
                    yield buf.getvalue()
            finally:
                conn.close()

        stream = generate()
        total = next(stream)
        truncated = total > export_limit
        headers = {
            'Content-Disposition': f"attachment; filename={filename}",
            'X-Total-Rows': str(total),
            'X-Exported-Rows': str(min(total, export_limit)),
            'X-Export-Truncated': '1' if truncated else '0',
        }
        return Response(stream, mimetype='text/csv; charset=utf-8', headers=headers)


    @app.route('/api/activity', methods=['GET'])
    @login_required
    def activity_feed():
        """Use one ordered set for the page, count and export. Never add dial attempts to CDRs."""
        db = get_db()
        kind = request.args.get('kind', '').strip().lower()
        date_from, date_to = date_range_params()
        lo, hi = ve_day_utc_bounds(date_from, date_to)
        search = request.args.get('search', '').strip()
        page, per_page, offset = pagination_params(25, 200)
        export = request.args.get('export', '').strip() == '1'
        uid, role = g.user['id'], g.user['role']
        scope = _record_scope_ids(uid, role)
        parts, params, details = [], [], []
        pg = db.db_type == 'postgres'

        def add(priority, keys, detail, source, owner, at, fields, conditions=(), values=()):
            where = list(conditions)
            params.extend(values)
            if scope is not None:
                where.append(owner + ' IN (' + ','.join('?' * len(scope)) + ')')
                params.extend(scope)
            for op, bound in [(' >= ?', lo), (' < ?', hi)]:
                if bound:
                    where.append(at + op)
                    params.append(bound)
            if search:
                where.append('(' + ' OR '.join(f + ' LIKE ?' for f in fields) + ')')
                params.extend(['%' + search + '%'] * len(fields))
            if pg:
                # Only keys that passed every scope, source and date predicate can
                # reach the detail lookup, in the very same statement snapshot.
                if priority == 0:
                    lookup = 'infinity_cdr v WHERE v.source=k.origin AND v.call_key=k.token'
                elif priority == 1:
                    lookup = 'sms_attempts r WHERE r.id=k.seq AND r.retry_index=k.retry'
                    source = _sms_report_source() + ' r'
                else:
                    lookup = 'email_records r WHERE r.id=k.seq'
                details.append(f'SELECT {detail} FROM {lookup} AND k.priority={priority}')
            select = keys if pg else keys + ',' + detail
            parts.append('SELECT ' + select + ' FROM ' + source + ' WHERE ' + (' AND '.join(where) or '1=1'))

        if scope != [] and kind in ('', 'phone'):
            # A route may have been replaced. Both its identity and synced window must match.
            routes = [(infinity_archive.source(c), c['country']) for c in _real_infin8linx_rows()]
            if routes:
                target = ("v.raw_json::jsonb->>'destnumber'" if db.db_type == 'postgres'
                          else "CAST(json_extract(v.raw_json,'$.destnumber') AS TEXT)")
                status = "CASE WHEN v.answered=1 THEN 'completed' ELSE 'no_answer' END"
                conditions = ["v.binding='matched'", "v.account_id IS NOT NULL", "v.team_id IS NOT NULL",
                              "TRIM(COALESCE(v.account_name,''))<>''", "TRIM(COALESCE(v.team_name,''))<>''",
                              "v.started_at>=p.first_start", "v.started_at<p.through_utc",
                              '(' + ' OR '.join(['(v.source=? AND v.country=?)'] * len(routes)) + ')']
                values = [value for pair in routes for value in pair]
                # Current account visibility alone cannot authorize a previous team's calls.
                for team in request.args.getlist('team') + ([] if role == 'admin' else [
                        _team_scope_owner_id(uid, role) or g.user.get('team_creator_id') or -1]):
                    if str(team).strip():
                        conditions.append('v.team_id=?')
                        values.append(int(team))
                add(0, """0 AS priority, v.started_at AS event_at, 0 AS seq, 0 AS retry,
                    v.source AS origin,v.call_key AS token""",
                    f"""v.account_id AS owner_id,
                        v.account_name AS actor,v.team_name AS unit,{target} AS target,
                        '' AS contact,{status} AS status,v.seconds AS duration_sec,v.country AS country,
                        v.answered AS answered,'' AS content""",
                    'infinity_cdr v JOIN infinity_progress p ON p.source=v.source AND p.country=v.country',
                    'v.account_id', 'v.started_at', [target, 'v.extension', status], conditions, values)

        for channel, priority, table, target, content, extra in [
                ('sms', 1, 'sms_attempts', 'r.phone', 'r.content', []),
                ('email', 2, 'email_records', 'r.recipient_email', 'r.subject', ['r.app_name'])]:
            if scope == [] or kind not in ('', channel):
                continue
            retry = 'r.retry_index' if channel == 'sms' else '0'
            # sms_attempts.created_at already includes submitted_at / sent_at
            # and the retry's own timestamp. Keep the indexed expression intact.
            at = 'r.created_at' if channel == 'sms' else 'COALESCE(r.sent_at,r.created_at)'
            add(priority, f"""{priority} AS priority,{at} AS event_at,r.id AS seq,{retry} AS retry,
                    '' AS origin,'' AS token""",
                f"""r.created_by AS owner_id,'' AS actor,'' AS unit,
                    {target} AS target,r.contact_name AS contact,r.status AS status,0 AS duration_sec,
                    '' AS country,0 AS answered,substr({content},1,120) AS content""",
                table + ' r', 'r.created_by', at, [target, 'r.contact_name', content, 'r.status'] + extra)

        total, rows = 0, []
        if parts:
            limit, skip = (_activity_cap(), 0) if export else (per_page, offset)
            source = ' UNION ALL '.join(parts)
            order = 'event_at DESC,priority,seq DESC,retry DESC,origin,token'
            replies = """CASE WHEN priority=2 THEN
                     (SELECT COUNT(*) FROM email_replies rp WHERE rp.original_record_id=a.seq)
                     END AS reply_count"""
            if pg:
                # Avoid COUNT OVER and sorting messages / CDR JSON for discarded rows.
                detail_sql = ' UNION ALL '.join(details)
                sql = f"""WITH matches AS MATERIALIZED ({source}),
                          page AS (SELECT * FROM matches ORDER BY {order} LIMIT ? OFFSET ?)
                          SELECT a.*, {replies} FROM (
                            SELECT totals.n,k.*,d.*
                            FROM (SELECT count(*) AS n FROM matches) totals
                            LEFT JOIN page k ON true
                            LEFT JOIN LATERAL ({detail_sql} LIMIT 1) d ON true
                          ) a ORDER BY {order}"""
            else:
                sql = f"""SELECT a.*, {replies} FROM (
                          SELECT events.*,COUNT(*) OVER() AS n FROM ({source}) events
                          ORDER BY {order} LIMIT ? OFFSET ?
                          ) a ORDER BY {order}"""
            result = db.execute(sql, params+[limit, skip]).fetchall()
            if result:
                total = result[0]['n']
                if result[0]['priority'] is None:
                    result = []
            elif skip:
                total = db.execute(f'SELECT COUNT(*) AS n FROM ({source}) events', params).fetchone()['n']
            for r in result:
                phone = r['priority'] == 0
                item = dict(kind=('phone','sms','email')[r['priority']],
                            id=r['origin'] + ':' + r['token'] if phone else r['seq'],
                            at=str(r['event_at'] or ''), account_id=r['owner_id'],
                            account=r['actor'], team_name=r['unit'], target=r['target'] or '',
                            contact=r['contact'] or '', status=r['status'] or '', duration_sec=r['duration_sec'],
                            country=r['country'], reply_count=r['reply_count'], content=r['content'] or '')
                if phone:
                    item['answered'] = r['answered']
                elif r['priority'] == 1:
                    item['retry_index'] = r['retry']
                rows.append(item)

        # account/team display maps
        acc = {}
        team_map = {}
        acc_ids = list({r['account_id'] for r in rows if r['kind'] != 'phone' and r['account_id']})
        if acc_ids:
            marks = ','.join(['?'] * len(acc_ids))
            for u in db.execute("SELECT id, username, full_name, role, team_creator_id FROM users WHERE id IN (%s)" % marks, acc_ids).fetchall():
                acc[u['id']] = {'username': u['username'], 'full_name': u['full_name'], 'team_creator_id': u['id'] if u['role'] == 'team_admin' else u['team_creator_id']}
            tids = list({u['team_creator_id'] for u in acc.values() if u['team_creator_id']})
            if tids:
                tmarks = ','.join(['?'] * len(tids))
                for u in db.execute("SELECT id, username, full_name FROM users WHERE id IN (%s)" % tmarks, tids).fetchall():
                    team_map[u['id']] = u['full_name'] or u['username']
        for x in rows:
            if x['kind'] == 'phone':
                continue
            a = acc.get(x['account_id'])
            tc = a['team_creator_id'] if a else None
            x['account'] = (a['full_name'] or a['username']) if a else ''
            x['team_name'] = team_map.get(tc) or 'Sin equipo'

        if export:
            return _activity_csv(rows, total, kind, date_from, date_to)

        return jsonify({'rows': rows, 'total': total, 'page': page, 'total_pages': (total + per_page - 1) // per_page,
                        'per_page': per_page, 'date_from': date_from, 'date_to': date_to})


    def _team_user_ids(team_id):
        """Return ids of one team unit: leader (team_admin) + its members."""
        db = get_db()
        try:
            leader = int(team_id)
        except (TypeError, ValueError):
            return []
        n = db.execute("SELECT COUNT(*) AS n FROM users WHERE id=? AND role='team_admin'", (leader,)).fetchone()['n']
        if not n:
            return []
        ids = [leader] + [r['id'] for r in db.execute(
            "SELECT id FROM users WHERE role<>'staff_member' AND team_creator_id=?", (leader,)).fetchall()]
        return ids


    def _activity_csv(rows, total, kind, date_from, date_to):
        import io as _io, csv as _csv
        from flask import Response
        cap = _activity_cap()
        truncated = total > cap
        shown = rows[:cap]
        filename = 'actividad' + ('_' + kind if kind else '') + '.csv'

        def _label(item):
            b = {'phone': 'Telefono', 'sms': 'SMS', 'email': 'Email'}
            return b.get(item['kind'], item['kind'])

        def generate():
            sdb = None
            buf = _io.StringIO()
            buf.write('\ufeff')
            w = _csv.writer(buf)
            w.writerow(['Tipo', 'Fecha y hora', 'Cuenta', 'Equipo', 'Destino',
                        'Contacto', 'Resultado', 'Duracion(s)', 'Con respuesta'])
            for it in shown:
                w.writerow([_label(it), _utc_to_ve(it['at']), it['account'], it['team_name'],
                            it['target'], it['contact'], it['status'], it['duration_sec'],
                            'SI' if it['reply_count'] else ('NO' if it['reply_count'] is not None else '')])
                if buf.tell() > 512 * 1024:
                    yield buf.getvalue()
                    buf = _io.StringIO()
                    w = _csv.writer(buf)
            yield buf.getvalue()

        headers = {
            'Content-Disposition': "attachment; filename=" + filename,
            'X-Total-Rows': str(total), 'X-Exported-Rows': str(len(shown)),
            'X-Export-Truncated': '1' if truncated else '0',
        }
        return Response(generate(), mimetype='text/csv; charset=utf-8', headers=headers)


    def _activity_cap():
        return 100000


    # ============================================================
    # SMS Config API (admin)
    # ============================================================

    return SimpleNamespace(
        records_filters_api=records_filters_api,
        list_sms_records=list_sms_records,
        _record_query=_record_query,
        _pg_sms_page=_pg_sms_page,
        _record_list=_record_list,
        export_sms_records=export_sms_records,
        _export_records=_export_records,
        activity_feed=activity_feed,
        _team_user_ids=_team_user_ids,
        _activity_csv=_activity_csv,
        _activity_cap=_activity_cap,
    )
