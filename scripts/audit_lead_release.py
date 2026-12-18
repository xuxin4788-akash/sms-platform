"""Run via python -B - [--report] inside the app. Only the grants digest goes to stdout."""
import hashlib
import io
import json
import os
import sys
from collections import defaultdict

import psycopg2
from flask import Flask, g
from openpyxl import load_workbook

import access_policy as policy
from scripts.audit_overview_scope import helpers


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def check(ok, reason):
    if not ok:
        raise SystemExit(reason)


def audit(conn, reports):
    api = helpers(conn)
    db = api['get_db']()
    db.execute("SET LOCAL statement_timeout='45s'")
    snap = db.execute("""SELECT current_setting('transaction_read_only') ro,
        (now() AT TIME ZONE 'America/Caracas')::date today,
        count(*)>0 AND bool_and(is_active IS FALSE) paused FROM email_config""").fetchone()
    check(snap['ro']=='on' and snap['paused'], '停止：请检查只读模式及邮箱暂停状态')
    log('只读快照 VE', snap['today'], '邮箱暂停')
    users = {r['id']:dict(r) for r in db.execute("""SELECT id,username,role,team_creator_id
        FROM users WHERE is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall()}
    teams = {i for i,u in users.items() if u['role']=='team_admin'}
    members = {i:u['team_creator_id'] for i,u in users.items()
               if u['role']=='team_member' and u['team_creator_id'] in teams}
    agents = {i for i,u in users.items() if u['role']=='data_agent'}
    grants = [tuple(r[k] for k in ('subject_id','team_id','capability','resource'))
              for r in db.execute("""SELECT subject_id,team_id,capability,resource
                  FROM access_grants ORDER BY subject_id,team_id,capability,resource""").fetchall()]
    leads, visible, owners = set(), defaultdict(set), {}
    for uid,team,key,value in grants:
        if not key.startswith('read_') and key!='group_lead':
            continue
        check(uid in agents and team in teams and users[uid]['team_creator_id']==team,
              f'授权主体或团队异常 ID {uid}')
        if key=='group_lead':
            check(value=='', f'组长标记异常 ID {uid}')
            leads.add(uid)
        else:
            check(value.isdecimal() and str(int(value))==value and members.get(int(value))==team,
                  f'跨团队或失效授权 ID {uid} / {value}')
            if key in policy.REPORTS:
                visible[uid].add(int(value))
    for uid in sorted(agents):
        log(uid, users[uid]['username'], '组长' if uid in leads else 'Data Agent',
            '员工数', len(visible[uid]))
        if uid in leads:
            for mid in visible[uid]:
                check(mid not in owners, f'员工 {mid} 重复归属组长 {owners.get(mid)} 和 {uid}')
                owners[mid] = uid
    log('组长数',len(leads),'已分配员工',len(owners),'未分配',len(members)-len(owners),'重复归属 0')
    if not leads:
        log('尚无有效组长，生产环境只能验证未分配及普通授权')
    if reports:
        import work_watch
        # Freeze elapsed seconds for the report and its workbook in this one-shot audit.
        cutoff = work_watch.now_ms()
        work_watch.now_ms = lambda: cutoff
        audience = work_watch.audiences(db)
        for (tid,mid), recipients in audience.items():
            check(members.get(mid)==tid and recipients<=agents-leads, '提醒接收角色或团队异常')
            check(all(mid in visible[agent] for agent in recipients),'提醒接收人范围异常')
        log('提醒覆盖员工数',len(audience),'普通 Data Agent 分配关系',sum(map(len,audience.values())))
        app = Flask(__name__)
        policy.install(app, api['get_db'], lambda f:f, lambda f:f, None,
                       api['ve_day_utc_bounds'], None, None, None, api['_real_infin8linx_rows'],
                       api['_resolve_user_permissions'], None, api['_parse_cdr_datetime'])

        def report(uid, **params):
            with app.test_request_context('/api/agent/report', query_string=dict(
                    kind='overview',day=str(snap['today']),**params)):
                g.user = users[uid]
                response = app.make_response(app.view_functions['agent_report']())
                check(response.status_code==200, f'报表 ID {uid} HTTP {response.status_code}')
                return response

        admin = next((i for i,u in users.items() if u['role']=='admin'), None)
        check(admin is not None, '没有有效管理员')
        for uid in [admin,*sorted(agents)]:
            rows = report(uid).get_json()['rows']
            expected = set(members) if uid==admin else visible[uid]
            check(len(rows)==len(expected) and {r['id'] for r in rows}==expected,
                  f'报表名单差异 ID {uid}')
            for row in rows:
                mid = row['id']
                name = users[owners[mid]]['username'] if mid in owners else None
                check('lead_name' in row and row['lead_name']==name, f'所属组长差异 ID {mid}')
                if row.get('can_reset'):
                    check(owners.get(mid)==uid, f'改密范围异常 ID {uid}/{mid}')
            log('报表名单和组长一致',uid,len(rows))
            if uid==admin:
                sheet = load_workbook(io.BytesIO(report(uid,export=1).data),read_only=True).active
                check(sheet.max_column==33 and sheet['X1'].value=='Líder asignado','Excel 表头异常')
                records=list(sheet.iter_rows(min_row=2,values_only=True))
                actual = [(r[0],r[23]) for r in records]
                for record,row in zip(records,rows):
                    check(record[24:29]==tuple(row[k] for k in ('presence','warnings','logouts','drops','offline')),
                          'Excel 行为统计差异')
                    check(record[29:32]==tuple(row[k] for k in ('idle_notices','idle_warnings','idle_intervals'))
                          and record[32].total_seconds()==row['idle_seconds']==row['idle_intervals']*180,
                          'Excel 无行为区间或提醒差异')
                check(actual==[(r['name'],r['lead_name']) for r in rows],'Excel 账户或组长差异')
                log('Excel 33 列及组长核对通过',len(actual))
    digest = hashlib.sha256(json.dumps([grants,sorted(agents)],sort_keys=True).encode()).hexdigest()
    log('授权 SHA256',digest)
    print(digest)


if __name__=='__main__':
    connection = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        connection.set_session(readonly=True,isolation_level='REPEATABLE READ')
        audit(connection,'--report' in sys.argv)
    finally:
        connection.rollback()
        connection.close()
