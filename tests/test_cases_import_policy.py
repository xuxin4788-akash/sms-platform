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
            for pid, start, end in [('old', '2024-01-01', '2026-01-01'), ('new', '2026-01-01', None)]:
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
        self.assertEqual(parser.money('1,234.56'), 1234560000)
        self.assertEqual(parser.money('0.000001'), 1)
        with self.assertRaises(ValueError):
            parser.money('0.0000001')


class Cleaning(unittest.TestCase):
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
