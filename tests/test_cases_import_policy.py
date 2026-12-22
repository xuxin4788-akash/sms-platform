"""Isolated fixtures for portable policy, history, import and privilege tests."""

from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
import os
from unittest.mock import patch

import unittest
import test_access_policy as base
from cases import schema, parser


class Cases(base.PolicyTest):
    def check_policy(self, a):
        self.enterContext(patch.dict(os.environ, STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        ids = {}
        with a.app.app_context():
            db = a.get_db()
            if db.db_type == 'postgres':
                if not db.execute("SELECT 1 FROM pg_roles WHERE rolname='sms_runtime'").fetchone():
                    db.execute("CREATE ROLE sms_runtime NOLOGIN")
                    db.commit()
            for _ in range(2):
                schema.init(db, runtime=True)
            if db.db_type == 'postgres':
                db.execute(schema.contract())
                db.execute('GRANT DELETE ON case_import_batches TO sms_runtime')
                with self.assertRaisesRegex(Exception, 'Invalid cases permissions'):
                    db.execute(schema.contract())
                db.rollback()
                db.execute(schema.contract())
            for name in ('boss', 'other', 'agent'):
                db.execute(
                    "INSERT INTO users(username,role,password_hash,team_creator_id) VALUES (?,?,'x',?)",
                    (
                        name,
                        'team_member' if name == 'agent' else 'team_admin',
                        ids.get('boss') if name == 'agent' else None,
                    ),
                )
                ids[name] = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            team = ids['boss']
            ids['root'] = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='fixture'")
            for pid, owner in [('old', team), ('new', team), ('foreign', ids['other'])]:
                db.execute(
                    """INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                           VALUES (?,?,?, ?,1,?,'2024-01-01')""",
                    (pid, pid.upper(), pid, owner, owner),
                )
            for pid, start, end in [
                ('old', '2024-01-01', '2026-01-01 04:00:00'),
                ('new', '2026-01-01 04:00:00', None),
            ]:
                db.execute(
                    """INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at,ended_at)
                    VALUES (?,?,?,1,?,?,?)""",
                    (pid, pid, ids['agent'], team, start, end),
                )
            db.commit()

        def client(name):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=ids[name], session_token='fixture')
            return c

        def sql(query):
            with a.app.app_context():
                return [dict(r) for r in a.get_db().execute(query).fetchall()]

        def call(path, body=None, status=200, who='boss', method=None):
            result = client(who).open(
                '/api/cases/' + path,
                method=method or ('GET' if body is None else 'POST'),
                **({'data': body} if body and 'file' in body else {'json': body}),
            )
            self.assertEqual(result.status_code, status, (path, result.json))
            return result.json

        def change(uid, **changes):
            root = client('root')
            url = f'/api/users/{uid}/policy'
            prev = root.get(url).json['previous']
            result = root.put(url, json=dict(previous=prev, changes=changes))
            self.assertEqual(result.status_code, 200, result.json)

        call('clients', status=403)
        call('clients', status=403, who='agent')
        self.assertEqual(client('boss').put(f'/api/users/{team}/policy', json={}).status_code, 403)
        change(team, case_import=True)
        self.assertTrue(sql("SELECT id FROM access_history WHERE current_grants LIKE '%case_import%'"))
        change(ids['other'], case_import=True)
        self.assertTrue(client('boss').get('/api/auth/me').json['user']['case_import'])
        data = dict(code='A', name='Client', country='mx', currency='MXN')
        cid = call('clients', data, 201)['id']
        call('clients', data, 409)
        self.assertEqual(call('clients', who='other')['clients'], [])
        call('clients?team_id=' + str(team), status=403, who='other')
        call('clients/' + cid, dict(is_active=False), 403, 'other', 'PUT')
        self.assertEqual(call('clients?team_id=' + str(team), who='root')['clients'][0]['id'], cid)
        change(team, manage=False)
        call('clients', status=403)
        change(team, manage=True)

        spec = dict(
            kind='import_mapping', name='Map', spec={'columns': {'external_case_id': ['Caso', 'Loan']}}
        )
        first, second = [call('rules', spec, 201) for _ in range(2)]
        self.assertEqual(second['version'], 2)
        call('rules/' + first['id'] + '/activate', {})
        call('rules/' + first['id'] + '/activate', {}, 403, 'other')
        call('rules/' + first['id'], {}, 404, method='PUT')
        with a.app.app_context():
            db = a.get_db()
            with self.assertRaisesRegex(Exception, 'Append a new rule'):
                db.execute("UPDATE case_rule_versions SET spec_json='{}'")
            db.rollback()
        for invalid in [
            {'unknown': 0},
            {'header_row': True},
            {'columns': {'bad': 'name'}},
            {'sheet_name': 'x' * 33000},
            {'columns': [[[[[[[]]]]]]]},
        ]:
            call('rules/validate', dict(spec, spec=invalid), 400)
        scoring = dict(
            dpd_weights={'M0': 1}, amount_weights={'large': 2}, no_touch_days_bonus=0, promise_overdue_bonus=1
        )
        call('rules/validate', dict(kind='priority_scoring', spec=scoring))
        scoring['dpd_weights']['M0'] = -1
        call('rules/validate', dict(kind='priority_scoring', spec=scoring), 400)
        tier = dict(min=0, max=10000, rate_bps=200, flat_bonus_micros=1)
        bonus = call(
            'rules/validate',
            dict(
                kind='bonus_tiers',
                spec=dict(metric='recovery_rate', buckets={'M0': [tier]}),
                sample=dict(bucket='M0', collected_amount_micros=1000000, recovery_rate_bps=300),
            ),
        )
        self.assertEqual(bonus['bonus_micros'], 20001)

        def upload(
            raw, kind='assignment', action='commit', status=None, who='boss', filename='export.csv', **opts
        ):
            return call(
                'imports/' + action,
                dict(client_id=cid, kind=kind, file=(BytesIO(raw), filename), **opts),
                status or (201 if action == 'commit' else 200),
                who,
            )

        csv = (
            '\ufeffReporte\nCaso;Agente;Saldo;Fecha de asignación;Teléfono;DNI\n'
            'A;agent;$ 1.234,56;31/12/2025;+52 1234567890;V123456\n\n'
            'B;foreign;100;31/12/2025;;\nC;old;bad;31/12/2025;;\nTotal;;1334,56;;;'
        ).encode()
        upload(csv, status=403, who='other')
        upload(b'bad', filename='bad.xlsx', status=400)
        prev = upload(csv, action='preview')
        self.assertEqual(prev['mapping']['header_row'], 2)
        self.assertNotIn('V123456', str(prev))
        self.assertFalse(sql('SELECT id FROM case_import_batches'))
        batch = upload(csv)
        self.assertEqual(
            [
                batch[k]
                for k in ('total_rows', 'valid_rows', 'unmatched_rows', 'error_rows', 'total_amount_micros')
            ],
            [3, 2, 1, 1, 1334560000],
        )
        upload(csv, status=409)
        call('rules/' + second['id'] + '/activate', {})
        path = 'imports/' + batch['id']
        call(path, status=403, who='other')
        detail = call(path)
        self.assertEqual(detail['batch']['rule_version_id'], first['id'])
        self.assertEqual(len(detail['issues']), 2)
        issue = 'issues/' + detail['issues'][0]['id'] + '/resolve'
        call(issue, dict(staff_number='foreign'), 403)
        call(issue, dict(staff_number='old'), 403, 'other')
        call(issue, dict(staff_number='old'))
        self.assertEqual(len(sql("SELECT 1 FROM case_assignments WHERE staff_profile_id='old'")), 2)
        row = sql("SELECT * FROM case_assignments WHERE external_case_id='A'")[0]
        self.assertEqual(row['phone_tail'], '1234567890')
        self.assertEqual(len(row['identity_hash']), 64)
        call(path + '/void', dict(void_reason=' '), 400)
        call(path + '/void', dict(void_reason='wrong file'))
        upload(csv)
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.append(['Caso', 'Agente', 'Pago', 'Fecha', 'Referencia'])
        sheet.append(['A', 'agent', 10.125, '31/12/2025 19:10', 'T1'])
        sheet.append(['A', None, 20, '31/12/2025', 'T2'])
        sheet.append(['A', 'agent', 20, '31/12/2025', 'T2'])

        def pay(**kwargs):
            out = BytesIO()
            book.save(out)
            return upload(out.getvalue(), 'repayment', filename='payments.xlsx', **kwargs)

        p = pay()
        self.assertEqual((p['valid_rows'], p['duplicate_rows'], p['total_amount_micros']), (2, 1, 30125000))
        self.assertEqual(
            len(
                sql("SELECT id FROM case_repayments WHERE staff_profile_id='old' AND match_status='matched'")
            ),
            2,
        )
        sheet.append(['A', 'agent', 2, '2026-01-02', 'T3'])
        self.assertEqual(pay()['duplicate_rows'], 3)
        self.assertEqual(len(sql("SELECT id FROM case_repayments WHERE staff_profile_id='new'")), 1)
        call('imports/' + p['id'] + '/void', dict(void_reason='replace'))
        sheet.delete_rows(5)
        self.assertEqual(pay()['valid_rows'], 2)
        late = upload(b'Caso,Fecha,Pago\nD,2025-12-31T02:00:00Z,0.000001', 'repayment')
        self.assertEqual(late['unmatched_rows'], 1)
        self.assertEqual(
            sql("SELECT paid_date_ve FROM case_repayments WHERE external_case_id='D'")[0]['paid_date_ve'],
            '2025-12-30',
        )
        target = call('imports/' + late['id'])['issues'][0]
        link = 'issues/' + target['id'] + '/resolve'
        call(link, dict(staff_number='old'), 409)

        def concurrent(_):
            return (
                client('boss')
                .post(
                    '/api/cases/imports/commit',
                    data=dict(
                        client_id=cid,
                        kind='assignment',
                        file=(BytesIO(b'Caso,Agente,Fecha asignacion\nD,old,2025-12-30'), 'late.csv'),
                    ),
                )
                .status_code
            )

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(concurrent, range(2))), [201, 409])
        call(link, dict(staff_number='old'))
        self.assertEqual(
            len(
                sql(
                    "SELECT 1 FROM case_repayments WHERE external_case_id='D' AND match_status='matched' AND staff_profile_id='old'"
                )
            ),
            1,
        )
        change(team, case_import=False)
        call('imports', status=403)
        change(team, case_import=True)
        # All fixture timestamps are UTC. On Feb 10 binding starts at 09:00 VE.
        with a.app.app_context():
            db = a.get_db()
            for name, role in [('shift', 'team_member'), ('lead1', 'data_agent'), ('lead2', 'data_agent')]:
                db.execute(
                    "INSERT INTO users(username,role,password_hash,team_creator_id) VALUES (?,?,'x',?)",
                    (name, role, team),
                )
                ids[name] = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            for idx, (profile, start, end) in enumerate(
                [
                    ('old', '2026-02-10 13:00:00', '2026-02-10 14:00:00'),
                    ('old', '2026-02-10 15:00:00', '2026-02-11 16:00:00'),
                    ('new', '2026-02-11 16:00:00', None),
                ]
            ):
                db.execute(
                    """INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at,ended_at)
                    VALUES (?,?,?,2,?,?,?)""",
                    (f's{idx}', profile, ids['shift'], team, start, end),
                )
            for lead, when in [('lead1', '2026-02-10 17:00:00'), ('lead2', '2026-02-11 04:00:00')]:
                db.execute(
                    """INSERT INTO staff_review_log(id,profile_id,to_stage,action,target_team_id,
                    target_lead_id,occurred_at) VALUES (?,'old','confirmed','test',?,?,?)""",
                    (lead, team, ids[lead], when),
                )
            db.commit()

        assignments = upload(b'Caso,Agente,Fecha asignacion\nE,shift,2026-02-10\nF,shift,2026-02-11')
        self.assertEqual(assignments['unmatched_rows'], 1)

        def owner(case):
            return sql(
                f"SELECT staff_profile_id,lead_id,status FROM case_assignments WHERE external_case_id='{case}'"
            )[0]

        self.assertEqual(owner('E'), dict(staff_profile_id='old', lead_id=ids['lead1'], status='active'))
        self.assertEqual(owner('F')['status'], 'unmatched')
        self.assertIsNone(owner('F')['staff_profile_id'])
        issue = call('imports/' + assignments['id'])['issues'][0]
        call('issues/' + issue['id'] + '/resolve', dict(staff_number='old'))
        self.assertEqual(owner('F')['lead_id'], ids['lead2'])

        payments = upload(
            b'Caso,Agente,Fecha,Pago,Referencia\n'
            b'E,shift,2026-02-10,1,D1\nE,shift,2026-02-11,2,D2\n'
            b'E,shift,2026-02-11 11:59:59,3,D3\nE,shift,2026-02-11 12:00:00,4,D4\n'
            b'E,shift,2026-02-10 00:00:00,5,D5\nE,unknown,2026-02-10,6,D6',
            'repayment',
        )

        def recipients():
            return {
                r['external_tx_id']: (r['staff_profile_id'], r['lead_id'])
                for r in sql(
                    "SELECT external_tx_id,staff_profile_id,lead_id FROM case_repayments WHERE external_tx_id LIKE 'D%'"
                )
            }

        self.assertEqual(
            recipients(),
            {
                'D1': ('old', ids['lead1']),
                'D2': (None, None),
                'D3': ('old', ids['lead2']),
                'D4': ('new', None),
                'D5': (None, None),
                'D6': (None, None),
            },
        )
        for i in call('imports/' + payments['id'])['issues']:
            call('issues/' + i['id'] + '/resolve', dict(staff_number='old'))
        self.assertEqual(recipients()['D5'], ('old', None))
        self.assertEqual(recipients()['D6'], ('old', ids['lead1']))

        for condition in ('is_active=0', "is_active=1,deleted_at='2026-02-15'"):
            with a.app.app_context():
                db = a.get_db()
                db.execute(f'UPDATE users SET {condition} WHERE id=?', (team,))
                db.commit()
            self.assertEqual(
                call(f'imports/{batch["id"]}?team_id={team}', who='root')['batch']['id'], batch['id']
            )
            call('clients', dict(data, team_id=team, code='blocked'), 403, 'root')
        self.assertEqual(parser.money('1,234.56'), 1234560000)
        self.assertEqual(parser.money('0.000001'), 1)
        with self.assertRaises(ValueError):
            parser.money('0.0000001')


class Analytics(base.PolicyTest):
    def check_policy(self, a):
        import csv
        from datetime import datetime, timedelta

        ids = {}
        with a.app.app_context():
            db = a.get_db()
            schema.init(db)
            for name, role in [
                ('boss', 'team_admin'),
                ('other', 'team_admin'),
                ('lead', 'data_agent'),
                ('u1', 'team_member'),
                ('u2', 'team_member'),
                ('hr', 'hr_recruiter'),
                ('trainer', 'trainer'),
            ]:
                db.execute(
                    "INSERT INTO users(username,role,password_hash,team_creator_id) VALUES (?,?,'x',?)",
                    (name, role, ids.get('boss') if role != 'team_admin' else None),
                )
                ids[name] = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            team = ids['boss']
            ids['admin'] = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='fixture'")
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                          VALUES ('p','N123','=Ana',?,?,1,?,'2023-01-01')""",
                (team, ids['lead'], team),
            )
            for user in ('u1', 'u2'):
                db.execute(
                    """INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                              VALUES (?,'p',?,?,?,'2023-01-01')""",
                    (user, ids[user], int(user[1]), team),
                )
            db.commit()

        def req(path, body=None, who='boss', status=200):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=ids[who], session_token='fixture')
            url = '/api/cases/' + path
            res = (
                c.get(url)
                if body is None
                else c.post(url, data=body) if 'file' in body else c.post(url, json=body)
            )
            self.assertEqual(res.status_code, status, (path, who, res.status_code, res.json))
            return res.json if res.is_json else res.data

        req('priority', status=403)
        with a.app.app_context():
            db = a.get_db()
            for uid in (team, ids['other']):
                db.execute(
                    """INSERT INTO business_access(uid,team_id,settings)
                              VALUES (?,?,'{"case_import":true,"staff_onboarding":true}')""",
                    (uid, uid),
                )
            db.commit()
        cid = req('clients', dict(code='C', name='C', country='mx', currency='MXN'), status=201)['id']
        query = f'?client_id={cid}&date_from=2024-01-01&date_to=2024-01-31'
        for path in ('priority', 'performance', 'performance/export'):
            for role in ('u1', 'lead', 'trainer', 'hr', 'other'):
                req(path + query, who=role, status=403)
            req(path + query, who='admin', status=400)
            req(path + query + f'&team_id={team}', who='admin')
        req('priority' + query + '&per_page=101', status=400)
        req('performance' + query + '&group_by=agent', status=400)

        def upload(kind, data):
            r = req(
                'imports/commit',
                dict(client_id=cid, kind=kind, file=(BytesIO(data.encode()), 'data.csv')),
                status=201,
            )
            self.assertEqual(r['error_rows'], 0)

        upload(
            'assignment',
            'Caso,Agente,Fecha asignacion,principal,Saldo,Tramo,Telefono,dpd\n'
            'A,u1,2024-01-10,100,550,M0,5512345678,5\nB,u2,2024-01-11,200,200,M1,5512345679,35\n'
            'C,unknown,2024-01-11,90,90,M1,5512345680,31',
        )
        upload(
            'repayment',
            'Caso,Fecha,Pago,Referencia\nA,2024-01-12,100,T1\nB,2024-01-12,200,T2\nC,2024-01-12,10,T3',
        )
        q = req('priority' + query)
        self.assertIsNone(q['rule'])
        self.assertEqual(q['total'], 1)
        self.assertEqual(q['items'][0]['priority_score'], 0)
        self.assertEqual(req('priority' + query + '&only_open=0')['total'], 3)
        with a.app.app_context():
            db = a.get_db()
            db.execute(
                """INSERT INTO contacts(name,phone,remark,created_at,next_follow_up_at,created_by)
                VALUES ('p','+52 5512345678','Promesa de pago','2023-12-01','2024-01-01',?)""",
                (team,),
            )
            for uid, status in [(team, 'failed'), (ids['other'], 'sent')]:
                db.execute(
                    "INSERT INTO sms_records(created_by,phone,content,status) VALUES (?,'5512345678','x',?)",
                    (uid, status),
                )
            db.execute(
                """INSERT INTO voice_records(created_by,phone,script,initiated_at)
                          VALUES (?,'5512345679','x',?)""",
                (ids['u1'], datetime.utcnow() - timedelta(days=2)),
            )
            db.commit()

        def activate(kind, spec, client=None):
            rid = req('rules', dict(kind=kind, name='Test', spec=spec, client_id=client), status=201)['id']
            req('rules/' + rid + '/activate', {})
            return rid

        weights = dict(
            dpd_weights={'M0': 7},
            amount_weights={'medium': 9},
            no_touch_days_bonus=2,
            promise_overdue_bonus=11,
        )
        general = activate('priority_scoring', weights)
        row = req('priority' + query)['items'][0]
        self.assertEqual(
            (row['remaining_micros'], row['priority_score'], row['staff_number']), (450000000, 87, 'N123')
        )
        self.assertEqual(
            row['score_breakdown'],
            dict(dpd_score=7, amount_score=9, no_touch_score=60, promise_overdue_score=11),
        )
        self.assertNotIn('identity_hash', row)
        self.assertEqual(
            req('priority' + query + '&only_open=0&staff_profile_id=p&bucket=M1')['items'][0][
                'no_touch_days'
            ],
            2,
        )
        specific = activate('priority_scoring', dict(weights, promise_overdue_bonus=0), cid)
        self.assertEqual(req('priority' + query)['rule']['id'], specific)
        self.assertEqual(
            req('priority' + query + '&rule_version_id=' + general)['items'][0]['priority_score'], 87
        )
        paged = 'priority'+query+'&only_open=0&per_page=1'
        self.assertEqual(req(paged+'&page=2')['items'][0]['external_case_id'], 'C')
        self.assertEqual(req(paged+'&page=3')['items'][0]['external_case_id'], 'B')
        self.assertEqual(req(paged+'&lead_id='+str(ids['lead']))['total'],2)
        with patch('cases.analytics.CASE_LIMIT',1):
            req(paged,status=400)
        req('performance' + query + '&rule_version_id=' + general, status=403)
        self.assertEqual(req('performance' + query)['summary']['bonus_micros'], 0)
        tier = dict(min=1800, max=2000, rate_bps=100, flat_bonus_micros=2)
        rid = activate(
            'bonus_tiers',
            dict(metric='recovery_rate', buckets={'M0': [tier], 'M1': [dict(tier, min=10000, max=10000)]}),
        )
        payments_only = req('performance'+query.replace('2024-01-01','2024-01-12'))['summary']
        self.assertEqual((payments_only['assigned_count'],payments_only['collected_count'],
                          payments_only['recovery_rate_bps']),(0,2,0))
        report = req('performance' + query)
        self.assertEqual(len(report['items']), 1)
        self.assertEqual(
            report['summary'],
            dict(
                assigned_count=2,
                assigned_amount_micros=750000000,
                collected_count=2,
                collected_amount_micros=300000000,
                bonus_micros=3000004,
                recovery_rate_bps=4000,
                unmatched_count=2,
                unmatched_amount_micros=100000000,
            ),
        )
        self.assertEqual([b['recovery_rate_bps'] for b in report['items'][0]['buckets']], [1818, 10000])
        self.assertEqual(req('performance' + query + '&group_by=lead')['items'][0]['lead_id'], ids['lead'])
        activate(
            'bonus_tiers',
            dict(metric='collected_amount', buckets={'M1': [dict(tier, min=200000000, max=200000000)]}),
            cid,
        )
        self.assertEqual(req('performance' + query)['summary']['bonus_micros'], 2000002)
        raw = req('performance/export' + query + '&rule_version_id=' + rid)
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        exported = list(csv.DictReader(raw.decode('utf-8-sig').splitlines()))
        self.assertEqual((exported[0]['staff_name'], exported[0]['bonus_micros']), ("'=Ana", '3000004'))


class Cleaning(unittest.TestCase):
    def test_ambiguous_amounts_and_serial_bounds(self):
        for raw in ('1,000', '$5,000', '1.000'):
            with self.assertRaisesRegex(ValueError, 'decimal_sep'):
                parser.money(raw)
        self.assertEqual(parser.money('1,000', '.'), 1000000000)
        self.assertEqual(parser.money('1.000', ','), 1000000000)
        self.assertEqual(parser.money('1,000', ','), 1000000)
        self.assertEqual(parser.money('0.125'), 125000)
        self.assertEqual(parser.money('1,234,567'), 1234567000000)
        for raw in ('0', '1', '19999', '80001'):
            with self.assertRaises(ValueError):
                parser.stamp(raw)

    def test_excel_decimal_cells(self):
        from datetime import date, datetime
        from zipfile import ZipFile
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.append(['Caso', 'DPD', 'Telefono', 'Principal', 'Pago', 'Fecha'])
        sheet.append(['EX', 15.0, 5512345678.0, 10.125, 10.125, date(2026, 2, 10)])
        sheet.append(['EY', 15, 5512345678, 10.125, 10.125, datetime(2026, 2, 10)])
        original, modified = BytesIO(), BytesIO()
        book.save(original)
        # openpyxl itself normally strips the .0 when writing numeric cells.
        with ZipFile(original) as src, ZipFile(modified, 'w') as dst:
            for name in src.namelist():
                data = src.read(name)
                if name.endswith('sheet1.xml'):
                    for raw in (b'15', b'5512345678'):
                        self.assertIn(b'<v>' + raw + b'</v>', data)
                        data = data.replace(b'<v>' + raw + b'</v>', b'<v>' + raw + b'.0</v>')
                dst.writestr(name, data)
        mapping, (_, row), (_, midnight) = parser.records(modified.getvalue(), 'dirty.xlsx', {})
        parsed = parser.clean(row, 'assignment', mapping, '2026-02-10', 'MXN')
        self.assertEqual(
            (parsed['dpd'], parsed['phone_tail'], parsed['principal_micros']), (15, '5512345678', 10125000)
        )
        self.assertTrue(parser.clean(row, 'repayment', mapping, None, 'MXN')['_date_only'])
        self.assertFalse(parser.clean(midnight, 'repayment', mapping, None, 'MXN')['_date_only'])

    def test_cleaning(self):
        self.assertEqual(parser.money('1.234.567,123456'), 1234567123456)
        self.assertEqual(parser.money('$ 1,200.00'), 1200000000)
        self.assertEqual(parser.money('9223372036854.775807'), 2**63 - 1)
        self.assertEqual(parser.stamp('01/31/2025')[1], '2025-01-31')
        self.assertEqual(parser.stamp('45658')[1], '2025-01-01')
        for invalid in ['-2', '1e10', '24,23,23', '9223372036854.775808', '1.0000001']:
            with self.assertRaises(ValueError):
                parser.money(invalid)
        header, (_, row) = parser.records(
            'caso;teléfono;capital\nX;5551234567;10\n'.encode('latin1'), 'test.csv', {}
        )
        self.assertEqual(row['phone'], '5551234567')
        self.assertEqual(header['columns']['principal'], 'capital')
        for data in (b'caso\n' + b'x\n' * 50001, b'caso\n' + b'x' * parser.LIMIT):
            with self.assertRaises(ValueError):
                for _ in parser.records(data, 'bad.csv', {}):
                    pass
