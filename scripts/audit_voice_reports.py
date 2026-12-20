"""Compare the three deployed Infinity report bodies to all covered archive rows.
Run from /app using python -B - . No app initialization or live provider helpers.
"""
import ast
import csv
import io
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from database import provider_secrets
from zoneinfo import ZoneInfo

import psycopg2
from flask import Flask, jsonify, g, request

import infinity_archive
from scripts.audit_overview_scope import definitions, helpers


def require(ok, label):
    if not ok:
        raise SystemExit('Mismatch: ' + label)


def load(conn):
    env = helpers(conn)
    names = set("""_SUPPORTED_COUNTRIES COUNTRY_LABELS _VOICE_CDR_MAX_ROWS
        _VOICE_CDR_DIR_LABEL _VOICE_CDR_METHOD_LABEL _VOICE_CDR_HANGUP_LABEL
        _voice_cfg_to_dict get_voice_config normalize_country voice_cdr_countries
        _infinity_ready _voice_cdr_require_infinity _cdr_report_dates _voice_ve_bounds
        voice_filter_bounds _voice_report_bills _voice_owner_fields _voice_account_label
        _filter_voice_accounts _append_voice_accounts_csv _voice_cdr_csv _voice_server_tz_hours
        _utc_to_ve parse_infinity_time _voice_ts_to_ve _voice_espera_seg
        voice_cdr_export voice_extension_stats voice_extension_summary""".split())
    nodes = []
    for node in definitions('voice/infinity.py', 'voice/routes.py'):
        if isinstance(node, ast.FunctionDef):
            node.decorator_list = []
            name = node.name
        elif isinstance(node, ast.Assign):
            name = getattr(node.targets[0], 'id', '')
        else:
            continue
        if name in names:
            nodes.append(node)
            names.remove(name)
    require(not names, 'report version')
    env.update(provider_secrets=provider_secrets, app=Flask('audit'), jsonify=jsonify, g=g, request=request, os=os,
               timezone=timezone, VE_TZ=ZoneInfo('America/Caracas'), infinity_archive=infinity_archive)
    exec(compile(ast.Module(nodes, []), 'app.py', 'exec'), env)
    from types import SimpleNamespace
    env['deps'] = SimpleNamespace(clock=lambda: datetime, _real_infin8linx_rows=env["_real_infin8linx_rows"],
                                  _voice_cdr_require_infinity=env['_voice_cdr_require_infinity'])
    return env


def ownership(db):
    for table in ('contacts', 'email_replies'):
        rows = db.execute(f"""SELECT CASE
            WHEN r.created_by IS NULL THEN 'unassigned'
            WHEN u.id IS NULL THEN 'missing_user'
            WHEN t.id IS NOT NULL THEN 'active_team'
            WHEN u.role='admin' THEN 'system_admin'
            WHEN u.role='team_admin' THEN 'inactive_leader'
            WHEN u.team_creator_id IS NULL THEN 'no_team'
            ELSE 'inactive_or_invalid_team' END AS category,
            COUNT(*) AS n, COUNT(*) FILTER (WHERE u.deleted_at IS NOT NULL) AS archived_owner
            FROM {table} r LEFT JOIN users u ON u.id=r.created_by
            LEFT JOIN users t ON (t.id=u.id OR t.id=u.team_creator_id)
            AND t.role='team_admin' AND t.is_active AND t.deleted_at IS NULL
            GROUP BY 1 ORDER BY 1""").fetchall()
        require(sum(r['n'] for r in rows)==db.execute(f'SELECT count(*) AS n FROM {table}').fetchone()['n'],
                table+' owner overlap')
        for r in rows:
            print(table, r['category'], r['n'], 'incl. archived owner', r['archived_owner'])


def ve(t):
    return (t-timedelta(hours=4)).strftime('%Y-%m-%d %H:%M:%S')


def compare(env, country, begin, end, rows):
    q = dict(country=country, date_from=ve(begin), date_to=ve(end-timedelta(seconds=1)), per_page=500)

    def call(name, **args):
        with env['app'].test_request_context('/', query_string=dict(q, **args)):
            response = env['app'].make_response(env[name](include_accounts=True))
            require(response.status_code == 200, name+' HTTP '+str(response.status_code))
            if args.get('export'):
                data = list(csv.reader(io.StringIO(response.data.decode('utf-8-sig'), newline='')))[1:]
                require(int(response.headers['X-Total-Rows']) == len(data), name+' CSV header')
                return data
            data = response.get_json()
            require(data['report_source']=='archive' and not data['truncated']
                    and data['fetched']==len(rows) and data['country']==country, name+' coverage')
            return data

    fields = ('extension','binding','account_id','account','team_id','team')
    def key(r):
        return tuple(r[f] for f in fields)

    def labels(k):
        def safe(value):
            return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
        employee = k[3] or {'unknown':'无历史快照','conflict':'绑定冲突'}.get(k[1],'未匹配')
        return [safe(k[5] or '—'), safe(employee)]

    expected = defaultdict(Counter)
    details = []
    for r in rows:
        raw = json.loads(r['raw_json'])
        k = (str(raw.get('extnumber') or ''), r['binding'], r['account_id'], r['account_name'],
             r['team_id'], r['team_name'])
        require(int(bool(str(raw.get('answertime') or '').strip())) == r['answered']
                and int(raw.get('billsec') or 0)==r['seconds'], 'raw bill')
        expected[k].update(total=1, contestadas=r['answered'], no_contestadas=1-r['answered'],
                           duracion_total_seg=r['seconds'], recorded_count=int(bool(str(raw.get('recordfilename') or '').strip())))
        details.append((k, ve(r['started_at']), r['seconds'], str(raw.get('destnumber') or ''),
                        str(raw.get('disnumber') or ''), str(raw.get('customuuid') or '')))
    actual = []
    for page in range(1, max(1,(len(rows)+499)//500)+1):
        d = call('voice_cdr_export', page=page)
        require(d['total']==len(rows) and d['page']==page and len(d['records'])==
                min(500,len(rows)-(page-1)*500), 'CDR page')
        actual.extend((key(r),r['inicio'],r['duracion_seg'],r['destinatario'],r['caller'],r['customuuid'])
                      for r in d['records'])
    require(actual == details, 'CDR order, ownership or duration')
    exported = call('voice_cdr_export',export=1)
    require(len(exported)==len(details), 'CDR CSV total')
    for row, (k, at, sec, dest, caller, custom) in zip(exported, details):
        require(row[2:4] == labels(k), "CDR CSV team and account")
        require((row[1],row[6],row[10],row[5],row[4],row[-1]) ==
                (k[0],at,'%02d:%02d:%02d' % (sec//3600,sec//60%60,sec%60),dest,caller,custom),'CDR CSV')
    for name in ('voice_extension_stats','voice_extension_summary'):
        d = call(name)
        require(d['total']==len(d['rows'])==len(expected) and
                {key(r) for r in d['rows']}==set(expected), name+' groups')
        for r in d['rows']:
            ref = expected[key(r)]
            require(all(r[f]==value for f,value in ref.items()
                        if f!='recorded_count' or name=='voice_extension_summary')
                    and r['tasa']==round(ref['contestadas']*100.0/ref['total'],2), name+' metrics')
            if name=='voice_extension_stats':
                require(r['fecha']==q['date_from'][:10], 'VE date')
        if name=='voice_extension_stats':
            exported = call(name,export=1)
            require(len(exported)==len(expected),'stats CSV count')
            for line,r in zip(exported,d['rows']):
                require(line[2:4] == labels(key(r)), 'stats CSV team and account')
                require(line[:2]==[r['fecha'],r['extension']] and
                        line[4:]==[str(r['total']),str(r['contestadas']),str(r['no_contestadas']),
                                   '%.2f%%'%r['tasa'],str(r['duracion_total_seg'])], 'stats CSV')


def audit(conn):
    env = load(conn)
    db = env['get_db']()
    snap = db.execute("""SELECT current_setting('transaction_read_only') AS ro,
        count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
    print('read_only',snap['ro'],'mail_paused',snap['paused'])
    require(snap['ro']=='on' and snap['paused'],'read-only or SMTP')
    ownership(db)
    checked = 0
    for cfg in env['_real_infin8linx_rows']():
        cc, src = cfg['country'], infinity_archive.source(cfg)
        p = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=? AND country=?',
                       [src,cc]).fetchone()
        if not p or p['through_utc']<=p['first_start']:
            print(cc,'NO COVERAGE')
            continue
        start, stop = p['first_start'], p['through_utc']
        require(not start.microsecond and not stop.microsecond,'subsecond checkpoint')
        counts = Counter()
        teams = defaultdict(Counter)
        print(cc,'VE',ve(start),'through exclusive',ve(stop))
        while start < stop:
            midnight = start.replace(hour=4,minute=0,second=0)
            end = min(stop,midnight if start<midnight else midnight+timedelta(days=1))
            while True:
                rows = db.execute("""SELECT started_at,raw_json,answered,seconds,binding,account_id,
                        account_name,team_id,team_name FROM infinity_cdr WHERE country=? AND source=?
                        AND started_at>=? AND started_at<? ORDER BY started_at DESC,call_key LIMIT 2001""",
                        [cc,src,start,end]).fetchall()
                span = int((end-start).total_seconds())
                if len(rows)<=2000:
                    break
                require(span>1,'more than 2000 calls in one second')
                end = start+timedelta(seconds=span//2)
            compare(env,cc,start,end,rows)
            for r in rows:
                if r['binding']=='matched':
                    teams[r['team_id']].update(calls=1, answered=r['answered'], seconds=r['seconds'])
                counts.update(calls=1,answered=r['answered'],seconds=r['seconds'],matched=int(r['binding']=='matched'))
            start = end
        reference = db.execute("""SELECT count(*) AS n FROM infinity_cdr WHERE country=? AND source=?
                            AND started_at>=? AND started_at<?""",[cc,src,p['first_start'],stop]).fetchone()
        require(counts['calls']==reference['n'], 'full coverage')
        print(cc,'calls',counts['calls'],'answered',counts['answered'],'missed',counts['calls']-counts['answered'],
              'seconds',counts['seconds'],'matched',counts['matched'],'three reports + two CSV OK',flush=True)
        for team, values in teams.items():
            print(cc,'team',team,'calls',values['calls'],'answered',values['answered'],'seconds',values['seconds'])
        checked += counts['calls']
    require(checked>0,'no calls tested')
    print('Covered calls',checked,'OK')


if __name__=='__main__':
    conn = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='45s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
        audit(conn)
    except psycopg2.Error as exc:
        raise SystemExit('SQLSTATE '+str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
