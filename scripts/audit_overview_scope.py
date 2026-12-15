"""Run from the app working directory via python -B - . No app startup or HTTP server."""
import argparse
import ast
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import psycopg2
from flask import Flask, g

import access_policy
import business_policy

EXPECTED = {133, 134, 136, 137, 138}
PAGE = 'agent-report'


def helpers(db_conn):
    # Load only the deployed pure definitions. Importing app would start workers.
    wanted = set("""DBWrapper CursorWrapper _resolve_user_permissions _agent_pages
        _setting_get _role_menu _sidebar_key _real_infin8linx_rows ve_day_utc_bounds
        AVAILABLE_PAGES ADMIN_ONLY_PAGES DEFAULT_ROLE_PERMISSIONS AUTO_GRANT_PAGES
        RETIRED_PAGE_IDS ROLE_MENU_KEY""".split())
    tree = ast.parse(Path('app.py').read_bytes())
    keep = []
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        else:
            continue
        if name in wanted:
            keep.append(node)
            wanted.remove(name)
    if wanted:
        raise RuntimeError('Version mismatch')
    env = dict(json=json, re=re, datetime=datetime, timedelta=timedelta,
               business_policy=business_policy)
    exec(compile(ast.Module(keep, []), 'app.py', 'exec'), env)
    db = env['DBWrapper'](db_conn, 'postgres')
    env['get_db'] = lambda: db
    return env


def reconcile(api, day, members, own, teams, reference, require):
    """Compare overview rows with the underlying records, independently of dashboard SQL."""
    import infinity_archive
    from collections import Counter, defaultdict

    db = api['get_db']()
    lo, hi = api['ve_day_utc_bounds'](day, day)
    print('Record reconciliation VE', day, 'UTC [', lo, ',', hi, ')')
    fields = ('sms sms_ok sms_failed segments unique_sms mail mail_ok mail_failed '
              'calls answered missed seconds connected_seconds long_calls recordings '
              'unique_calls rate average').split()
    records = {uid: Counter(dict.fromkeys(fields, 0)) for uid in members}
    for key, table in [('sms', 'sms_attempts'), ('mail', 'email_records')]:
        extra = ',sum(billed_segments) AS segments' if key == 'sms' else ''
        groups = db.execute(f"""SELECT created_by,status,count(*) AS n {extra}
            FROM {table} WHERE created_at>=? AND created_at<? GROUP BY created_by,status""",
            (lo, hi)).fetchall()
        included, excluded = Counter(), Counter()
        for item in groups:
            uid, status, n = item['created_by'], item['status'], item['n']
            if uid not in records:
                excluded['unassigned' if uid is None else 'outside roster'] += n
                continue
            row = records[uid]
            row[key] += n
            if key == 'sms':
                row['segments'] += item['segments'] or 0
            if status == 'sent' or (key == 'sms' and status == 'delivered'):
                row[key+'_ok'] += n
            elif status == 'failed':
                row[key+'_failed'] += n
            included[status] += n
        print(table, 'in scope', sum(included.values()), 'status', dict(included), 'excluded', dict(excluded))
        if not included:
            print('NOTICE', key, 'zero records in scope; no positive activity tested')
    for item in db.execute("""SELECT created_by,count(*) AS n FROM (
            SELECT DISTINCT created_by,phone FROM sms_attempts
            WHERE created_at>=? AND created_at<? AND phone<>'') p GROUP BY created_by""", (lo,hi)).fetchall():
        if item['created_by'] in records:
            records[item['created_by']]['unique_sms'] = item['n']

    def ve(value):
        return (datetime.fromisoformat(str(value))-timedelta(hours=4)).isoformat(' ', timespec='seconds')

    extensions, destinations, times = defaultdict(set), defaultdict(set), defaultdict(list)
    raw_mismatch = 0
    for cfg in api['_real_infin8linx_rows']():
        cc, src = cfg['country'], infinity_archive.source(cfg)
        point = db.execute("""SELECT first_start, through_utc FROM infinity_progress
            WHERE source=? AND country=?""", (src,cc)).fetchone()
        if not point or str(point['through_utc']) <= str(point['first_start']):
            print('NOTICE', cc, 'no archive coverage')
            continue
        begin = max(datetime.fromisoformat(lo), datetime.fromisoformat(str(point['first_start'])))
        end = min(datetime.fromisoformat(hi), datetime.fromisoformat(str(point['through_utc'])))
        if begin >= end:
            print('NOTICE', cc, 'no coverage for this day')
            continue
        counts = Counter()
        calls = db.execute("""SELECT account_id,account_name,team_id,team_name,binding,
            extension,started_at,answered,seconds,raw_json::jsonb->>'billsec' AS duration,
            raw_json::jsonb->>'answertime' AS answer,raw_json::jsonb->>'recordfilename' AS audio,
            md5(nullif(raw_json::jsonb->>'destnumber','')) AS dest
            FROM infinity_cdr WHERE source=? AND country=? AND started_at>=? AND started_at<?""",
            (src,cc,infinity_archive.stamp(begin),infinity_archive.stamp(end)))
        while (call := calls.fetchone()) is not None:
            uid = call['account_id']
            if call['binding'] != 'matched':
                counts['not matched'] += 1
                continue
            if uid not in members:
                counts['outside roster'] += 1
                continue
            if call['team_id'] != members[uid]['team_creator_id']:
                counts['different team'] += 1
                continue
            if not all((call[k] or '').strip() for k in ('account_name','team_name')):
                counts['missing name'] += 1
                continue
            counts['included'] += 1
            row = records[uid]
            answered = bool((call['answer'] or '').strip())
            duration = int(call['duration'] or 0)
            raw_mismatch += int((answered,duration) != (call['answered'],call['seconds']))
            row['calls'] += 1
            row['seconds'] += duration
            row['answered' if answered else 'missed'] += 1
            if answered:
                row['connected_seconds'] += duration
                row['long_calls'] += int(duration > 30)
            row['recordings'] += bool((call['audio'] or '').strip())
            if call['dest']:
                destinations[uid].add((cc,call['dest']))
            extensions[uid].add(call['extension'])
            times[uid].append(ve(call['started_at']))
        print('Infinity', cc, 'VE [', ve(begin), ',', ve(end), ')', dict(counts))
        if sum(counts.values()) > 50000:
            print('NOTICE country exceeds single CDR report row limit')

    print('Raw CDR differences', raw_mismatch)
    require(raw_mismatch == 0, 'CDR answer/duration mismatch')
    diffs = Counter()
    for uid, row in records.items():
        row['unique_calls'] = len(destinations[uid])
        row['rate'] = round(100*row['answered']/row['calls'],2) if row['calls'] else 0
        row['average'] = round(row['connected_seconds']/row['answered']) if row['answered'] else 0
        expected = dict(row, extensions=', '.join(sorted(extensions[uid])),
                        first=min(times[uid],default=''), last=max(times[uid],default=''))
        bad = [k for k,v in expected.items() if reference.get(uid,{}).get(k) != v]
        if bad:
            diffs.update(bad)
            print('Mismatch employee id', uid, 'fields', ','.join(bad))
    print('Employees checked', len(records), 'field differences', dict(diffs))
    require(not diffs, 'overview vs business records')
    for tid, ids in own.items():
        print(teams[tid], {k:sum(records[i][k] for i in ids) for k in fields
                           if k not in ('rate','average','unique_sms','unique_calls')})
    if not any(r['calls'] for r in records.values()):
        print('NOTICE no in-scope calls; no positive voice activity tested')


def check(conn, *, simulate_teams=False, compare=False, date=None):
    api = helpers(conn)
    db = api['get_db']()
    snap = db.execute("""SELECT CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS ve,
        current_setting('transaction_read_only') AS ro,
        count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
    print('VE', snap['ve'], 'read_only', snap['ro'], 'mail_paused', snap['paused'])
    if snap['ro'] != 'on' or not snap['paused']:
        raise RuntimeError('STOP: check read-only mode and mail status')
    day = date or snap['ve'].date().isoformat()
    print('Report VE day', day)
    users = db.execute("""SELECT id,username,role,team_creator_id,permissions
        FROM users WHERE is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall()
    teams = {u['id']: u['username'] for u in users if u['role'] == 'team_admin'}
    members = {u['id']: u for u in users if u['role'] == 'team_member'
               and u['team_creator_id'] in teams}
    own = {t: {k for k, v in members.items() if v['team_creator_id'] == t} for t in teams}
    print('Active teams / members', len(teams), len(members))
    for t in teams:
        print('Team', t, teams[t], len(own[t]))

    # Invoke the installed handler in memory, after identity selection. No user
    # passwords, session tokens, cookies, login requests or application writes.
    app = Flask(__name__, static_folder=None)
    def identity(fn):
        return fn
    resolve = api['_resolve_user_permissions']
    access_policy.install(app, api['get_db'], identity, identity, None,
                          api['ve_day_utc_bounds'], None, None, None,
                          api['_real_infin8linx_rows'], resolve)

    def report(user, **args):
        with app.test_request_context('/api/agent/report',
                                      query_string=dict(kind='overview', day=day, end=day, **args)):
            g.user = user
            return app.make_response(app.view_functions['agent_report']())

    errors = []
    def require(ok, *message):
        if not ok:
            print('FAIL', *message)
            errors.append(message)

    roots = [u for u in users if u['role'] == 'admin']
    agents = [u for u in users if u['role'] == 'data_agent' and u['username'] == 'Data']
    require(bool(roots) and bool(members), 'No active administrator or members')
    require(len(agents) == 1 and agents[0]['id'] == 472 and agents[0]['team_creator_id'] == 17
            and teams.get(17) == 'AK-MX', 'Check Data identity/team')
    require(EXPECTED <= own.get(17, set()), 'Check five active member accounts')
    leaders = [u for u in users if u['role'] == 'team_admin']
    allowed_teams = simulated = 0
    reference = {}

    def metrics(row):
        # Export capability depends on the viewer, not the employee's activity.
        return {key: value for key, value in row.items() if key != 'export'}

    for u in roots + leaders + agents:
        uid, role, name = u['id'], u['role'], u['username']
        override = role == 'team_admin' and u['permissions'] not in (None, '')
        menu = None if override else api['_role_menu'](role)
        granted = PAGE in resolve(u)
        visible = granted and (role == 'data_agent' or menu is None or PAGE in menu)
        expected = set(members) if role == 'admin' else EXPECTED if role == 'data_agent' else own[uid]
        resp = report(u)
        print(role, name, 'personal_override', override, 'granted', granted,
              'sidebar', visible, 'HTTP', resp.status_code)
        if not granted:
            require(role == 'team_admin' and resp.status_code == 403, name, 'unexpected denial/access')
            if not simulate_teams or role != 'team_admin' or resp.status_code != 403:
                continue
            # Isolated Flask request only. Keep the original row and permissions intact.
            u = dict(u, permissions=[PAGE])
            resp = report(u)
            print('  SIMULATION ONLY', name, 'HTTP', resp.status_code)
        else:
            require(visible, name, 'menu hidden')
        require(resp.status_code == 200, name, 'report unavailable')
        if resp.status_code != 200:
            continue
        if role == 'team_admin':
            if granted:
                allowed_teams += 1
            else:
                simulated += 1
        rows = resp.get_json()['rows']
        ids = {r['id'] for r in rows}
        print('  expected', len(expected), 'returned', len(rows), 'teams', len({r['team'] for r in rows}),
              'extra', len(ids-expected), 'missing', len(expected-ids))
        require(ids == expected and len(rows) == len(ids), name, 'scope or duplicate')
        require(all(r['id'] in members and r['team'] == teams[members[r['id']]['team_creator_id']]
                    and r['name'] == members[r['id']]['username'] for r in rows), name, 'identity mismatch')
        require(not any(re.search('cost|price|usd|fee|amount|settlement', k, re.I)
                        for r in rows for k in r), name, 'financial fields')
        if role == 'data_agent':
            print('  Data IDs', sorted(ids))
            require(all({'sms','mail','calls'} <= set(r) for r in rows), name, 'partial service scope')
        if role == 'admin':
            reference = {r['id']: metrics(r) for r in rows}
            continue
        if role == 'team_admin' or (compare and role == 'data_agent'):
            mismatches = sum(metrics(r) != reference.get(r['id']) for r in rows)
            print('  activity differences vs admin', mismatches)
            require(not mismatches, name, 'activity mismatch')
        forbidden = set(members) - expected
        probes = [forbidden] if role == 'team_admin' else [own.get(17,set())-EXPECTED,
                                                          set(members)-own.get(17,set())]
        for pool in probes:
            if not pool:
                require(False, name, 'no negative test candidate')
                continue
            target = min(pool)
            codes = [report(u, member=str(target), **params).status_code for params in ({},{'export':'1'})]
            print('  outside scope query/export', codes)
            require(codes == [403,403], name, 'outside scope')
    print('Team admins with report', allowed_teams, '/', len(leaders))
    print('Simulated only', simulated, 'of', len(leaders) - allowed_teams, 'without report')
    if simulate_teams:
        require(simulated + allowed_teams == len(leaders), 'incomplete team checks')
    if not allowed_teams and not simulated:
        print('NOTICE No authorized team admin. Positive team scope untested.')
    if compare and not errors:
        reconcile(api, day, members, own, teams, reference, require)
    if errors:
        raise SystemExit('Review failed checks')
    print('Scope checks OK for tested accounts')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--simulate-teams', action='store_true',
                        help='Also compare ungranted team scopes in memory, without changing permissions')
    parser.add_argument('--reconcile', action='store_true')
    parser.add_argument('--day', type=lambda s: datetime.strptime(s, '%Y-%m-%d').date().isoformat())
    args = parser.parse_args()
    try:
        conn = psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5)
    except psycopg2.Error:
        raise SystemExit('Database connection failed') from None
    try:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
        check(conn, simulate_teams=args.simulate_teams, compare=args.reconcile, date=args.day)
    except psycopg2.Error as exc:
        raise SystemExit('Database check failed, SQLSTATE ' + str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
