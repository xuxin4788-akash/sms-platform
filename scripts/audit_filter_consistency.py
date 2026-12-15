"""Run via python -B - from /app. Read-only report bodies, no workers or HTTP."""
import ast
import csv
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg2
from flask import Flask, g, jsonify, request

from scripts.audit_overview_scope import helpers


def load(conn):
    env = helpers(conn)
    wanted = set("""_record_scope_ids _scope_where _team_user_ids records_filters_api
        date_range_params pagination_params _row_with_dates has_page_permission
        _record_query _record_list _export_records _export_filename _utc_to_ve
        activity_feed _activity_csv _activity_cap _activity_phone _activity_sms _activity_email""".split())
    nodes = []
    for node in ast.parse(Path('app.py').read_bytes()).body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            node.decorator_list = []
            nodes.append(node)
            wanted.remove(node.name)
    if wanted:
        raise SystemExit('Version mismatch')
    app = Flask('audit')
    app.config['DATABASE_URL'] = 'snapshot-only'
    env.update(app=app, get_db_type=lambda: 'postgres', g=g, jsonify=jsonify,
               request=request, timezone=timezone, VE_TZ=ZoneInfo('America/Caracas'),
               SMS_EXPORT_MAX_ROWS=int(os.getenv('SMS_EXPORT_MAX_ROWS') or 100000))
    exec(compile(ast.Module(nodes, []), 'app.py', 'exec'), env)
    return env


class Snapshot:
    """Keep streamed exports on the same read-only transaction as the pages."""
    def __init__(self, conn):
        self.conn = conn
        self.cursors = []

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


def sample(conn, api, admin, query, kind, expected, activity):
    size = 25
    count = len(expected)
    pages = (count + size - 1) // size
    tag = f"team {query['team']} {kind} " + ('activity' if activity else 'records')
    projected = []
    if activity:
        query = dict(query, kind=kind)
    for page in range(1, max(1, pages) + 1):
        with api['app'].test_request_context('/', query_string=dict(query, page=page, per_page=size)):
            g.user = admin
            data = (api['activity_feed']() if activity else api['_record_list'](kind)).get_json()
            expect((data['page'], data['total'], data['total_pages']) == (page, count, pages), tag+' totals')
            rows = data['rows' if activity else 'records']
            ids = [(r['id'], r['account_id'] if activity else r['created_by'],
                    0 if activity else r.get('retry_index', 0)) for r in rows]
            expect(ids == expected[(page-1)*size:page*size], tag+' page IDs')
            for r in rows:
                if activity:
                    projected.append([r['account'], r['team_name'], r['target'], r['status']])
                elif kind == 'sms':
                    projected.append([r['sender_username'], r['phone'] or '', r['status'] or ''])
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
            keys = ['Cuenta', 'Equipo', 'Destino', 'Resultado'] if activity else [
                'Usuario', 'Telefono' if kind == 'sms' else 'Correo', 'Estado']
            expect([[r[k] for k in keys] for r in csv_rows] == projected, tag+' CSV')


def audit(conn):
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

    for kind, table, stamp in [('sms', 'sms_attempts', 'sent_at'), ('email', 'email_records', 'sent_at'),
                               ('phone', 'voice_records', 'initiated_at')]:
        for activity in ([True] if kind == 'phone' else [False, True]):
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
                        expect(api['_record_query'](kind)[2] == total, name+' team total '+str(team))
                elif total <= 2000:
                    with api['app'].test_request_context('/', query_string=dict(q, kind=kind)):
                        g.user = admin
                        expect(api['activity_feed']().get_json()['total'] == total, name+' team total '+str(team))
                else:
                    print('Team', team, 'SKIP large activity total')
                eligible = [x for x in counts if x['uid'] in members and x['n'] <= 200]
                if not eligible:
                    eligible = [x for x in reversed(counts) if x['uid'] in members and x['n'] <= 500]
                if not eligible:
                    print('Team', team, 'SQL', total, 'NO ACCOUNT SAMPLE')
                    continue
                uid = eligible[0]['uid']
                retry = 'r.retry_index' if kind == 'sms' and not activity else '0'
                sql = f'SELECT r.id,r.created_by,{retry} AS retry'+source+ownership+f' AND r.created_by=? ORDER BY {at} DESC,r.id DESC'
                if kind == 'sms':
                    sql += ',r.retry_index DESC'
                ids = [(r['id'], r['created_by'], r['retry']) for r in db.execute(sql, args+[uid]).fetchall()]
                sample(conn, api, admin, dict(q, account=uid), kind, ids, activity)
                samples += 1
                print('Team', team, 'SQL', total, 'sample rows', len(ids), 'pages + CSV OK')
    expect(samples > 0, 'no eligible employee data')
    print('Scope and sampled comparisons OK', samples, 'of', 5*len(teams))


if __name__ == '__main__':
    conn = psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5)
    try:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
        audit(conn)
    except psycopg2.Error as exc:
        raise SystemExit('SQLSTATE '+str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
