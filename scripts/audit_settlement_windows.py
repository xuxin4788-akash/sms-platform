"""Run via python -B - from /app. No app startup, delivery workers or provider calls."""
import ast
import os
from collections import Counter
from datetime import timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import psycopg2
from flask import Flask, g, jsonify, request

from database import provider_secrets
import sms_billing
import infinity_archive
from scripts.audit_overview_scope import helpers


def check(ok, reason):
    if not ok:
        raise SystemExit('Mismatch: '+reason)


def load_api(conn):
    # Compile only read handlers; no module initialization, sessions or writes.
    env = helpers(conn)
    names = set("""_archive_reader _settlement_report team_settlement team_export_check
        _make_sms_price_resolver _unassigned_sms_price get_country_sms_unit_price
        get_sms_unit_price BILLING_PRICE_KEY DEFAULT_SMS_UNIT_PRICE get_agent_country
        get_effective_sms_country table_columns _mail_baseline _mail_amounts _mail_micros
        email_paused get_email_config get_email_config_row get_email_unit_price _utc_to_ve""".split())
    nodes = []
    for node in ast.parse(Path('app.py').read_bytes()).body:
        if isinstance(node, ast.FunctionDef):
            key = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0],ast.Name):
            key = node.targets[0].id
        else:
            continue
        if key in names:
            if isinstance(node, ast.FunctionDef):
                node.decorator_list = []
            nodes.append(node)
            names.remove(key)
    check(not names,'application version')
    env.update(sms_billing=sms_billing,app=Flask('window-audit'),g=g,jsonify=jsonify,request=request,
               infinity_archive=infinity_archive,timezone=timezone,VE_TZ=ZoneInfo('America/Caracas'),
               SimpleNamespace=SimpleNamespace,provider_secrets=provider_secrets)
    exec(compile(ast.Module(nodes,[]),'app.py','exec'),env)
    return SimpleNamespace(**env)


def voice(data):
    result = Counter()
    for route in data['infinity_basis']:
        for group in route['groups']:
            for field in ('calls','connected','seconds','rated_seconds'):
                result[route['country'],group['owner_id'],group['state'],field] += group[field] or 0
    return result


def scopes(api, db, dates, full):
    for row in db.execute("""SELECT id,role FROM users WHERE role='team_admin'
            AND is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall():
        uid = row['id']
        view, export = api.business_policy.settlement_rights(db,dict(row))

        def call(fn, args):
            with api.app.test_request_context('/',query_string=args):
                g.user = dict(row)
                return api.app.make_response(fn())

        result = call(api.team_settlement, dates)
        permit = call(api.team_export_check,{})
        check(result.status_code==(200 if view else 403),'view')
        check(permit.status_code==(200 if export else 403),'export')
        if export:
            check(permit.json=={'team_id':uid},'export owner')
        if view:
            data = result.json
            check(data['can_export']==export and data['scope']=='team','scope')
            check(data['teams']==[t for t in full['teams'] if t['team_id']==uid],'team totals')
            check(data['accounts']==[r for r in full['accounts'] if r['team_id']==uid],'accounts')
            check(not {'pool','outside_teams','review','countries','actions'}.intersection(data),'global fields')
            check(voice(data)==Counter({k:v for k,v in voice(full).items()
                                       if k[1]==uid and k[2]=='matched'}),'team calls')
            check(call(api.team_settlement,dict(dates,team_id='-1')).status_code==400,'team parameter')
            check(call(api.team_export_check,{'team_id':'-1'}).status_code in (400,403),'export parameter')
        print('Handler team',uid,'view/export',result.status_code,permit.status_code,'OK')


def run(conn):
    api = load_api(conn)
    db = api.get_db()
    snapshot = db.execute("""SELECT current_setting('transaction_read_only') AS ro,
        (CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas')::date AS today,
        count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
    check(snapshot['ro']=='on' and snapshot['paused'],'read-only / mail pause')
    today = snapshot['today']
    print('Snapshot VE',today,'READ ONLY, mail paused')
    first = today.replace(day=1)
    last = first-timedelta(days=1)
    cache = {}

    def report(start,end):
        if (start,end) not in cache:
            dates = dict(date_from=start.isoformat(),date_to=end.isoformat())
            with api.app.test_request_context('/',query_string=dates):
                data = api._settlement_report().get_json()
            check(data['review']['balanced'],'posted breakdowns')
            p = data['infinity_preview']
            s = data['summary']
            estimate = None
            weight = D(0)
            rates = {'mx':'0.05','pe':'0.009','ar':'0.18','co':'0.01'}
            for route in data['infinity_basis']:
                if not route['groups']:
                    continue
                cc = route['country']
                check(cc in rates, 'unknown tariff')
                rated = sum(group['rated_seconds'] for group in route['groups'])
                check(rated==route['rated_seconds'] and (cc!='mx' or rated%60==0), 'rated seconds')
                weight += rated * D(rates[cc])
            if p['combined']:
                check(abs(D(p['total']['estimate_usd'])*60-weight)<=D('0.000030'),'voice pricing')
                estimate = sum(D(str(s[k])) for k in ('sms_cost','mail_cost','legacy_cost')) + D(p['total']['estimate_usd'])
                check(estimate==D(p['combined']['total']['combined']),'combined')
            else:
                check(not weight, 'missing combined preview')
            print(start,end,'SMS/segments',s['sms_total'],s['sms_segments'],'posted',s['total_cost'],
                  'combined',estimate,'incomplete',p['incomplete'])
            if start==end==today:
                scopes(api,db,dates,data)
            cache[start,end] = data
        return cache[start,end]

    def split(start,boundary,end):
        a,b,c = report(start,boundary),report(boundary+timedelta(days=1),end),report(start,end)
        check(voice(a)+voice(b)==voice(c),'CDR by route, team and binding')
        def accounts(data):
            return {**{r['user_id']:r for r in data['accounts']},None:data['pool']}
        left,right,whole = map(accounts,(a,b,c))
        for uid,r in whole.items():
            # Each account (and the pool) is rounded separately for each period.
            sms_delta = D(str(r['sms_cost'])) - D(str(left[uid]['sms_cost'])) - D(str(right[uid]['sms_cost']))
            check(abs(sms_delta)<=D('0.01'), 'SMS amount outside rounding bound')
            for k in ('sms_total','sms_segments','sms_sent','sms_segments_sent','mail_sent',
                      'voice_total','voice_completed','voice_duration'):
                check(left[uid].get(k,0)+right[uid].get(k,0)==r.get(k,0),k)
        def delta(k):
            return D(str(c['summary'][k]))-D(str(a['summary'][k]))-D(str(b['summary'][k]))
        print('Split VE after',boundary,'counts OK, joined minus parts USD',
              {k:str(delta(k)) for k in ('sms_cost','mail_cost','voice_cost','legacy_cost','total_cost')})
        print('Coverage by route',[(r['country'],r['status']) for r in c['infinity_basis']])

    split(today-timedelta(days=1),today-timedelta(days=1),today)
    split(last,last,first)
    split(last.replace(day=1),last,today)
    previous = last.replace(day=1)-timedelta(days=1)
    split(previous.replace(day=1),previous,last)
    print('Settlement window checks OK')


if __name__=='__main__':
    conn = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='120s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
        run(conn)
    except psycopg2.Error as exc:
        raise SystemExit('SQLSTATE '+str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
