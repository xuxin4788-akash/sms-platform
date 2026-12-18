"""Read-only quality and overview comparisons, run via python -B - from /app."""
import argparse
import ast
import os
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import infinity_archive
from pathlib import Path

import psycopg2
from flask import Flask, jsonify, request

import access_policy
from scripts.audit_overview_scope import helpers, reconcile


def require(ok, message):
    if not ok:
        raise SystemExit('Mismatch: '+message)


def reports(conn, day):
    api = helpers(conn)
    db = api['get_db']()
    snap = db.execute("""SELECT current_setting('transaction_read_only') AS ro,
        CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS ve,
        count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
    print('VE snapshot',snap['ve'],'read_only',snap['ro'],'mail_paused',snap['paused'])
    require(snap['ro']=='on' and snap['paused'],'read-only or SMTP')
    day = day or str(snap['ve'].date())
    lo, hi = api['ve_day_utc_bounds'](day,day)
    names = {'admin_work_quality','date_range_params','_phone_digits_tail',
             '_quality_voice_gaps','_quality_touches','_utc_to_ve'}
    nodes = []
    for node in ast.parse(Path('app.py').read_bytes()).body:
        if isinstance(node,ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            nodes.append(node)
            names.remove(node.name)
    require(not names,'application version')
    app = Flask('quality-audit')
    api.update(app=app,request=request,jsonify=jsonify,access_policy=access_policy,
               infinity_archive=infinity_archive,timezone=timezone,VE_TZ=ZoneInfo("America/Caracas"))
    exec(compile(ast.Module(nodes,[]),'app.py','exec'),api)
    users = {r['id']:r for r in db.execute("""SELECT id,role,username,team_creator_id,
        is_active AND deleted_at IS NULL AS active FROM users""").fetchall()}
    teams = {i:u['username'] for i,u in users.items() if u['active'] and u['role']=='team_admin'}
    own = {t:{i for i,u in users.items() if u['active'] and u['role']=='team_member'
              and u['team_creator_id']==t} for t in teams}
    members = {i:users[i] for ids in own.values() for i in ids}
    require(bool(members),'empty roster')
    with app.test_request_context('/',query_string=dict(date_from=day,date_to=day)):
        quality = api['admin_work_quality']().get_json()
    with app.test_request_context('/'):
        overview = access_policy.agent_overview(db,None,None,lo,hi,day,day,
                    api['_real_infin8linx_rows'],False,manager=True,parse_time=api['_parse_cdr_datetime']).get_json()['rows']
    rows = {r['user_id']:r for r in quality['accounts']}
    ref = {r['id']:r for r in overview}
    require(len(rows)==len(quality['accounts']) and rows.keys()==members.keys(),'quality accounts')
    require(len(ref)==len(overview) and ref.keys()==members.keys(),'overview roster')
    require(all(ref[i]['team']==teams[u['team_creator_id']] for i,u in members.items()),'overview teams')
    reconcile(api,day,members,own,teams,ref,require)

    def counts(table, extra=''):
        return Counter({r['created_by']:r['n'] for r in db.execute(
            f'SELECT created_by,count(*) AS n FROM {table} WHERE created_at>=? AND created_at<? '
            +extra+' GROUP BY created_by',(lo,hi)).fetchall()})

    sms = counts('sms_records',"AND position('simulado' in coalesce(api_msg,''))=0")
    local = counts('voice_records')
    mail = counts('email_records')
    contacts = Counter({r['created_by']:r['n'] for r in db.execute(
        'SELECT created_by,count(*) AS n FROM contacts GROUP BY created_by').fetchall()})
    for uid,r in rows.items():
        u = users[uid]
        team = u['team_creator_id'] if u['role']=='team_member' and u['team_creator_id'] else uid
        activity = ref[uid]
        total = activity['sms']+mail[uid]+activity['calls']
        pending = total==0 and bool(r['coverage_gaps'])
        require(r['pending']==pending==(r['risk']=='pending'),'pending status')
        require((r['team_id'],r['sms_actions'],r['voice_actions'],r['mail_actions'],
                 r['actions_total'],r['inactive'],r['total_contacts'])==
                (team,activity['sms'],activity['calls'],mail[uid],total,total==0 and not pending,contacts[uid]),'quality user '+str(uid))
        require(r['promised']==r['promised_done']+r['overdue']+r['upcoming']
                and r['promised']+r['no_promise']==contacts[uid]
                and r['stale_contacts']+r['touched_recent']==contacts[uid],'contact buckets '+str(uid))

    def totals(summary, group):
        require(summary['accounts']==len(group) and all(summary[k]==sum(r[k] for r in group)
                for k in ('total_contacts','promised','overdue','stale_contacts','actions_total')),
                'quality aggregate')

    totals(quality['summary'],rows.values())
    for key in ('inactive','pending'):
        require(quality['summary'][key]==sum(r[key] for r in rows.values()),key+' summary')
    require(len(quality['teams'])==len(set(r['team_id'] for r in rows.values()))==
            len({t['team_id'] for t in quality['teams']}),'quality team count')
    for t in quality['teams']:
        group = [r for r in rows.values() if r['team_id']==t['team_id']]
        require(bool(group),'empty team')
        totals(t,group)
    print('Quality accounts',len(rows),'common active members',len(ref),'contacts counted',
          quality['summary']['total_contacts'],'outside quality roster',sum(contacts.values())-sum(contacts[i] for i in rows))
    print('Quality vs own source and bucket sums OK. Comparing activity definitions:')
    diffs = Counter()
    for t,ids in own.items():
        def pair(a,b):
            return (sum(rows[i][a] for i in ids),sum(ref[i][b] for i in ids))
        changed = Counter()
        for i in ids:
            q, o = rows[i], ref[i]
            changed['sms'] += int(q['sms_actions']!=o['sms'])
            changed['phone'] += int(q['voice_actions']!=o['calls'])
            changed['mail'] += int(q['mail_actions']!=o['mail'])
            idle = not (o['sms']+o['calls']+o['mail'])
            if (q['inactive'] or q['pending']) != idle:
                changed['quality_idle_only' if q['inactive'] else 'overview_idle_only'] += 1
        print('Team',t,'members',len(ids),'quality/overview SMS',pair('sms_actions','sms'),
              'phone',pair('voice_actions','calls'),'mail',pair('mail_actions','mail'),
              'different employees',dict(changed),
              'legacy idle corrected',sum(not (sms[i]+local[i]+mail[i]) and rows[i]['actions_total']>0 for i in ids),
              'pending',sum(rows[i]['pending'] for i in ids))
        diffs.update(changed)
    require(not any(diffs.values()),str(diffs))
    print('Activity totals aligned',dict(diffs))


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--day',type=lambda s:datetime.strptime(s,'%Y-%m-%d').date().isoformat())
    args = parser.parse_args()
    conn = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='120s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
        reports(conn,args.day)
    except psycopg2.Error as exc:
        raise SystemExit('SQLSTATE '+str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
