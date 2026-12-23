"""Offline payroll policy regression, same fixtures on PostgreSQL and SQLite."""

from io import BytesIO
import unittest
import test_access_policy as base
from cases import schema as cases
from payroll import schema


def install(db):
    if (
        db.db_type == 'postgres'
        and not db.execute("SELECT 1 FROM pg_roles WHERE rolname='sms_runtime'").fetchone()
    ):
        db.execute("CREATE ROLE sms_runtime NOLOGIN")
        db.commit()
    cases.init(db, runtime=True)
    for _ in range(2):
        schema.init(db, runtime=True)
        db.commit()


class FixedBonus(unittest.TestCase):
    def test_classic_rules_are_only_for_case_reports(self):
        from payroll.calc import calculate_bonus

        spec = dict(
            metric='collected_amount',
            buckets={'S1': [dict(min=0, max=100, rate_bps=10000, flat_bonus_micros=10)]},
        )
        sample = dict(
            assigned_count=1, assigned_amount_micros=100, collected_count=1, collected_amount_micros=50
        )
        self.assertIsNone(
            calculate_bonus({'code': 'AC', 'currency': 'USD'}, {'id': 'old'}, spec, 've', 'S1', sample)
        )


class Contract(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            install(db)
            if db.db_type == 'postgres':
                db.execute(schema.contract())
                tables = db.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=current_schema() AND tablename LIKE 'payroll_%'"
                ).fetchall()
                self.assertEqual(
                    {r['tablename'] for r in tables},
                    {'payroll_daily_rates', 'payroll_unbind_rulings', 'payroll_adjustments'},
                )
                for table in ('payroll_periods', 'payroll_entries', 'payroll_daily_items'):
                    with self.subTest(legacy=table):
                        db.execute(f'CREATE TABLE {table} (id INTEGER)')
                        with self.assertRaisesRegex(Exception, 'owner.*legacy payroll v1'):
                            db.execute(schema.contract())
                        db.rollback()
                for privilege in ('DELETE', 'TRUNCATE', 'CREATE', 'REFERENCES', 'TRIGGER', 'SELECT'):
                    db.execute(
                        f"GRANT {privilege} ON "
                        + (
                            'SCHEMA ' + db.execute('SELECT current_schema() AS n').fetchone()['n']
                            if privilege == 'CREATE'
                            else 'payroll_adjustments'
                        )
                        + ' TO sms_runtime'
                        + (' WITH GRANT OPTION' if privilege == 'SELECT' else '')
                    )
                    with self.assertRaisesRegex(Exception, 'privileges'):
                        db.execute(schema.contract())
                    db.rollback()


def seed(a):
    import json

    with a.app.app_context():
        db = a.get_db()
        install(db)
        pw = a.hash_password('Sample123!')
        db.execute("UPDATE users SET password_hash=?,session_token='pay' WHERE role='admin'", (pw,))
        ids = {'admin': db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']}
        for name, role in [
            ('boss', 'team_admin'),
            ('other', 'team_admin'),
            ('lead', 'data_agent'),
            ('ve', 'staff_member'),
            ('bo', 'staff_member'),
            ('one', 'team_member'),
            ('two', 'team_member'),
            ('three', 'team_member'),
        ]:
            ids[name] = db.execute(
                """INSERT INTO users(username,role,password_hash,session_token,team_creator_id)
                   VALUES (?,?,?,'pay',?) RETURNING id""",
                (name, role, pw, ids.get('boss') if role != 'team_admin' else None),
            ).fetchone()['id']
        t = ids['boss']
        db.execute(
            """INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,'{"case_import":true}')""",
            (t, t),
        )
        for cc in ('ve', 'bo'):
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at,country,payout_account,portal_user_id)
            VALUES (?,?,?,?,?,1,?,'2025-12-01',?,?,?)""",
                (cc, cc + '-001', '=Ana' + cc, t, ids['lead'], t, cc, '00123456', ids[cc]),
            )
        db.execute(
            """INSERT INTO case_clients VALUES ('client',?,'AC','Alpha','MX','MXN',TRUE,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (t, t),
        )
        db.execute(
            """INSERT INTO case_stages(id,team_id,code,name,client_id,created_by,created_at,updated_at)
        VALUES ('s',?,'S1','Early','client',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (t, t),
        )
        for name, p, slot, end in [
            ('one', 've', 1, '2026-01-06 15:01:00'),
            ('two', 've', 2, '2026-01-06 22:17:00'),
            ('three', 'bo', 1, None),
        ]:
            db.execute(
                """INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at,ended_at)
                VALUES (?,?,?,?,?,'2026-01-05 05:00:00',?)""",
                (name, p, ids[name], slot, t, end),
            )
            db.execute(
                """INSERT INTO case_account_stages(id,team_id,account_id,stage_id,started_at,assigned_by,created_at)
                VALUES (?,?,?,'s','2026-01-05 04:00:00',?,CURRENT_TIMESTAMP)""",
                (name, t, ids[name], t),
            )
        spec = dict(
            mode='interval',
            entries=[
                dict(
                    country=country,
                    bucket='S1',
                    metric='collected_count',
                    tiers=[
                        dict(
                            min=1,
                            min_op='>=',
                            max=None,
                            max_op=None,
                            bonus_micros=bonus,
                        )
                    ],
                )
                for country, bonus in [('ve', 10), ('bo', 13)]
            ],
        )
        db.execute(
            """INSERT INTO case_rule_versions VALUES ('rule',?,'client','bonus_tiers',1,'bonus',?,TRUE,?,CURRENT_TIMESTAMP)""",
            (t, json.dumps(spec), t),
        )
        db.execute(
            """INSERT INTO case_import_batches VALUES ('b',?,'client','repayment','rule','sample','x','2026-01-05','committed',4,4,0,0,0,44,?,CURRENT_TIMESTAMP,NULL,NULL,NULL)""",
            (t, t),
        )
        for cc, account in [('ve', 'one'), ('bo', 'three')]:
            for day in ('2026-01-05', '2026-01-06'):
                db.execute(
                    """INSERT INTO case_repayments(id,team_id,client_id,batch_id,external_case_id,dedup_key,paid_amount_micros,currency,paid_at_utc,paid_date_ve,staff_profile_id,account_id,match_status,created_at)
                VALUES (?,?,'client','b','case',?,11,'MXN',?,?,?,?,'matched',CURRENT_TIMESTAMP)""",
                    (cc + day, t, cc + day, day + ' 12:00:00', day, cc, ids[account]),
                )
        db.commit()
        return ids


class Payroll(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import load_workbook
        from datetime import datetime, timedelta

        ids = seed(a)
        c = a.app.test_client()

        def login(user):
            with c.session_transaction() as s:
                s.clear()
                s.update(user_id=ids[user], session_token='pay')

        def req(path, body=None, status=200, method=None):
            res = c.open(
                path if path.startswith('/') else '/api/payroll/' + path,
                json=body,
                method=method or ('POST' if body is not None else 'GET'),
            )
            self.assertEqual(res.status_code, status, (path, res.json))
            return res.json if res.is_json else res

        login('other')
        req('rates', status=403)
        login('admin')
        req('periods', status=400)
        req(
            'rates?team_id=' + str(ids['other']),
            dict(stage_id='s', country='ve', daily_base_micros=1, effective_from='2026-01-01'),
            403,
        )
        login('boss')
        req('periods?team_id=' + str(ids['other']), status=403)
        for cc, day, v in [('ve', '05', 5), ('ve', '06', 7), ('bo', '05', 3)]:
            req('rates', dict(stage_id='s', country=cc, daily_base_micros=v, effective_from='2026-01-' + day))
        from unittest.mock import patch
        from datetime import date

        def update(sql, *args):
            with a.app.app_context():
                db = a.get_db()
                db.execute(sql, args)
                db.commit()

        week = '?cycle=weekly&period=2026-W02'
        half = '?cycle=semimonthly&period=2026-01-H1'
        with patch('payroll.calc.today', return_value=date(2025, 12, 31)):
            options = req('periods')['periods']
            self.assertEqual(len(options), 26)
            self.assertEqual(options[0]['period_key'], '2026-W01')
            self.assertEqual(req('periods?cycle=semimonthly')['periods'][1]['period_key'], '2025-12-H1')
        req('report?cycle=weekly&date_from=2026-01-05&date_to=2026-01-12', status=400)
        req('report?cycle=semimonthly&period=2026-02-H3', status=400)
        self.assertEqual(req('report?cycle=semimonthly&period=2024-02-H2')['period']['date_to'], '2024-02-29')
        report = req('report' + week)
        self.assertEqual(len(report['groups']), 2)
        self.assertEqual(report['summary']['ve_usdt']['bonus_total_micros'], 20)
        self.assertEqual(report['summary']['bo_bob']['bonus_total_micros'], 26)
        self.assertEqual(
            req('report' + week + '&country=ve&q=00123456&pending_unbind=1')['summary']['bo_bob']['count'], 0
        )
        path = 'employees/ve/days'
        ve = req(path + week)
        self.assertEqual(ve['entry']['base_total_micros'], 12)
        self.assertEqual(ve['items'][1]['unbind_time_ve'], '18:17')
        self.assertEqual(ve['items'][1]['unbind_ruling'], 'pending')
        self.assertEqual(ve['items'], req(path + half)['items'][4:11])
        rule = dict(profile_id='ve', work_date_ve='2026-01-06', ruling='half')
        req('rulings', dict(rule, work_date_ve='2026-01-05'), 409, 'PUT')
        for decision, total in [('full', 5), ('none', 12), ('half', 8)]:
            req('rulings', dict(rule, ruling=decision), method='PUT')
            self.assertEqual(req(path + week)['entry']['base_total_micros'], total)
        self.assertEqual(req(path + half)['items'][5]['base_micros'], 3)
        change = dict(
            profile_id='ve', work_date_ve='2026-01-06', kind='allowance', amount_micros=4, reason='=Travel'
        )
        for invalid in [
            dict(reason=' '),
            dict(amount_micros=0),
            dict(work_date_ve='2999-01-01'),
            dict(amount_micros=2**63 - 1),
        ]:
            req('adjustments', dict(change, **invalid), 400)
        req('adjustments', change)
        did = req('adjustments', dict(change, kind='deduction', amount_micros=1, reason='Late'))['id']
        self.assertEqual(req(path + week)['entry']['net_total_micros'], 31)
        self.assertEqual(req(path + week)['items'], req(path + half)['items'][4:11])
        void = 'adjustments/' + did + '/void'
        login('admin')
        cross = '?team_id=' + str(ids['other'])
        req(void + cross, {}, 404)
        req(path + cross, status=404)
        req('adjustments' + cross, change, 404)
        login('boss')
        req(void, {})
        req(void, {}, 409)
        self.assertEqual(req(path + week)['entry']['net_total_micros'], 32)
        req('rates', dict(stage_id='s', country='ve', daily_base_micros=9, effective_from='2026-01-06'))
        self.assertEqual(req(path + week)['entry']['net_total_micros'], 33)
        req('rates', dict(stage_id='s', country='ve', daily_base_micros=7, effective_from='2026-01-06'))
        self.assertEqual(req(path + week)['entry']['deduction_excess_micros'], 0)
        extra = req('adjustments', dict(change, kind='deduction', amount_micros=40))['id']
        entry = req(path + week)['entry']
        self.assertEqual((entry['net_total_micros'], entry['deduction_excess_micros']), (0, 8))
        file = req('export' + week)
        self.assertEqual(file.headers['Cache-Control'], 'private, no-store')
        self.assertIn('2026-W02', file.headers['Content-Disposition'])
        book = load_workbook(BytesIO(file.data))
        self.assertEqual(book.sheetnames, ['VE_USDT', 'BO_BOB', 'Resumen_Lideres', 'Detalle_diario'])
        self.assertEqual(book.active['F2'].value, '00123456')
        self.assertEqual(book.active['E2'].data_type, 's')
        self.assertEqual(book.worksheets[-1].max_row, 15)
        for sheet in book.worksheets[:2]:
            self.assertEqual(sheet['N1'].value, 'Descuento excedente')
        self.assertEqual(book.active['N2'].value, '0.000008')
        req('adjustments/' + extra + '/void', {})
        tpl = load_workbook(BytesIO(req('rates/template').data))
        ws = tpl.active
        self.assertEqual(ws.max_row, 2)
        self.assertEqual((ws['F2'].value, ws['H2'].value), ('BO', '0.000003'))
        self.assertTrue(ws.data_validations.count)

        def upload(status):
            buf = BytesIO()
            tpl.save(buf)
            buf.seek(0)
            r = c.post('/api/payroll/rates/import', data={'file': (buf, 'base.xlsx')})
            self.assertEqual(r.status_code, status, r.json)
            return r.json

        ws['J2'] = 1.000002
        ws['K2'] = '2026-01-05'
        ws.append(['AC', '', 'S1', '', '', 'VE', '', '', '', '0.0000001', '2026-01-05'])
        self.assertEqual(upload(400)['errors'][0]['row'], 3)
        self.assertEqual(req('employees/bo/days' + week)['items'][0]['rate_micros'], 3)
        ws['J3'] = None
        self.assertEqual(upload(200)['updated'], 1)
        self.assertEqual(req('employees/bo/days' + week)['items'][0]['rate_micros'], 1000002)
        self.assertEqual(len(req('rates')['rates']), 3)
        update("UPDATE staff_bindings SET ended_at='2026-01-06 04:00:00' WHERE id='one'")
        update("UPDATE staff_bindings SET ended_at=NULL WHERE id='two'")
        self.assertFalse(req(path + week)['items'][1]['unbound_today'])
        req('rulings', rule, 409, 'PUT')
        update("UPDATE staff_bindings SET ended_at='2026-01-06 22:17:00' WHERE id='two'")
        update(
            "UPDATE case_repayments SET match_status='unmatched_staff',staff_profile_id=NULL WHERE id='bo2026-01-05'"
        )
        update("UPDATE case_account_stages SET ended_at='2026-01-06 04:00:00' WHERE id='three'")
        template = load_workbook(BytesIO(req('rates/template').data))
        self.assertEqual([r[5].value for r in list(template.active.rows)[1:]], ['VE', 'BO'])
        self.assertEqual(req('report' + week)['hints'], dict(unmatched_count=1, unassigned_stage_count=1))
        update(
            """UPDATE business_access SET settings='{"case_import":true,"export":false}' WHERE uid=?""",
            ids['boss'],
        )
        req('export' + week, status=403)
        req('rates/template', status=403)
        login('ve')
        req('report' + week, status=403)
        portal = '/api/staff-portal/payroll'
        req(portal + week + '&profile_id=bo', status=403)
        own = req(portal + week)
        self.assertEqual(own['entry']['number'], 've-001')
        self.assertEqual(
            own['items'][1]['adjustments'],
            [dict(kind='allowance', reason='=Travel', amount_micros=4, currency='USDT')],
        )
        self.assertNotIn('ruled_by', own['items'][1])
        self.assertNotIn('stage_id', own['items'][1])
        self.assertNotIn('rule_id', own['items'][1]['bonus_detail'][0])
        update(
            "UPDATE staff_profiles SET enabled=0,resigned_at=?,portal_access_until=? WHERE id='ve'",
            datetime.utcnow(),
            datetime.utcnow() + timedelta(days=1),
        )
        self.assertEqual(req(portal + week)['entry']['net_total_micros'], 32)
        update("UPDATE staff_profiles SET portal_access_until='2025-01-01' WHERE id='ve'")
        req(portal, status=401)

        login('bo')
        update("UPDATE users SET must_change_password=1 WHERE id=?", ids['bo'])
        req(portal, status=403)
        update("UPDATE users SET must_change_password=0 WHERE id=?", ids['bo'])
        req(portal)
        update(
            "INSERT INTO staff_blacklist(id,phone_hash,source_profile_id,reason,created_by,created_at) VALUES ('x','blocked','bo','restricted',?,CURRENT_TIMESTAMP)",
            ids['admin'],
        )
        req(portal, status=403)
