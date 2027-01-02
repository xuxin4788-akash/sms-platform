"""Isolated fixtures for portable policy, history, import and privilege tests."""

from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
import json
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
                for table in ('case_stages', 'case_account_stages'):
                    db.execute(f'GRANT DELETE ON {table} TO sms_runtime')
                    with self.assertRaisesRegex(Exception, 'Invalid cases permissions'):
                        db.execute(schema.contract())
                    db.rollback()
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
        call('clients/' + cid, dict(is_active=False), method='PUT')
        call('rules', dict(spec, client_id=cid), 409)
        call('clients/' + cid, dict(is_active=True), method='PUT')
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
            {'ignored_columns': 'phone'},
            {'ignored_columns': ['phone', 'phone']},
            {'ignored_columns': ['bad']},
            {'ignored_columns': [123]},
            {'ignored_columns': ['phone'], 'columns': {'phone': 'Celular'}},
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
        def probe(raw=csv, filename='sheet.csv', status=200, who='boss', **opts):
            return call('imports/headers', dict(file=(BytesIO(raw), filename), **opts), status, who)

        with patch('cases.routes.lock_users') as locks:
            header = probe(kind='assignment')
            locks.assert_not_called()
        self.assertEqual(header['sheets'], [])
        self.assertEqual(header['header_row'], 2)
        self.assertEqual(header['suggested']['total_due'], 'Saldo')
        for secret in ('V123456', '1234567890', 'foreign'):
            self.assertNotIn(secret, str(header))
        probe(who='agent', status=403)
        probe(team_id=ids['other'], status=403)
        for row in ('0', '50001', '3', '1.1'):
            probe(header_row=row, status=400)
        probe(kind='unknown', status=400)
        probe(b'Custom,ClientX\nSecret,Alice', header_row='2', status=400)
        probe(b'Custom,ClientX', header_row='99', status=400)
        probe(b'Alice,04123456789', status=400)
        probe(b'case,' + b'a,' * 256, status=400)
        self.assertEqual(probe(b'Title,Report\nRef,Debt,AgentX\nx,y,z')['header_row'], 2)
        self.assertEqual(probe(b'Title\nRef;Debt\nx;y')['headers'], ['Ref', 'Debt'])
        self.assertEqual(probe(b'Case ID,case_id,Amount')['duplicate_headers'], ['Case ID'])
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(['Caso', 'Nombre'])
        sheet = book.create_sheet('Pagos')
        sheet.append(['Reporte'])
        sheet.append(['Caso', 'Monto', 'Fecha', 'Saldo'])
        sheet.append(['Secret', 30, '2025-01-01', 50])
        stream = BytesIO()
        book.save(stream)
        xlsx = stream.getvalue()
        self.assertEqual(probe(xlsx, 'x.xlsx')['sheets'], ['Sheet', 'Pagos'])
        result = probe(xlsx, 'x.xlsx', sheet_name='Pagos', header_row='2', kind='repayment')
        self.assertEqual(result['sheet_name'], 'Pagos')
        self.assertEqual(result['suggested'], dict(external_case_id='Caso', paid_amount='Monto', paid_at='Fecha'))
        self.assertNotIn('Secret', str(result))
        probe(xlsx, 'x.xlsx', sheet_name='missing', status=400)
        prev = upload(csv, action='preview')
        self.assertEqual(prev['mapping']['header_row'], 2)
        self.assertNotIn('V123456', str(prev))
        self.assertFalse(sql('SELECT id FROM case_import_batches'))
        batch = upload(csv)
        self.assertEqual(call('clients')['clients'][0]['batch_count'], 1)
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
        call('rules/' + first['id'] + '/archive', {})
        upload(csv+b'\n',rule_version_id=first['id'],status=409)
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

        # One active rule serves both sheets. Explicit columns own their indices.
        columns = dict(principal='Saldo',paid_date_ve='paid_date',paid_amount='Cobrado')
        shared = call('rules',dict(spec,client_id=cid,spec=dict(columns=columns)),201)
        call('rules/'+shared['id']+'/activate',{})
        for kind,raw,expected in [
            ('assignment',b'Caso,Saldo\nshared,150\n',dict(principal='Saldo')),
            ('repayment',b'Caso,Cobrado,paid_date\nshared,10,2026-01-07\n',
             dict(paid_amount='Cobrado',paid_date_ve='paid_date')),
        ]:
            for action in ('preview','commit'):
                result = upload(raw,kind,action)
                self.assertEqual(result['rule_version_id'],shared['id'])
                self.assertEqual(result['valid_rows'],1)
                if action=='preview':
                    self.assertEqual(result['mapping']['columns'],dict(expected,external_case_id='Caso'))
        self.assertEqual(sql("SELECT principal_micros FROM case_assignments WHERE external_case_id='shared'")[0]['principal_micros'],150000000)
        self.assertEqual(sql("SELECT paid_date_ve FROM case_repayments WHERE external_case_id='shared'")[0]['paid_date_ve'],'2026-01-07')
        upload(b'Caso,Saldo,Saldo\nA,1,2',action='preview',status=400)
        upload(b'Caso,Capital\nA,1',action='preview',status=400)
        upload(b'Caso,Saldo\nA,1',action='preview',status=400,
               mapping='{"columns":{"principal":"Saldo","total_due":"Saldo"}}')

        upload(b'Caso,Saldo\nA,1',action='preview',status=400,
               mapping='{"columns":{"principal":"Caso"}}')

        custom = call('rules', dict(spec, spec={'columns': {'external_case_id': ['Mi clave', 'ExpX']}}), 201)
        custom_csv = b'Big;report;title;line\nExpX;Saldo\nsecret;10'
        custom_header = probe(custom_csv, rule_version_id=custom['id'])
        self.assertEqual(custom_header['header_row'], 2)
        self.assertEqual(custom_header['suggested']['external_case_id'], 'ExpX')
        self.assertEqual(custom_header['headers'], ['ExpX', 'Saldo'])
        self.assertNotIn('secret', str(custom_header))
        probe(custom_csv, rule_version_id=custom['id'], header_row='3', status=400)
        probe(custom_csv, rule_version_id=custom['id'], who='other', status=403)
        scoring['dpd_weights']['M0'] = 1
        other_rule = call('rules', dict(spec, kind='priority_scoring', spec=scoring), 201)
        probe(custom_csv, rule_version_id=other_rule['id'], status=400)
        self.assertEqual(probe(custom_csv, external_case_id='ExpX')['header_row'], 1)

        ignored = upload(b'Caso,phone,Saldo\nignore-phone,invalid,invalid', action='preview',
                         override='{"ignored_columns":["phone","total_due"]}')
        self.assertEqual(ignored['valid_rows'], 1)
        self.assertEqual(ignored['mapping']['columns'], {'external_case_id': 'Caso'})
        paid = upload(b'Caso,paid_at,paid_date_ve,Pago\nshared,2026-01-01,2026-01-08,15',
                      'repayment', 'preview', override='{"ignored_columns":["paid_at"]}')
        self.assertNotIn('paid_at', paid['mapping']['columns'])
        self.assertEqual(paid['preview'][0]['paid_date_ve'], '2026-01-08')
        self.assertEqual(paid['mapping']['ignored_columns'], ['paid_at'])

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

        def req(path, body=None, who='boss', status=200, method='POST'):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=ids[who], session_token='fixture')
            url = '/api/cases/' + path
            res = (
                c.get(url)
                if body is None
                else c.post(url, data=body) if 'file' in body else c.open(url, method=method, json=body)
            )
            self.assertEqual(res.status_code, status, (path, who, res.status_code, res.json))
            return res.json if res.is_json else res.data

        with patch('cases.routes.lock_users') as locks:
            for body in ({}, {'account_ids': []}, {'account_ids': 'bad'}):
                req('account-stages/assign', body, status=403)
            locks.assert_not_called()
        req('stages', status=403)
        req('priority', status=404)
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
        for path in ('performance', 'performance/export'):
            for role in ('u1', 'lead', 'trainer', 'hr', 'other'):
                req(path + query, who=role, status=403)
            req(path + query, who='admin', status=400)
            req(path + query + f'&team_id={team}', who='admin')
        for role in ('u1', 'lead', 'trainer', 'hr'):
            req('stages', who=role, status=403)
            req('account-stages', who=role, status=403)
        req('stages', who='admin', status=400)
        req('stages', dict(client_id=cid, sort_order=0, code='x!', name='A'), status=400)
        req('stages', dict(client_id=cid, sort_order=0, code='SIN_ETAPA', name='A'), status=400)
        other_cid = req(
            'clients', dict(code='C', name='C', country='MX', currency='MXN'), who='other', status=201
        )['id']
        first = req('stages', dict(client_id=cid, code='D0', name='Day', sort_order=10), status=201)['id']
        created = req('stages', dict(client_id=cid, code='S1'), status=201)
        self.assertEqual((created['name'], created['sort_order']), ('S1', 0))
        second = created['id']
        foreign = req(
            'stages',
            dict(client_id=other_cid, code='D0', name='Other', sort_order=0),
            who='other',
            status=201,
        )['id']
        req('stages', dict(client_id=cid, code='d0', name='Conflict', sort_order=0), status=409)
        req('stages/' + first, dict(code='Other'), method='PUT', status=400)
        req('stages/' + first, dict(name='New name'), method='PUT')
        u1, u2 = ids['u1'], ids['u2']
        path = 'account-stages/assign'
        history = f'account-stages/{u1}/history'
        req(history, who='other', status=403)

        def assign(accounts, sid, day, status=200):
            return req(
                path, dict(account_ids=accounts, stage_id=sid, effective_date=day, note='Test'), status=status
            )

        with a.app.app_context():
            db = a.get_db()
            db.execute(
                "INSERT INTO users(username,role,team_creator_id,password_hash) VALUES ('outside','team_member',?,'x')",
                (ids['other'],),
            )
            outside = db.execute("SELECT id FROM users WHERE username='outside'").fetchone()['id']
            db.execute("UPDATE users SET is_active=0 WHERE id=?", (u2,))
            db.commit()
        with patch('cases.routes.lock_users') as locks:
            assign([u1] * 501, first, '2024-01-01', 400)
            for invalid in (u2, ids['lead'], ids['hr'], ids['trainer'], team, outside):
                assign([u1, invalid], first, '2024-01-01', 403)
            locks.assert_not_called()
        assign([u1], foreign, '2024-01-01', 403)
        assign([u1], first, '2024-02-30', 400)
        self.assertEqual(req(history)['history'], [])
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET is_active=1 WHERE id=?", (u2,))
            db.commit()
        self.assertEqual(assign([u1, u2], first, '2024-01-01')['changed'], 2)
        self.assertEqual(assign([u1, u2], first, '2024-01-02')['changed'], 0)
        self.assertEqual(req('clients')['clients'][0]['active_account_count'], 2)
        self.assertEqual([r['account_count'] for r in req('stages')['stages']], [0, 2])
        account = req('account-stages?q=u1&stage_id=' + first)['accounts'][0]
        self.assertEqual(
            (account['staff_number'], account['lead_id'], account['stage_code']), ('N123', ids['lead'], 'D0')
        )
        with a.app.app_context():
            db = a.get_db()
            with self.assertRaises(Exception) as duplicate:
                db.execute(
                    """INSERT INTO case_account_stages(id,team_id,account_id,stage_id,started_at,assigned_by,created_at)
                         SELECT 'duplicate',team_id,account_id,stage_id,started_at,assigned_by,created_at
                         FROM case_account_stages WHERE account_id=?""",
                    (u1,),
                )
            self.assertIn('unique', str(duplicate.exception).lower())
            db.rollback()
        assign([u1], second, '2024-01-15')
        assign([u1, u2], None, '2024-01-14', 409)
        rows = req(history)['history']
        self.assertEqual([r['code'] for r in rows], ['S1', 'D0'])
        self.assertEqual(rows[1]['ended_at'], '2024-01-15 04:00:00')
        self.assertEqual(rows[0]['started_at'], rows[1]['ended_at'])
        req('stages/' + first, dict(is_active=False), method='PUT')
        assign([u1], first, '2024-01-16', 403)
        assign([u2], None, '2024-01-16')
        assign([u2], second, '2024-01-15', 409)
        self.assertEqual(
            [r['account_id'] for r in req('account-stages?stage_id=SIN_ETAPA')['accounts']], [u2]
        )
        req('performance' + query + '&stage_source=bad', status=400)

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

        def activate(kind, spec, client=None):
            rid = req('rules', dict(kind=kind, name='Test', spec=spec, client_id=client), status=201)['id']
            req('rules/' + rid + '/activate', {})
            return rid

        calendar = query
        query += '&stage_source=case_bucket'
        self.assertEqual(req('performance' + query)['summary']['bonus_micros'], 0)
        tier = dict(min=1800, max=2000, rate_bps=100, flat_bonus_micros=2)
        rid = activate(
            'bonus_tiers',
            dict(metric='recovery_rate', buckets={'M0': [tier], 'M1': [dict(tier, min=10000, max=10000)]}),
        )
        payments_only = req('performance' + query.replace('2024-01-01', '2024-01-12'))['summary']
        self.assertEqual(
            (
                payments_only['assigned_count'],
                payments_only['collected_count'],
                payments_only['recovery_rate_bps'],
            ),
            (0, 2, 0),
        )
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
                daily_bonus_micros=0,
                recovery_rate_bps=4000,
                count_recovery_rate_bps=10000,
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

        self.assertEqual(exported[0]['staff_country'], 've')
        self.assertEqual(exported[0]['count_recovery_rate_bps'], '10000')
        req('performance' + query + '&country=all', status=400)
        self.assertFalse(req('performance' + query + '&country=bo')['items'])
        entries = [
            dict(
                country=cc,
                **(dict(tl_mode='fixed') if cc == 've' else dict(tl_mode='percent', tl_rate_bps=1000)),
                bucket='M0',
                metric='count_recovery_rate',
                tiers=[
                    dict(
                        min=10000,
                        min_op='>=',
                        max=None,
                        max_op=None,
                        bonus_micros=flat,
                    )
                ],
            )
            for cc, flat in [('bo', 3), ('ve', 8)]
        ]
        original = activate('bonus_tiers', dict(mode='interval', entries=entries), cid)
        draft = dict(kind='bonus_tiers', client_id=cid, name='Test - copia')
        new_key = dict(entries[0], bucket='NEW')
        for blocks in (entries, entries[:1], [new_key, new_key]):
            result = req('rules', dict(draft, spec=dict(mode='interval', entries=blocks)), status=409)
            self.assertIn('同甲方', result['error'])
        duplicate = dict(draft, spec=dict(mode='interval', entries=entries))
        req('rules', dict(duplicate, previous_version_id=original), status=409)
        req('rules', dict(duplicate, client_id=other_cid), who='other', status=201)
        unsaved = dict(draft, spec=dict(mode='interval', entries=[new_key]))
        req('rules', unsaved, status=201)
        req('rules', unsaved, status=409)
        for bad in (dict(entries[0], tl_rate_bps=999), dict(entries[1], tl_mode='percent', tl_rate_bps=1000)):
            req('rules', dict(draft, spec=dict(mode='interval', entries=[bad])), status=400)
        for group in ['lead', 'staff']:
            current = req('performance' + query + '&country=ve&group_by=' + group)
            self.assertEqual(current['summary']['bonus_micros'], 8)
            self.assertEqual(current['items'][0]['count_recovery_rate_bps'], 10000)
        upload(
            'assignment',
            'Caso,Agente,Fecha asignacion,principal,Tramo\nD,u1,2024-01-15,300,M0\nE,u2,2024-01-20,90,M0\nF,N123,2024-01-20,10,M0',
        )
        upload('repayment', 'Caso,Fecha,Pago,Referencia\nA,2024-01-18,50,T4\nD,2024-01-16,100,T5')
        stage_rule = activate(
            'bonus_tiers',
            dict(
                metric='collected_amount',
                buckets={
                    'D0': [dict(tier, min=0, max=500000000, rate_bps=100, flat_bonus_micros=0)],
                    'S1': [dict(tier, min=0, max=500000000, rate_bps=200, flat_bonus_micros=0)],
                },
            ),
            cid,
        )
        report = req('performance' + calendar)
        self.assertEqual(report['stage_source'], 'account_stage')
        self.assertEqual(report['rule']['id'], stage_rule)
        parts = report['items'][0]['buckets']
        self.assertEqual(
            [
                (r['bucket'], r['assigned_amount_micros'], r['collected_amount_micros'], r['bonus_micros'])
                for r in parts
            ],
            [
                ('D0', 750000000, 300000000, 3000000),
                ('S1', 300000000, 150000000, 3000000),
                ('SIN_ETAPA', 100000000, 0, 0),
            ],
        )
        self.assertEqual(report['summary']['bonus_micros'], 6000000)
        self.assertEqual(
            req('performance' + calendar + '&bucket=S1&group_by=lead')['summary']['collected_count'], 2
        )
        raw = req('performance/export' + calendar)
        self.assertIn('SIN_ETAPA', raw.decode('utf-8-sig'))
        with a.app.app_context():
            db = a.get_db()
            db.execute(
                "UPDATE case_account_stages SET ended_at='2024-01-15 10:00:00' WHERE account_id=? AND stage_id=?",
                (u1, first),
            )
            db.execute(
                "UPDATE case_account_stages SET started_at='2024-01-15 10:00:00' WHERE account_id=? AND stage_id=?",
                (u1, second),
            )
            db.commit()
        self.assertEqual(req('performance' + calendar + '&bucket=SIN_ETAPA')['summary']['assigned_count'], 3)

        # In February u1 stays in S1. u2 differs, agrees, then expires at VE midnight.
        late = req('stages', dict(client_id=cid, code='M1', name='Late', sort_order=0), status=201)['id']
        assign([u2], late, '2024-02-01')
        assign([u2], second, '2024-02-02')
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2024-02-03 04:00:00' WHERE id='u2'")
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                   VALUES ('q','N456','Luis',?,?,1,?,'2023-01-01')""",
                (team, ids['lead'], team),
            )
            db.commit()
        upload(
            'assignment',
            'Caso,Agente,Fecha asignacion,principal,Tramo\n'
            'G,u1,2024-02-01,100,M0\nH,N123,2024-02-01,20,M0\n'
            'I,N123,2024-02-02,30,M0\nJ,N123,2024-02-03,40,M0',
        )
        upload(
            'repayment',
            'Caso,Agente,Fecha,Pago,Referencia\nG,N123,2024-02-01,50,T6\nG,N456,2024-02-01,10,T7',
        )

        def feb(day):
            date = f'2024-02-0{day}'
            result = req(f'performance?client_id={cid}&date_from={date}&date_to={date}')
            return {(r['staff_profile_id'], b['bucket']): b for r in result['items'] for b in r['buckets']}

        rows = feb(1)
        stage = rows['p', 'S1']
        self.assertEqual(
            (
                stage['assigned_amount_micros'],
                stage['collected_amount_micros'],
                stage['recovery_rate_bps'],
                stage['bonus_micros'],
            ),
            (100000000, 50000000, 5000, 1000000),
        )
        self.assertEqual(rows['p', 'SIN_ETAPA']['assigned_amount_micros'], 20000000)
        self.assertEqual(rows['q', 'SIN_ETAPA']['collected_amount_micros'], 10000000)
        self.assertEqual(feb(2)['p', 'S1']['assigned_amount_micros'], 30000000)
        self.assertEqual(feb(3)['p', 'S1']['assigned_amount_micros'], 40000000)
        with a.app.app_context():
            self.assertEqual(
                a.get_db()
                .execute(
                    "SELECT count(*) AS n FROM case_repayments WHERE client_id=? AND paid_date_ve='2024-02-01' AND account_id IS NULL",
                    (cid,),
                )
                .fetchone()['n'],
                2,
            )

        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_profiles SET country='bo' WHERE id='q'")
            db.commit()
        for entry in entries:
            entry['tiers'][0]['min'] = 0
        update = dict(draft, spec=dict(mode='interval', entries=entries), previous_version_id=original)
        req('rules', dict(update, previous_version_id=None), status=409)
        rid = req('rules', update, status=201)['id']
        req('rules', update, status=409)
        req('rules/' + rid + '/activate', {})
        mixed = (
            f'performance?client_id={cid}&date_from=2024-02-01&date_to=2024-02-01'
            '&stage_source=case_bucket&group_by=lead'
        )
        result = req(mixed)['items'][0]
        self.assertIsNone(result['staff_country'])
        self.assertEqual(result['bonus_micros'], 0)
        self.assertIsNone(result['bonus_currency'])
        by_staff = mixed.replace('group_by=lead', 'group_by=staff')
        totals = req(by_staff)['summary']
        self.assertEqual((totals['bonus_micros'], totals['bonus_currency']), (0, None))
        self.assertEqual((totals['bonus_usdt_micros'], totals['bonus_bob_micros']), (8, 3))
        for cc, currency in [('bo', 'BOB'), ('ve', 'USDT')]:
            filtered = req(mixed + '&country=' + cc)
            self.assertEqual(filtered['summary']['bonus_currency'], currency)
            self.assertEqual(filtered['items'][0]['buckets'][0]['bonus_currency'], currency)
        raw = req(by_staff.replace('performance?', 'performance/export?'))
        exported = csv.DictReader(raw.decode('utf-8-sig').splitlines())
        self.assertEqual({r['bonus_currency'] for r in exported}, {'USDT', 'BOB'})
        self.assertEqual(req(mixed + '&country=ve')['summary']['bonus_micros'], 8)
        self.assertEqual(req(mixed + '&country=bo')['summary']['bonus_micros'], 3)


        prior = req(mixed + '&rule_version_id=' + rid)
        source = next(r for r in req('rules')['rules'] if r['id']==rid)
        changed = dict(entries[0], bucket='NEW')
        target = dict(draft, client_id=None, spec=dict(mode='interval',entries=[changed]))
        req('rules/'+rid+'/archive', {}, status=409)
        replaced = req('rules', dict(target,replace_version_id=rid),status=201)
        self.assertTrue(replaced['is_active'])
        self.assertGreater(replaced['version'],source['version'])
        self.assertNotIn(rid,[r['id'] for r in req('rules')['rules']])
        old = next(r for r in req('rules?include_archived=1')['rules'] if r['id']==rid)
        self.assertTrue(old['archived_at'] and old['archived_by']==team and not old['is_active'])
        self.assertEqual(req(mixed+'&rule_version_id='+rid),prior)
        req('rules/'+rid+'/activate',{},status=409)
        req('rules',dict(target,replace_version_id=rid),status=409)
        path='rules/'+replaced['id']
        for action in ('deactivate','deactivate','archive','archive'):
            req(path+'/'+action,{})
        fresh=req('rules',dict(target,activate_new=True),status=201)
        req('rules/'+fresh['id']+'/archive',dict(deactivate=True))
        req('rules/'+fresh['id']+'/activate',{},status=409)

        def interval(bonus):
            tier = dict(entries[0]['tiers'][0], bonus_micros=bonus)
            return dict(mode='interval', entries=[dict(entries[0], tiers=[tier])])

        # Legacy version creation left both predecessors unarchived.
        for edit, amount in [('rename', 5), ('amount', 6)]:
            with self.subTest(edit=edit):
                client = req('clients', dict(code=edit, name=edit, country='mx', currency='MXN'), status=201)
                rule = dict(draft, client_id=client['id'])

                v1 = req('rules', dict(rule, spec=interval(4)), status=201)
                v2 = req('rules', dict(rule, spec=interval(5), previous_version_id=v1['id']), status=201)
                unarchived_ids = {r['id'] for r in req('rules')['rules'] if not r['archived_at']}
                self.assertTrue({v1['id'], v2['id']} <= unarchived_ids)
                name = 'Renamed' if edit == 'rename' else rule['name']
                change = dict(rule, name=name, spec=interval(amount), replace_version_id=v2['id'])
                v3 = req('rules', change, status=201)
                self.assertEqual((v1['version'], v2['version'], v3['version']), (1, 2, 3))
                versions = {r['id']: r for r in req('rules?include_archived=1')['rules']}
                self.assertTrue(versions[v2['id']]['archived_at'])
                self.assertFalse(versions[v1['id']]['archived_at'])
                self.assertFalse(versions[v3['id']]['archived_at'])
                self.assertEqual(v3['name'], name)
                self.assertEqual(json.loads(v3['spec_json'])['entries'][0]['tiers'][0]['bonus_micros'], amount)
                req('rules', dict(change, replace_version_id=v1['id']), status=409)
                req('rules', dict(rule, spec=dict(mode='interval', entries=[new_key])), status=201)
                expanded = interval(amount)
                expanded['entries'].append(new_key)
                req('rules', dict(change, replace_version_id=v3['id'], spec=expanded), status=409)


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


class StageFiles(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import load_workbook, Workbook

        with a.app.app_context():
            db = a.get_db()
            schema.init(db)

            def user(name, team=None):
                return db.execute(
                    """INSERT INTO users(username,role,team_creator_id,password_hash,session_token,full_name)
                    VALUES (?,?,?,'x','fixture','=2+3') RETURNING id""",
                    (name, 'team_member' if team else 'team_admin', team),
                ).fetchone()['id']

            team = user('boss')
            other = user('other')
            user('outside', other)
            first = user('alice', team)
            user('bob', team)
            db.execute(
                """INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,'{"case_import":true}')""",
                (team, team),
            )
            db.commit()
        c = a.app.test_client()
        url = '/api/cases/account-stages/'
        for uid in (first, other, team):
            with c.session_transaction() as s:
                s.update(user_id=uid, session_token='fixture')
            if uid != team:
                self.assertEqual(c.get(url + 'export').status_code, 403)
                self.assertEqual(c.post(url + 'import').status_code, 403)
        cid = c.post('/api/cases/clients', json=dict(code='A', name='A', country='MX', currency='MXN')).json[
            'id'
        ]
        for code in ['X', 'Y', 'Z']:
            sid = c.post(
                '/api/cases/stages', json=dict(client_id=cid, name=code, code=code, sort_order=0)
            ).json['id']
        c.put('/api/cases/stages/' + sid, json=dict(is_active=False))

        def download(query=''):
            r = c.get(url + 'export' + query)
            self.assertEqual(r.headers['Cache-Control'], 'private, no-store')
            self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
            return load_workbook(BytesIO(r.data))

        wb = download()
        self.assertEqual([r[0] for r in list(wb.active.values)[1:]], ['alice', 'bob'])
        self.assertEqual(wb.active['B2'].value, '=2+3')
        self.assertEqual(wb.active['B2'].data_type, 's')
        self.assertEqual([r[1] for r in list(wb['Etapas'].values)[1:]], ['X', 'Y', 'SIN_ETAPA'])
        self.assertTrue(wb.active.data_validations.dataValidation)
        self.assertEqual(download('?q=alice').active.max_row, 2)

        def upload(rows, status=200, day='2024-02-01'):
            if isinstance(rows, list):
                book = Workbook()
                book.active.append(['Usuario', 'Etapa', 'Cliente'])
                for row in rows:
                    book.active.append(row + ["A"])
            else:
                book = rows
            buf = BytesIO()
            book.save(buf)
            buf.seek(0)
            r = c.post(url + 'import', data=dict(file=(buf, 'data.xlsx'), note='default', effective_date=day))
            self.assertEqual(r.status_code, status, r.json)
            return r.json

        def history():
            return c.get(url + str(first) + '/history').json['history']

        for i in (2, 3):
            wb.active[f'E{i}'] = 'A'
            wb.active[f'F{i}'] = 'X'
        self.assertEqual(upload(wb, day='2024-01-01')['updated'], 2)
        wb = download()
        self.assertEqual(wb.active['F2'].value, 'X')
        wb.active['F2'] = 'Y'
        wb.active['G2'] = 'special'
        result = upload(wb)
        self.assertEqual((result['updated'], result['unchanged'], result['cleared']), (1, 1, 0))
        self.assertEqual(upload(wb)['unchanged'], 2)
        upload([['alice', 'X']] * 2001, 400)
        upload([['alice', 'X']], 400, '2024-02-31')
        upload([['alice', '=2+3']], 400)
        old = history()
        self.assertEqual([r['note'] for r in old], ['special', 'default'])
        self.assertEqual(old[1]['ended_at'], '2024-02-01 04:00:00')
        with patch('cases.routes.lock_users') as locks:
            bad = upload(
                [['alice', 'X'], ['outside', 'X'], ['unknown', 'Z'], ['bob', 'NO'], ['bob', 'X']], 400
            )
            self.assertEqual({e['row'] for e in bad['errors']}, {3, 4, 5, 6})
            locks.assert_not_called()
        self.assertEqual(upload([['bob', 'Y'], ['alice', 'X']], 409, '2024-01-15')['errors'][0]['row'], 3)
        self.assertEqual(history(), old)
        self.assertEqual(upload([['alice', 'sin_etapa']])['cleared'], 1)
        self.assertEqual(download().active['F3'].value, 'X')
        self.assertEqual(upload([['bob', '']])['cleared'], 1)
        upload([['bob', 'Y']], 409, '2024-01-30')

        # Exercise all five timeline chunks and the smaller SQL insert batches.
        from cases.imports import insert

        batch = [[f'agent{i}', 'X'] for i in range(2000)]
        with a.app.app_context():
            db = a.get_db()
            insert(
                db,
                'users',
                [
                    dict(username=name, role='team_member', team_creator_id=team, password_hash='x')
                    for name, _ in batch
                ],
            )
            db.commit()
        self.assertEqual(upload(batch)['updated'], 2000)
        self.assertEqual(upload([[name, ''] for name, _ in batch], day='')['cleared'], 2000)


class WorkbookLimits(unittest.TestCase):
    def test_reject_oversized_inputs_before_loading(self):
        from zipfile import ZIP_DEFLATED, ZipFile
        from werkzeug.datastructures import FileStorage
        from core.spreadsheet import read, LIMIT, InvalidSheet

        large = BytesIO()
        with ZipFile(large, 'w', ZIP_DEFLATED) as archive:
            archive.writestr('data.xml', b' ' * (10 * LIMIT + 1))
        large.seek(0)
        with patch('openpyxl.load_workbook') as loader:
            for file in (
                FileStorage(large, 'large.xlsx'),
                FileStorage(BytesIO(b' ' * (LIMIT + 1)), 'a.xlsx'),
                FileStorage(BytesIO(b'x'), 'x.csv'),
            ):
                with self.assertRaises(InvalidSheet):
                    read(file, 500, [])
            loader.assert_not_called()


class Intervals(unittest.TestCase):
    def test_integer_boundaries_and_precedence(self):
        from cases.rules import validate, simulate, MAX

        low = dict(
            min=None,
            min_op=None,
            max=10001,
            max_op='<',
            bonus_micros=0,
        )
        high = dict(
            low,
            min=10001,
            min_op='>=',
            max=None,
            max_op=None,
            bonus_micros=13,
        )

        def rule(tiers, metric='amount_recovery_rate'):
            return dict(mode='interval', entries=[dict(bucket='S', country='ve', metric=metric, tiers=tiers, tl_mode='fixed')])

        sample = dict(
            bucket='S',
            country='ve',
            collected_amount_micros=10001,
            recovery_rate_bps=10001,
            collected_count=10001,
            count_recovery_rate_bps=10001,
        )
        for metric in ('amount_recovery_rate', 'count_recovery_rate', 'collected_amount', 'collected_count'):
            spec = validate('bonus_tiers', rule([low, high], metric))
            self.assertEqual(simulate(spec, sample), 13)
            self.assertEqual(simulate(spec, dict(sample, collected_amount_micros=MAX, collected_count=MAX)), 13)
        for country in (None, '', 'all', 'mx'):
            self.assertEqual(simulate(spec, dict(sample, country=country)), 0)
            with self.assertRaises(ValueError):
                validate('bonus_tiers', dict(spec, entries=[dict(spec['entries'][0], country=country)]))
        self.assertEqual(simulate(spec, dict(sample, country='bo')), 0)
        spec['entries'].append(dict(spec['entries'][0], country='bo', tl_mode='percent', tl_rate_bps=1000, tiers=[dict(high, bonus_micros=MAX)]))
        self.assertEqual(simulate(validate('bonus_tiers', spec), dict(sample, country='bo')), MAX)
        spec['entries'][1]['tiers'][0]['bonus_micros'] = -MAX
        self.assertEqual(simulate(validate('bonus_tiers', spec), dict(sample, country='bo')), -MAX)
        spec['entries'] *= 2
        with self.assertRaises(ValueError):
            validate('bonus_tiers', spec)
        for tiers in (
            [low, low],
            [high, low],
            [dict(low, max_op='<='), high],
            [dict(low, max_op=None)],
            [dict(high, max=10001, max_op='<')],
            [dict(low, max=None, max_op=None)],
            [dict(high, rate_bps=1)],
            [dict(high, per_case_bonus_micros=1)],
            [dict(high, flat_bonus_micros=1)],
            [dict(high, bonus_micros=True)],
            [dict(high, bonus_micros=-(2**63))],
            [dict(high, bonus_micros=MAX + 1)],
            [dict(low, extra=1)],
        ):
            with self.assertRaises(ValueError):
                validate('bonus_tiers', rule(tiers))
        one = rule([dict(high, max=10001, max_op='<=', bonus_micros=1)])
        self.assertEqual(simulate(validate('bonus_tiers', one), sample), 1)
        self.assertEqual(simulate(one, dict(sample, recovery_rate_bps=10002)), 0)


class ClientStages(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import Workbook, load_workbook
        from cases.stages import matcher
        from datetime import datetime

        def sheet(headers, rows):
            book = Workbook()
            book.active.append(headers)
            for row in rows:
                book.active.append(row)
            buf = BytesIO()
            book.save(buf)
            buf.seek(0)
            return dict(file=(buf, 'data.xlsx'))

        with a.app.app_context():
            db = a.get_db()
            schema.init(db)
            team = db.execute("""INSERT INTO users(username,password_hash,role,session_token)
                VALUES ('testowner','x','team_admin','active') RETURNING id""").fetchone()['id']
            db.execute(
                """INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,'{"case_import":true}')""",
                (team, team),
            )
            db.commit()
        c = a.app.test_client()
        with c.session_transaction() as sess:
            sess.update(user_id=team, session_token='active')
        clients = '/api/cases/clients'
        stages = '/api/cases/stages'
        data = dict(
            code='C', name='Demo', country='MX', currency='MXN', stages=[dict(code='S1', name='First')]
        )
        self.assertEqual(c.post(clients, json=dict(data, stages=data['stages'] * 2)).status_code, 409)
        self.assertFalse(c.get(clients).json['clients'])
        cid = c.post(clients, json=data).json['id']
        other = c.post(clients, json=dict(data, code='D')).json['id']
        stage = c.get(stages + '?client_id=' + cid).json['stages'][0]
        sid = stage['id']
        self.assertEqual(c.post(stages, json=dict(code='B', name='No client')).status_code, 400)

        def remove():
            self.assertEqual(c.put(stages + '/' + sid, json=dict(is_active=False)).status_code, 200)
            self.assertFalse(c.get(stages + '?client_id=' + cid + '&include_inactive=0').json['stages'])

        remove()
        self.assertEqual(
            c.post(stages, json=dict(code='s1', client_id=cid, name='Restored', sort_order=0)).json['id'], sid
        )
        remove()
        t = c.get(clients + '/import-template')
        self.assertEqual(t.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(t.headers['X-Content-Type-Options'], 'nosniff')
        book = load_workbook(BytesIO(t.data))
        self.assertEqual(book.sheetnames, ['Clientes', 'Catálogos', 'Instrucciones'])

        def upload(rows, status=201, query=''):
            res = c.post(clients + '/import' + query, data=sheet(list(next(book.active.values)), rows))
            self.assertEqual(res.status_code, status, res.json)
            return res.json

        row = ['C', 'Demo', 'mx', 'mxn']
        extra = ['E', 'Extra', 'VE', 'USD', 'S1']
        upload([extra], 403, '?team_id=999')
        for bad in ('S1,s1', 'x:', 'SIN_ETAPA', 'A!'):
            self.assertEqual(upload([extra, row + [bad]], 400)['errors'][0]['row'], 3)
        upload([extra, ['C', 'Demo', 'BO', 'USD', 'A']], 409)
        self.assertEqual(len(c.get(clients).json['clients']), 2)
        result = upload([row + ['S1:Uno, S2；S3：Tres'], row + ['S4\nS5'], extra])
        self.assertEqual((result['stages_created'], result['stages_reactivated']), (5, 1))
        self.assertEqual(upload([row + ['S2:Dos']])['stages_updated'], 1)
        self.assertEqual(len(c.get(stages + '?client_id=' + cid).json['stages']), 5)
        users = '/api/users'
        body = dict(username='single', password='password', stage_id=sid)
        self.assertEqual(c.post(users, json=dict(body, stage_id='invalid')).status_code, 400)
        res = c.post(users, json=body)
        self.assertEqual(res.status_code, 201, res.json)

        def accounts():
            return {r['username']: r for r in c.get(users).json['users']}

        u = accounts()['single']
        self.assertEqual(u['stage_client_code'], 'C')
        uid = u['id']
        with a.app.app_context():
            from core.time_utils import VE_TZ
            from datetime import timezone

            day = datetime.now(timezone.utc).astimezone(VE_TZ).date().isoformat()
            db = a.get_db()
            self.assertEqual(matcher(db, team, day, day, cid)(uid, day), 'S1')
            self.assertEqual(matcher(db, team, day, day, other)(uid, day), 'SIN_ETAPA')
        path = users + '/' + str(uid)
        self.assertEqual(c.put(path, json={'full_name': 'Name'}).status_code, 200)
        self.assertEqual(accounts()['single']['stage_id'], sid)
        self.assertEqual(c.put(path, json={'stage_id': ''}).status_code, 200)
        self.assertIsNone(accounts()['single']['stage_id'])
        self.assertTrue(
            c.get('/api/cases/account-stages/' + str(uid) + '/history').json['history'][0]['ended_at']
        )
        res = c.post(
            users + '/bulk', json={'stage_id': sid, 'users': [dict(username='bulk', password='password')]}
        )
        self.assertEqual(res.status_code, 200, res.json)
        self.assertEqual(accounts()['bulk']['stage_id'], sid)
        with a.app.app_context():
            db = a.get_db()
            root = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='root' WHERE id=?", (root,))
            db.commit()
        admin = a.app.test_client()
        with admin.session_transaction() as sess:
            sess.update(user_id=root, session_token='root')
        res = admin.post(
            users + '/bulk',
            json=dict(team_id=team, stage_id=sid, users=[dict(username='bulkadmin', password='password')]),
        )
        self.assertEqual(res.status_code, 200, res.json)
        self.assertEqual(accounts()['bulkadmin']['stage_id'], sid)
        headers = list(next(load_workbook(BytesIO(c.get(users + '/template').data)).active.values))
        self.assertEqual(headers[-2:], ['cliente', 'etapa'])

        def batch(headers, rows):
            return c.post(users + '/bulk-import', data=sheet(headers, rows))

        self.assertEqual(batch(headers[:4], [['oldfmt', 'password']]).status_code, 200)
        ok = ['xlsx', 'password', '', '', 'C', 'S1']
        res = batch(headers, [ok, ['bad', 'password', '', '', 'D', 'BAD']])
        self.assertEqual(res.status_code, 400, res.json)
        self.assertEqual(res.json['errors'][0]['row'], 3)
        self.assertNotIn('xlsx', accounts())
        self.assertEqual(batch(headers, [ok]).status_code, 200)
        self.assertEqual(accounts()['xlsx']['stage_id'], sid)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET settings='{}' WHERE uid=?", (team,))
            db.commit()
        self.assertNotIn('stage_id', accounts()['xlsx'])
        self.assertEqual(c.put(path, json={'stage_id': sid}).status_code, 403)
        self.assertEqual(
            c.post(
                users + '/bulk',
                json={'stage_id': sid, 'users': [dict(username='noaccess', password='sample123')]},
            ).status_code,
            403,
        )
        self.assertNotIn('noaccess', accounts())


class CasesV2Upgrade(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            if (
                db.db_type == 'postgres'
                and not db.execute("SELECT 1 FROM pg_roles WHERE rolname='sms_runtime'").fetchone()
            ):
                db.execute("CREATE ROLE sms_runtime NOLOGIN")
            owner = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("""CREATE TABLE case_stages(
                id TEXT PRIMARY KEY,team_id INTEGER NOT NULL REFERENCES users(id),code TEXT NOT NULL,
                name TEXT NOT NULL,sort_order INTEGER NOT NULL DEFAULT 0,is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_by INTEGER NOT NULL REFERENCES users(id),created_at TIMESTAMP NOT NULL,updated_at TIMESTAMP NOT NULL,
                UNIQUE(team_id,code),UNIQUE(team_id,id))""")
            db.execute('CREATE UNIQUE INDEX case_stage_code_ci ON case_stages(team_id,lower(code))')
            db.execute(
                """INSERT INTO case_stages VALUES ('old',?,'S1','Early',1,TRUE,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
                (owner, owner),
            )
            script = schema.SCRIPT.read_text()
            for cmd in script[
                script.index('CREATE TABLE IF NOT EXISTS case_account_stages') : script.index(
                    'CREATE TABLE IF NOT EXISTS case_rule_versions'
                )
            ].split(';'):
                if cmd.strip():
                    db.execute(cmd)
            db.execute(
                """INSERT INTO case_account_stages
                VALUES ('historic',?,?,'old',CURRENT_TIMESTAMP,NULL,?,'',CURRENT_TIMESTAMP)""",
                (owner, owner, owner),
            )
            db.execute(
                "INSERT INTO module_migrations(module,version,applied_at) VALUES('cases',1,CURRENT_TIMESTAMP)"
            )
            db.commit()
            for _ in range(2):
                schema.init(db, runtime=True)
                db.commit()
            db.execute("DELETE FROM module_migrations WHERE module='cases' AND version>=3")
            db.execute('DROP INDEX case_rule_bonus_eff')
            db.execute('DROP TRIGGER case_rule_frozen' + (' ON case_rule_versions' if db.db_type=='postgres' else ''))
            if db.db_type=='sqlite':
                db.execute('DROP TRIGGER case_rule_bonus_effective')
            db.execute('ALTER TABLE case_rule_versions DROP COLUMN effective_from')
            for column in ('archived_at','archived_by'):
                db.execute('ALTER TABLE case_rule_versions DROP COLUMN '+column)
            db.execute('''INSERT INTO case_rule_versions
                (id,team_id,kind,version,name,spec_json,is_active,created_by,created_at)
                VALUES ('old',?,'bonus_tiers',1,'old','{}',TRUE,?,CURRENT_TIMESTAMP)''',(owner,owner))
            db.commit()
            for _ in range(2):
                schema.init(db,runtime=True)
                db.commit()
            # Restore the v3 predicate and repeat the owner upgrade with a live rule.
            db.execute("DELETE FROM module_migrations WHERE module='cases' AND version>=4")
            db.execute("DROP INDEX case_live_rule")
            db.execute("""CREATE UNIQUE INDEX case_live_rule ON case_rule_versions
                (team_id,coalesce(client_id,''),kind) WHERE is_active""")
            db.commit()
            for _ in range(2):
                schema.init(db, runtime=True)
                db.commit()
            db.execute("""INSERT INTO case_rule_versions
                (id,team_id,kind,version,name,spec_json,is_active,created_by,created_at,effective_from)
                VALUES ('second',?,'bonus_tiers',2,'second','{}',TRUE,?,CURRENT_TIMESTAMP,'2000-01-01')""",(owner,owner))
            db.commit()
            self.assertIsNone(db.execute("SELECT archived_at FROM case_rule_versions WHERE id='old'").fetchone()['archived_at'])
            self.assertEqual(db.execute("SELECT effective_from FROM case_rule_versions WHERE id='old'").fetchone()['effective_from'], '2000-01-01')
            for update in ("effective_from='2027-01-01'","name='changed'","archived_at=CURRENT_TIMESTAMP"):
                with self.assertRaises(Exception):
                    db.execute("UPDATE case_rule_versions SET "+update+" WHERE id='old'")
                db.rollback()
            versions = db.execute(
                "SELECT version FROM module_migrations WHERE module='cases' ORDER BY version"
            ).fetchall()
            self.assertEqual([r['version'] for r in versions], [1, 2, 3, 4, 5, 6])
            self.assertEqual(
                db.execute(
                    """SELECT count(*) AS n FROM case_stages s JOIN case_account_stages h
                         ON h.team_id=s.team_id AND h.stage_id=s.id WHERE s.client_id IS NULL AND h.id='historic'"""
                ).fetchone()['n'],
                1,
            )
            if db.db_type == 'postgres':
                db.execute(schema.contract())
                db.execute('DROP INDEX case_stage_client_code_ci')
                with self.assertRaisesRegex(Exception, 'Invalid account stage indexes'):
                    db.execute(schema.contract())
                db.rollback()
            else:
                self.assertFalse(db.execute('PRAGMA foreign_key_check(case_account_stages)').fetchall())
                self.assertIn(
                    'case_stage_client_code_ci',
                    [r['name'] for r in db.execute('PRAGMA index_list(case_stages)').fetchall()],
                )


class IndependentBonusRules(base.PolicyTest):
    def check_policy(self, a):
        from test_payroll_policy import seed
        ids = seed(a)
        c = a.app.test_client()
        with c.session_transaction() as session:
            session.update(user_id=ids['boss'], session_token='pay')
        url = '/api/cases/rules'

        def save(spec, kind='bonus_tiers', **options):
            data = dict(client_id='client', name='Rule', kind=kind, spec=spec, activate_new=True)
            data.update(options)
            result = c.post(url, json=data)
            self.assertEqual(result.status_code, 201, result.json)
            return result.json['id']

        def active(kind='bonus_tiers'):
            return {r['id'] for r in c.get(url).json['rules'] if r['is_active'] and r['kind'] == kind}

        def interval(stage, cc, amount):
            entry = dict(bucket=stage, country=cc, metric='collected_count', tl_mode='fixed',
                         tiers=[dict(min=1, min_op='>=', max=None, max_op=None, bonus_micros=amount)])
            if cc == 'bo':
                entry.update(tl_mode='percent', tl_rate_bps=1000)
            return dict(mode='interval', entries=[entry])

        classic = save(dict(metric='recovery_rate', buckets={
            'T0': [dict(min=0, max=10000, rate_bps=100, flat_bonus_micros=1)]}))
        self.assertEqual(active(), {classic})
        rules = {(stage, cc): save(interval(stage, cc, 10), name=f'RG_{stage}_{cc.upper()}')
                 for stage in ('T0', 'T-1') for cc in ('ve', 'bo')}
        self.assertEqual(active(), set(rules.values()))
        old = rules['T-1','bo']
        rules['T-1','bo'] = save(interval('T-1', 'bo', 20), replace_version_id=old)
        self.assertEqual(active(), set(rules.values()))
        archived = [r['id'] for r in c.get(url+'?include_archived=1').json['rules'] if r['archived_at']]
        self.assertEqual(archived, [old])
        rules['T0','ve'] = save(interval('T0', 've', 30), previous_version_id=rules['T0','ve'])
        self.assertEqual(active(), set(rules.values()))
        for kind, spec in [('import_mapping', dict(columns={'external_case_id':['Caso']})),
                           ('priority_scoring', dict(dpd_weights={'M0':1}, amount_weights={'large':2},
                                                     no_touch_days_bonus=0, promise_overdue_bonus=1))]:
            first = save(spec, kind)
            self.assertEqual(active(kind), {first})
            second = save(spec, kind)
            self.assertEqual(active(kind), {second})
        self.assertEqual(active(), set(rules.values()))
        self.assertEqual(c.post(url+'/'+classic+'/activate', json={}).status_code, 200)
        self.assertEqual(active(), {classic})


class DailySummary(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import Workbook
        with a.app.app_context():
            db = a.get_db()
            schema.init(db)
            team = db.execute("""INSERT INTO users(username,role,password_hash,session_token)
                VALUES ('daily','team_admin','x','daily') RETURNING id""").fetchone()['id']
            db.execute("""INSERT INTO business_access(uid,team_id,settings)
                VALUES (?,?,'{"case_import":true}')""", (team, team))
            db.execute("""INSERT INTO case_clients VALUES ('cid',?,'AC','Alpha','MX','MXN',TRUE,?,
                CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (team, team))
            for code in ('T0', 'T-1', 'S1'):
                db.execute("""INSERT INTO case_stages(id,team_id,code,name,client_id,created_by,created_at,updated_at)
                    VALUES (?,?,?,?,'cid',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (code, team, code, code, team))
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                VALUES ('pid','N01','Test',?,1,?,'2024-01-01')""", (team, team))
            db.execute("""INSERT INTO users(username,role,password_hash,team_creator_id,extnumber)
                VALUES ('free','team_member','x',?,'456')""", (team,))
            db.commit()
        client = a.app.test_client()
        with client.session_transaction() as sess:
            sess.update(user_id=team, session_token='daily')

        book = Workbook()
        sheet = book.active
        sheet.append(['催收绩效日报表'])
        sheet.append('日期 账龄 部门 小组 催收员姓名 有效单数 有效金额 跟进单数 当日催回订单数 当日催回金额 当日展期笔数 当日展期金额 催回率'.split())
        for ref, stage, count, rate in [
            ('N01','t0','69.0','3.0E-4'), ('free','t-1','3480.0','7.35%'),
            ('M-3D','s1',12,0.0735), ('M-Fydi','t0',3,0), ('n01','T0',1,0),
            ('x','t0','69.5',0), ('y','t0',-1,0)
        ]:
            sheet.append([None,stage,'dept','g',ref,count,'1,234.50',1,0,'0.00',2,11.25,rate])
        buf = BytesIO()
        book.save(buf)

        def upload(action='preview', extra=None, status=200):
            response = client.post('/api/cases/imports/'+action, data=dict(
                kind='daily_summary', client_id='cid', business_date='2027-01-01',
                file=(BytesIO(buf.getvalue()),'report.xlsx'), **(extra or {})))
            self.assertEqual(response.status_code, status, response.json)
            return response.json

        self.assertEqual(len(upload('headers')['suggested']), 13)
        upload(extra=dict(override='{"include_extensions":1}'), status=400)
        preview = upload()
        self.assertEqual([preview[k+'_rows'] for k in ('valid','matched','external','unmatched','duplicate','invalid')],
                         [4,1,2,1,1,2])
        first, free, ext = preview['preview'][:3]
        self.assertEqual([r['bucket'] for r in (first,free,ext)], ['T0','T-1','S1'])
        self.assertEqual([r['reported_rate_bps'] for r in (first,free,ext)], [3,735,735])
        self.assertEqual((first['assigned_count'], first['assigned_amount_micros'], free['assigned_count']),
                         (69,1234500000,3480))
        self.assertEqual((first['effective_collected_count'], first['effective_collected_amount_micros']), (0,0))
        opts = dict(override=json.dumps(dict(preview['mapping'], include_extensions=True)))
        batch = upload('commit', opts, 201)
        self.assertEqual(batch['total_amount_micros'], 22500000)
        self.assertEqual(client.get('/api/cases/rules').json['rules'], [])
        archived, = client.get('/api/cases/rules?kind=import_mapping&include_archived=1').json['rules']
        self.assertEqual((archived['id'], archived['archived_by']), (batch['rule_version_id'], team))
        self.assertTrue(archived['archived_at'])
        self.assertFalse(archived['is_active'])
        self.assertEqual(upload()['duplicate_rows'], 5)
        upload('commit', opts, 409)
        path = '/api/cases/imports/'+batch['id']
        details = client.get(path).json
        self.assertEqual(details['batch']['external_rows'], 2)
        self.assertEqual(len(details['issues']), 3)
        issue, = [r for r in details['issues'] if r['issue_code']=='unmatched_staff']
        self.assertEqual(issue['raw_agent_ref'], 'free')
        resolve = '/api/cases/issues/'+issue['id']+'/resolve'
        self.assertEqual(client.post(resolve,json=dict(staff_number='free')).status_code,403)
        self.assertEqual(client.post(resolve,json=dict(staff_number='N01')).status_code,200)
        self.assertEqual(client.post(resolve,json=dict(staff_number='N01')).status_code,409)
        with a.app.app_context():
            db = a.get_db()
            from cases.resolver import Resolver
            resolver = Resolver(db, team)
            self.assertTrue(resolver.known_team_ref('456', True))
            self.assertFalse(resolver.known_team_ref('456'))
            self.assertEqual(db.execute("""SELECT count(*) AS n FROM case_daily_summaries
                WHERE status='external' AND staff_profile_id IS NULL AND account_id IS NULL AND lead_id IS NULL""").fetchone()['n'],2)
            self.assertEqual(db.execute("""SELECT count(*) AS n FROM case_daily_summaries
                WHERE status='matched' AND staff_profile_id='pid'""").fetchone()['n'],2)
            with self.assertRaises(Exception):
                db.execute("UPDATE case_daily_summaries SET raw_agent_ref='n01',bucket='t0' WHERE raw_agent_ref='free'")
            db.rollback()
        self.assertEqual(client.post(path+'/void',json=dict(void_reason='correction')).status_code,200)
        self.assertEqual(upload('commit', opts, 201)['valid_rows'],4)


class SQLiteDailyUpgrade(unittest.TestCase):
    def test_rebuild_preserves_history_and_foreign_keys(self):
        import voice_test_util as fixture

        a = fixture.setup_db()
        self.addCleanup(fixture.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.commit()
            db.execute('PRAGMA foreign_keys=ON')
            previous = schema.SCRIPT.read_text().split('CREATE TABLE IF NOT EXISTS case_daily_summaries')[0]
            previous = previous.replace("'repayment','daily_summary'", "'repayment'") + '-- END CASES'
            with patch.object(schema, 'SCRIPT') as script:
                script.read_text.return_value = previous
                schema.init(db)
            owner = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("""INSERT INTO case_clients VALUES ('c',?,'AC','A','MX','MXN',TRUE,?,
                CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner, owner))
            db.execute("""INSERT INTO case_rule_versions(id,team_id,kind,version,name,spec_json,created_by,created_at)
                VALUES ('r',?,'import_mapping',1,'Map','{}',?,CURRENT_TIMESTAMP)""", (owner, owner))
            db.execute("""INSERT INTO case_import_batches VALUES ('b',?,'c','assignment','r','file','hash',
                '2026-01-01','committed',1,1,0,0,1,42,?,CURRENT_TIMESTAMP,NULL,NULL,NULL)""", (owner, owner))
            db.execute("""INSERT INTO case_assignments(id,team_id,client_id,batch_id,external_case_id,currency,
                assigned_date,status,created_at,updated_at) VALUES ('a',?,'c','b','A','MXN','2026-01-01',
                'unmatched',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner,))
            db.execute("""INSERT INTO case_import_issues(id,team_id,batch_id,row_num,issue_code)
                VALUES ('a',?,'b',2,'unmatched_staff')""", (owner,))
            db.commit()
            for _ in range(2):
                schema.init(db)
                self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
                row = db.execute("""SELECT b.total_amount_micros FROM case_import_batches b
                    JOIN case_assignments a ON a.batch_id=b.id JOIN case_import_issues i ON i.id=a.id""").fetchone()
                self.assertEqual(row['total_amount_micros'], 42)
                self.assertIn('daily_summary', db.execute(
                    "SELECT sql FROM sqlite_master WHERE name='case_import_batches'").fetchone()['sql'])


class DatedBonus(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import load_workbook
        from test_payroll_policy import seed
        import re

        ids = seed(a)
        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=ids['boss'], session_token='pay')
        root = '/api/cases/'
        day = '2026-01-06'
        tier = dict(min=15, min_op='>=', max=20, max_op='<', bonus_micros=2500000)
        entry = dict(bucket='S1', country='ve', metric='collected_amount', tl_mode='fixed', tiers=[tier])
        rule = dict(name='=1+2', kind='bonus_tiers', client_id='client', activate_new=True,
                    spec=dict(mode='interval', entries=[entry]), effective_from=day)
        url = root+'rules'
        self.assertEqual(client.post(url, json=dict(rule,effective_from='2026-02-30')).status_code, 400)
        created = client.post(url, json=rule)
        self.assertEqual(created.status_code, 201, created.json)
        self.assertEqual(client.post(url, json=rule).status_code, 409)
        self.assertEqual(client.get(url+'?kind=bad').status_code, 400)
        self.assertEqual(sum(r['is_active'] for r in client.get(url+'?kind=bonus_tiers').json['rules']), 2)
        path = root+'bonus-overrides'
        cut = dict(client_id='client', work_date_ve=day, reduction_bps=500)
        self.assertEqual(client.post(path,json=cut).status_code,201)
        self.assertEqual(client.post(path,json=dict(cut, bucket='S1', reduction_bps=10001)).status_code,400)
        specific = client.post(path,json=dict(cut,bucket='s1',reduction_bps=3000))
        self.assertEqual(specific.status_code, 201)
        self.assertEqual(client.post(path,json=dict(cut,bucket='S1',reduction_bps=3000)).json, specific.json)
        self.assertEqual(len(client.get(path).json['overrides']),2)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE case_repayments SET lead_id=? WHERE staff_profile_id='ve'", (ids['lead'],))
            db.commit()
            with self.assertRaises(Exception):
                db.execute("""INSERT INTO case_bonus_day_overrides
                    SELECT 'dupe',team_id,client_id,work_date_ve,'S1',500,reason,TRUE,created_by,created_at,updated_by,updated_at
                    FROM case_bonus_day_overrides WHERE bucket='s1'""")
            db.rollback()
        perf = root+'performance'
        params = '?client_id=client&date_from=2026-01-05&date_to='+day+'&q=ONE&lead_id='+str(ids['lead'])
        report = client.get(perf+params).json
        item, = report['items']
        self.assertEqual((item['accounts'],item['lead_name']), (['one'],'lead'))
        self.assertEqual(item['daily_bonus_micros'],2500010)
        self.assertEqual(item['bonus_micros'],0)
        for bad in ('&lead_id=-1','&q='+'x'*121):
            self.assertEqual(client.get(perf+'?client_id=client'+bad).status_code,400)
        self.assertEqual(client.get(perf+'/details?client_id=other').status_code,403)
        response = client.get(perf+'/details'+params+'&detail_bucket=S1&staff_profile_id=ve')
        for token in (b'debtor_name',b'phone_tail',b'identity_hash',b'external_case_id'):
            self.assertNotIn(token,response.data)
        self.assertEqual([x['bonus_micros'] for x in response.json['daily']], [10,2500000])
        self.assertEqual(response.json['daily'][1]['reduction_bps'],3000)
        self.assertEqual(len(response.json['sources']),2)
        one_day = params.replace('2026-01-05',day)
        self.assertEqual(client.get(perf+one_day).json['summary']['bonus_micros'],2500000)
        export = perf+'/export'+params+'&format=xlsx'
        output = client.get(export)
        self.assertEqual(output.status_code,200)
        book = load_workbook(BytesIO(output.data))
        self.assertEqual(book.sheetnames,['Reglas_bonos','Origen','Diario','Resumen'])
        self.assertEqual(book['Origen']['C2'].data_type,'s')
        self.assertIn('ROUNDDOWN',book['Reglas_bonos']['M3'].value)
        self.assertIn('Reglas_bonos!$O$3',book['Diario']['N3'].value)
        self.assertNotIn('2.5',book['Diario']['N3'].value)
        self.assertIn('Origen!',book['Diario']['K3'].value)
        self.assertIn('Diario!',book['Resumen']['N6'].value)
        for sheet in book:
            for row in sheet.rows:
                for cell in row:
                    if cell.data_type == 'f':
                        self.assertFalse(set(re.findall(r'([A-Z]+)\(',cell.value))-
                            set('IF AND MAX ROUNDDOWN ROUND SUM SUMIFS SUMPRODUCT'.split()))
        values = load_workbook(BytesIO(output.data),data_only=True)
        self.assertEqual(values['Diario']['N3'].value,2.5)
        self.assertEqual(values['Resumen']['N6'].value,2.50001)
        self.assertEqual(values['Resumen']['A7'].value,'Total')
        self.assertEqual([values['Resumen'][f'O{n}'].value for n in (8,9)],['USDT','BOB'])
        empty = load_workbook(BytesIO(client.get(export.replace('ONE','none')).data))
        self.assertNotIn('SUMIFS', empty['Diario']['N3'].value)
        self.assertEqual(client.post(path+'/'+specific.json['id']+'/deactivate',json={}).status_code,200)
        self.assertEqual(client.get(perf+one_day).json['summary']['bonus_micros'],0)
        entry['metric']='amount_recovery_rate'
        self.assertEqual(client.post(url,json=dict(rule, effective_from='2026-01-05')).status_code,201)
        self.assertIn('MAX(',load_workbook(BytesIO(client.get(export).data))['Reglas_bonos']['M2'].value)
        entry.update(metric='collected_count', tiers=[dict(tier,min=i,max=i+1,bonus_micros=(i+1)*1000000)
                                                       for i in range(100)])
        large = client.post(url,json=dict(rule,effective_from='2026-01-07'))
        self.assertEqual(large.status_code,201)
        output = client.get(export+'&rule_version_id='+large.json['id'])
        formulas = load_workbook(BytesIO(output.data))['Diario']
        self.assertLess(len(formulas['N2'].value),8192)
        self.assertIn('+IF(',formulas['N2'].value)
        self.assertEqual(load_workbook(BytesIO(output.data),data_only=True)['Diario']['N2'].value,2)
        self.assertEqual(client.get(perf+'/details'+params+'&team_id='+str(ids['other'])).status_code,403)


class Reductions(unittest.TestCase):
    def test_clamp(self):
        from cases.rules import apply_target_reduction, interval_tier
        tiers = [dict(min=n, min_op='>=', max=n+500, max_op='<', bonus_micros=7, tl_bonus_micros=3)
                 for n in (1500,2000)]
        entry = dict(metric='amount_recovery_rate',bucket='A',country='ve',tiers=tiers)
        shifted = apply_target_reduction(entry,500)
        self.assertEqual([(t['min'],t['max']) for t in shifted['tiers']],[(1000,1500),(1500,2000)])
        for metric in ('collected_amount','collected_count'):
            self.assertEqual(apply_target_reduction(dict(entry,metric=metric),500)['tiers'][0]['min'],1425)
        spec = dict(entries=[apply_target_reduction(entry,2000)])
        sample = dict(bucket='A',country='ve',recovery_rate_bps=0)
        self.assertIsNone(interval_tier(spec,sample))
        self.assertEqual(interval_tier(spec,dict(sample,recovery_rate_bps=1))[1]['tl_bonus_micros'],3)
