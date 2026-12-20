"""Run via python -B - from /app. Read-only report bodies, no workers or HTTP."""
import ast
import argparse
import infinity_archive
import sms_billing
from database.core import translate
import csv
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg2
from flask import Flask, g, jsonify, request

from scripts.audit_overview_scope import definitions, helpers


def load(conn):
    env = helpers(conn)
    wanted = set("""_scope_user_ids _team_scope_owner_id _is_custom_role _record_scope_ids _scope_where _team_user_ids records_filters_api
        _row_with_dates has_page_permission
        _sms_report_source _pg_sms_page _record_query _record_list _export_records _export_filename _utc_to_ve
        activity_feed _activity_csv _activity_cap """.split())
    nodes = []
    for node in definitions('voice/infinity.py', 'sms/records.py'):
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            node.decorator_list = []
            nodes.append(node)
            wanted.remove(node.name)
        elif isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == '_BUILTIN_ROLES':
            nodes.append(node)
    if wanted:
        raise SystemExit('Version mismatch')
    app = Flask('audit')
    app.config['DATABASE_URL'] = 'snapshot-only'
    from types import SimpleNamespace
    env['deps'] = SimpleNamespace(export_limit=lambda: env['SMS_EXPORT_MAX_ROWS'])
    env.update(app=app, translate=translate, sms_billing=sms_billing, infinity_archive=infinity_archive, get_db_type=lambda: 'postgres', g=g, jsonify=jsonify,
               request=request, timezone=timezone, VE_TZ=ZoneInfo('America/Caracas'),
               SMS_EXPORT_MAX_ROWS=int(os.getenv('SMS_EXPORT_MAX_ROWS') or 100000))
    exec(compile(ast.Module(nodes, []), 'app.py', 'exec'), env)
    return env


class Snapshot:
    """Keep streamed exports on the same read-only transaction as the pages."""
    def __init__(self, conn):
        self.conn = conn
        self.cursors = []

    def set_session(self, *, isolation_level, readonly):
        # The entire audit already runs in a read-only repeatable read snapshot.
        with self.conn.cursor() as cur:
            cur.execute("SELECT current_setting('transaction_isolation'),current_setting('transaction_read_only')")
            expect(readonly and tuple(cur.fetchone()) == (isolation_level.lower(), 'on'), 'export snapshot')

    def cursor(self, **kw):
        c = self.conn.cursor(**kw)
        self.cursors.append(c)
        return c

    def close(self):
        for cursor in self.cursors:
            cursor.close()


def expect(ok, label):
    if not ok:
        raise SystemExit('Mismatch: ' + label)


def sample(conn, api, admin, query, kind, expected, activity, size=25, calls=None):
    count = len(expected)
    pages = (count + size - 1) // size
    tag = f"team {query['team']} {kind} " + ('activity' if activity else 'records')
    projected = []
    if activity:
        query = dict(query, kind=kind)
    for page in range(1, max(1, pages) + 1):
        filters = dict(query, page=page, per_page=size)
        if page > 1 and not activity and kind == 'sms':
            last_id, _, last_retry = expected[(page-1)*size-1]
            filters['sms_cursor'] = f'after:{last_id}:{last_retry}'
        with api['app'].test_request_context('/', query_string=filters):
            g.user = admin
            data = (api['activity_feed']() if activity else api['_record_list'](kind)).get_json()
            expect((data['page'], data['total'], data['total_pages']) == (page, count, pages), tag+' totals')
            rows = data['rows' if activity else 'records']
            ids = [(r['id'], r['account_id'] if activity else r['created_by'],
                    r.get('retry_index', 0)) for r in rows]
            expect(ids == expected[(page-1)*size:page*size], tag+' page IDs')
            if calls is not None:
                actual = [(r['answered'], r['duration_sec'], r['account'], r['team_name']) for r in rows]
                reference = [(r['answered'], r['seconds'], r['account_name'], r['team_name'])
                             for r in calls[(page-1)*size:page*size]]
                expect(actual == reference, tag+' snapshot or duration')
            for r in rows:
                if activity:
                    projected.append([{'sms':'SMS','phone':'Telefono','email':'Email'}[r['kind']],
                                      api['_utc_to_ve'](r['at']),r['account'],r['team_name'],r['target'],
                                      r['contact'],r['status'],str(r['duration_sec']),
                                      'SI' if r['reply_count'] else ('NO' if r['reply_count'] is not None else '')])
                elif kind == 'sms':
                    msg = r['api_msg'] or ''
                    projected.append([api['_utc_to_ve'](r['created_at']),r['sender_username'] or '',
                                      r['sender_full_name'] or '',r['phone'] or '',r['contact_name'] or '',
                                      r['content'] or '',r['status'] or '',str(len(r['content'] or '')),
                                      str(r['billed_segments'] if r['billed_segments'] is not None else 1),
                                      'SI' if 'simulado' in msg.lower() else 'NO',r['msgid'] or '',
                                      '' if r['api_code'] is None else str(r['api_code']),msg])
                else:
                    values = [r['sender_username'], r['recipient_email'] or '', r['status'] or '']
                    projected.append(["'"+v if v.lstrip().startswith(('=', '+', '-', '@')) else v for v in values])
    with api['app'].test_request_context('/', query_string=dict(query, export=1)):
        g.user = admin
        with patch.object(psycopg2, 'connect', return_value=Snapshot(conn)):
            resp = api['activity_feed']() if activity else api['_export_records'](kind)
            expect(resp.headers['X-Total-Rows'] == resp.headers['X-Exported-Rows'] == str(count)
                   and resp.headers['X-Export-Truncated'] == '0', tag+' headers')
            csv_rows = csv.DictReader(io.StringIO(resp.get_data().decode('utf-8-sig'), newline=''))
            keys = ['Tipo','Fecha y hora','Cuenta','Equipo','Destino',
                    'Contacto','Resultado','Duracion(s)','Con respuesta'] if activity else [
                'Usuario', 'Telefono' if kind == 'sms' else 'Correo', 'Estado']
            if kind == 'sms' and not activity:
                keys = ['Fecha','Usuario','Nombre completo','Telefono','Contacto','Contenido','Estado',
                        'Caracteres','Segmentos facturados','Simulado','ID Mensaje','Codigo API','Respuesta API']
            expect([[r[k] for k in keys] for r in csv_rows] == projected, tag+' CSV')


def full_day(conn, api, admin, teams, day):
    db = api['get_db']()
    team = db.execute("SELECT id FROM users WHERE username='AG-MX' AND role='team_admin'").fetchone()
    expect(team and team['id'] in teams, 'active AG-MX')
    team = team['id']
    lo = datetime.combine(day, datetime.min.time())+timedelta(hours=4)
    hi = lo + timedelta(days=1)
    q = dict(team=team, date_from=str(day), date_to=str(day))
    for activity, at in [(True,'COALESCE(r.sent_at,r.created_at)'), (False,'r.created_at')]:
        rows = db.execute(f"""SELECT r.id,r.created_by,r.retry_index FROM sms_attempts r
            JOIN users u ON u.id=r.created_by WHERE (u.id=? OR u.team_creator_id=?)
            AND {at}>=? AND {at}<? ORDER BY {at} DESC,r.id DESC,r.retry_index DESC""",
            (team,team,lo,hi)).fetchall()
        ids = [(r['id'],r['created_by'],r['retry_index']) for r in rows]
        expect(0 < len(ids) <= 100000 and len(ids)==len(set(ids)), 'AG-MX volume or duplicate')
        sample(conn, api, admin, q, 'sms', ids, activity, 200)
        print(day, 'AG-MX', 'activity' if activity else 'records', 'rows', len(ids),
              'pages', (len(ids)+199)//200, 'complete CSV OK', flush=True)

    audit_calls(conn, api, admin, teams, day)


def audit_calls(conn, api, admin, teams, day):
    db = api['get_db']()
    lo = datetime.combine(day, datetime.min.time()) + timedelta(hours=4)
    hi = lo + timedelta(days=1)
    q = dict(date_from=str(day), date_to=str(day))
    routes = [(infinity_archive.source(c),c['country']) for c in api['_real_infin8linx_rows']()]
    expect(routes, 'no Infinity routes')
    for t in teams:
        calls = []
        for src, cc in routes:
            calls.extend(db.execute("""SELECT c.started_at,c.source,c.call_key,c.account_id,c.seconds,c.answered,c.account_name,c.team_name
                FROM infinity_cdr c JOIN infinity_progress p ON c.source=p.source AND p.country=c.country
                JOIN users u ON u.id=c.account_id
                WHERE c.source=? AND c.country=? AND c.team_id=? AND (u.id=? OR u.team_creator_id=?)
                AND c.binding='matched' AND TRIM(c.account_name)<>'' AND TRIM(c.team_name)<>''
                AND c.started_at>=greatest(p.first_start,?::timestamp)
                AND c.started_at<least(p.through_utc,?::timestamp)""",(src,cc,t,t,t,lo,hi)).fetchall())
        calls.sort(key=lambda r:(r['source'],r['call_key']))
        calls.sort(key=lambda r:r['started_at'],reverse=True)
        ids = [(r['source']+':'+r['call_key'],r['account_id'],0) for r in calls]
        expect(len(ids)==len(set(ids)) and len(ids)<=100000, 'Infinity volume or duplicate')
        sample(conn,api,admin,dict(q,team=t),'phone',ids,True,200,calls)
        print(day,'team',t,'Infinity rows',len(ids),'answered',sum(r['answered'] for r in calls),
              'seconds',sum(r['seconds'] for r in calls),'pages + CSV OK')


def audit(conn, day=None):
    api = load(conn)
    db = api['get_db']()
    snap = db.execute("""SELECT CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS ve,
        current_setting('transaction_read_only') AS ro,
        count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
    print('VE', snap['ve'], 'read_only', snap['ro'], 'mail_paused', snap['paused'])
    expect(snap['ro'] == 'on' and snap['paused'], 'read-only or mail pause')
    users = db.execute("SELECT id,role,team_creator_id,permissions FROM users WHERE is_active=1 AND deleted_at IS NULL").fetchall()
    admin = next(dict(u) for u in users if u['role'] == 'admin')
    teams = sorted(u['id'] for u in users if u['role'] == 'team_admin')
    expect(len(teams) >= 2, 'need two active teams')
    members = {u["id"] for u in users if u["role"] == "team_member"}
    samples = 0
    for i, team in enumerate(teams):
        with api['app'].test_request_context('/', query_string=dict(team=team)):
            g.user = admin
            options = api['records_filters_api']().get_json()['accounts']
            want = {team} | {u['id'] for u in users if u['team_creator_id'] == team}
            expect(sorted(want) == sorted(u['id'] for u in options), f'team {team} options')
            print('Team', team, 'active options incl. leader', len(want))
        bad = dict(team=team, account=teams[i-1], date_from=str(snap['ve'].date()), date_to=str(snap['ve'].date()))
        for kind in ('sms', 'email'):
            sample(conn, api, admin, bad, kind, [], False)
        sample(conn, api, admin, bad, '', [], True)

    if day:
        return full_day(conn, api, admin, teams, day)
    for kind, table, stamp in [('sms', 'sms_attempts', 'sent_at'), ('email', 'email_records', 'sent_at')]:
        for activity in (False, True):
            at = f'coalesce(r.{stamp},r.created_at)' if activity else 'r.created_at'
            # Latest populated VE day within a bounded week. No old mail replay.
            midnight = snap['ve'].replace(hour=4, minute=0, second=0, microsecond=0)
            start, stop = midnight-timedelta(days=6), midnight+timedelta(days=1)
            source = f""" FROM {table} r JOIN users u ON u.id=r.created_by
                WHERE {at}>=? AND {at}<?"""
            ownership = ' AND (u.id=? OR u.team_creator_id=?)'
            last = db.execute('SELECT max('+at+') AS t'+source, [start, stop]).fetchone()['t']
            name = kind + (' activity' if activity else ' records')
            if not last:
                print('NO SAMPLE', name)
                continue
            day = (last-timedelta(hours=4)).date()
            lo = datetime.combine(day, datetime.min.time())+timedelta(hours=4)
            bounds = [lo, lo+timedelta(days=1)]
            print(name, 'VE', day)
            for team in teams:
                args = bounds+[team, team]
                counts = db.execute('SELECT r.created_by AS uid,count(*) AS n'+source+ownership+
                                    ' GROUP BY r.created_by ORDER BY n DESC,uid', args).fetchall()
                total = sum(x['n'] for x in counts)
                q = dict(team=team, date_from=str(day), date_to=str(day))
                if not activity:
                    with api['app'].test_request_context('/', query_string=q):
                        g.user = admin
                        expect(api['_record_list'](kind).get_json()['total'] == total, name+' team total '+str(team))
                else:
                    with api['app'].test_request_context('/', query_string=dict(q, kind=kind)):
                        g.user = admin
                        expect(api['activity_feed']().get_json()['total'] == total, name+' team total '+str(team))
                eligible = [x for x in counts if x['uid'] in members and x['n'] <= 200]
                if not eligible:
                    eligible = [x for x in reversed(counts) if x['uid'] in members and x['n'] <= 500]
                if not eligible:
                    print('Team', team, 'SQL', total, 'NO ACCOUNT SAMPLE')
                    continue
                uid = eligible[0]['uid']
                retry = 'r.retry_index' if kind == 'sms' else '0'
                sql = f'SELECT r.id,r.created_by,{retry} AS retry'+source+ownership+f' AND r.created_by=? ORDER BY {at} DESC,r.id DESC'
                if kind == 'sms':
                    sql += ',r.retry_index DESC'
                ids = [(r['id'], r['created_by'], r['retry']) for r in db.execute(sql, args+[uid]).fetchall()]
                sample(conn, api, admin, dict(q, account=uid), kind, ids, activity)
                samples += 1
                print('Team', team, 'SQL', total, 'sample rows', len(ids), 'pages + CSV OK')
    audit_calls(conn, api, admin, teams, snap['ve'].date())
    expect(samples > 0, 'no eligible employee data')
    print('Scope and sampled comparisons OK', samples, 'of', 4*len(teams))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument("--full-day", type=lambda v: datetime.strptime(v, "%Y-%m-%d").date())
    args = parser.parse_args()
    conn = psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5)
    try:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
        audit(conn, args.full_day)
    except psycopg2.Error as exc:
        raise SystemExit('SQLSTATE '+str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
