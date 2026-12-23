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

        spec = dict(metric='collected_amount', buckets={
            'S1': [dict(min=0, max=100, rate_bps=10000, flat_bonus_micros=10)]
        })
        sample = dict(assigned_count=1, assigned_amount_micros=100, collected_count=1, collected_amount_micros=50)
        self.assertIsNone(calculate_bonus({'code': 'AC', 'currency': 'USD'}, {'id': 'old'}, spec, 've', 'S1', sample))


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
                self.assertEqual({r['tablename'] for r in tables}, {
                    'payroll_daily_rates', 'payroll_periods', 'payroll_entries', 'payroll_daily_items'
                })
                for privilege in ('DELETE', 'TRUNCATE', 'CREATE'):
                    db.execute(
                        f"GRANT {privilege} ON "
                        + (
                            'SCHEMA ' + db.execute('SELECT current_schema() AS n').fetchone()['n']
                            if privilege == 'CREATE'
                            else 'payroll_entries'
                        )
                        + ' TO sms_runtime'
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
        week = dict(cycle_type='weekly', date_from='2026-01-05', date_to='2026-01-11')
        req('periods', dict(week, date_to='2026-01-12'), 400)
        half = dict(cycle_type='semimonthly', date_from='2026-02-16', date_to='2026-02-28')
        req('periods', dict(half, date_to='2026-02-27'), 400)
        # Training-only bindings must never pay salary. Valid payments still
        # qualify a former employee even when no formal binding overlaps.
        with a.app.app_context():
            db = a.get_db()
            db.execute(
                "UPDATE staff_profiles SET confirmed_at='2026-02-01', enabled=0, resigned_at='2026-02-02' WHERE id='bo'"
            )
            db.commit()
        former = req('periods', dict(cycle_type='semimonthly', date_from='2026-01-01', date_to='2026-01-15'))
        bo_row = req('periods/' + former['id'] + '?country=bo')['entries'][0]
        self.assertTrue(bo_row['resigned'])
        self.assertEqual(bo_row['payable_days_halves'], 0)
        self.assertEqual(bo_row['bonus_total_micros'], 26)
        feb = req('periods', half)
        self.assertFalse(req('periods/' + feb['id'])['entries'])
        with a.app.app_context():
            db = a.get_db()
            db.execute(
                "UPDATE staff_profiles SET confirmed_at=NULL, enabled=1, resigned_at=NULL WHERE id='bo'"
            )
            db.commit()
        req('periods', dict(half, date_from='2026-02-01', date_to='2026-02-15'))
        path = 'periods/' + req('periods', week)['id']
        self.assertEqual(path, 'periods/' + req('periods', week)['id'])
        rows = {e['country']: e for e in req(path)['entries']}
        self.assertEqual(rows['ve']['base_total_micros'], 12)
        self.assertEqual(req(path + '?country=ve&status=draft&q=00123456')['summary']['bo_bob']['count'], 0)
        self.assertEqual(len(req(path + '?lead_id=' + str(ids['lead']))['groups']), 2)
        login('admin')
        req(path + '?team_id=' + str(ids['other']), status=404)
        req('entries/' + rows['ve']['id'] + '?team_id=' + str(ids['other']), status=404)
        login('boss')
        self.assertEqual(rows['bo']['payable_days_halves'], 14)
        for cc, currency, fixed in [('ve', 'USDT', 10), ('bo', 'BOB', 13)]:
            row = rows[cc]
            self.assertNotIn('missing_fx', row)
            self.assertEqual((row['currency'], row['bonus_total_micros']), (currency, 2 * fixed))
            hit = req('entries/' + row['id'])['items'][0]['bonus_detail'][0]
            self.assertEqual((hit['currency'], hit['client_currency'], hit['bonus_micros']), (currency, 'MXN', fixed))
            self.assertEqual(set(hit), {
                'client_code', 'client_currency', 'stage', 'country', 'currency', 'metric', 'rule_id', 'tier',
                'assigned_count', 'assigned_amount_micros', 'collected_count', 'collected_amount_micros',
                'recovery_rate_bps', 'count_recovery_rate_bps', 'bonus_micros',
            })
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-06 04:00:00' WHERE id='one'")
            db.execute("UPDATE staff_bindings SET ended_at=NULL WHERE id='two'")
            db.commit()
        req(path + '/recalculate', {})
        day = req('entries/' + rows['ve']['id'])['items'][1]
        self.assertEqual((day['bound'], day['unbound_today'], day['unbind_time_ve']), (1, 0, ''))
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-06 22:17:00' WHERE id='two'")
            db.commit()
        req(path + '/recalculate', {})
        self.assertEqual(len(req(path + '?pending_unbind=1')['entries']), 1)
        eid = rows['ve']['id']
        bo = rows['bo']['id']
        item = 'entries/' + eid
        portal = '/api/staff-portal/payroll'
        login('ve')
        self.assertFalse(req(portal)['entries'])
        req(portal + '/' + eid, status=404)
        req('periods', status=403)
        login('boss')

        def change(action, status=200, targets=None):
            req('entries/status', dict(entry_ids=targets or [eid], action=action), status)

        change('verify', targets=[bo])
        change('reopen', targets=[bo])
        change('pay', 409)
        change('verify', 409, [bo, eid])
        self.assertEqual(req('entries/' + bo)['entry']['status'], 'draft')
        self.assertEqual(req('entries/' + bo)['entry']['bonus_total_micros'], 26)
        for ruling, total in [('none', 12), ('full', 5), ('half', 8)]:
            r = req(
                item,
                dict(
                    allowance_micros=4,
                    deduction_micros=1,
                    note='internal',
                    rulings=[dict(work_date_ve='2026-01-06', unbind_ruling=ruling)],
                ),
                method='PUT',
            )
            self.assertEqual(r['entry']['base_total_micros'], total)
            self.assertEqual(r['items'][1]['unbind_time_ve'], '18:17')
            self.assertEqual(r['items'][2]['base_micros'], 0)
        req(path + '/recalculate', {})
        self.assertEqual(req(item)['entry']['net_total_micros'], 31)
        req(item, dict(allowance_micros=2**63 - 1), 400, 'PUT')
        self.assertEqual(req(item)['entry']['allowance_micros'], 4)
        change('verify')
        change('reopen')
        change('verify', targets=[bo, eid])
        req('rates', dict(country='ve', stage_id='s', daily_base_micros=999, effective_from='2026-01-05'))
        req(path + '/recalculate', {})
        self.assertEqual(req(item)['entry']['net_total_micros'], 31)
        change('pay')
        change('reopen', 409)
        req(item, dict(note='change'), 409, 'PUT')
        req(path + '/recalculate', {})
        self.assertEqual(req(item)['entry']['net_total_micros'], 31)
        file = req(path + '/export')
        self.assertEqual(file.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(file.headers['X-Content-Type-Options'], 'nosniff')
        book = load_workbook(BytesIO(file.data))
        self.assertEqual(book.sheetnames, ['VE_USDT', 'BO_BOB', 'Resumen_Lideres'])
        self.assertEqual(book.active['F2'].value, '00123456')
        self.assertEqual(book.active['E2'].data_type, 's')

        def update(sql, *params):
            with a.app.app_context():
                db = a.get_db()
                db.execute(sql, params)
                db.commit()

        update(
            """UPDATE business_access SET settings='{"case_import":true,"export":false}' WHERE uid=?""",
            ids['boss'],
        )
        req(path + '/export', status=403)
        login('ve')
        self.assertEqual(len(req(portal)['entries']), 1)
        req(portal + '/' + bo, status=404)
        detail = req(portal + '/' + eid)
        self.assertNotIn('note', detail['entry'])
        self.assertNotIn('ruled_by', detail['items'][1])
        update(
            "UPDATE staff_profiles SET enabled=0,resigned_at=?,portal_access_until=? WHERE id='ve'",
            datetime.utcnow(),
            datetime.utcnow() + timedelta(days=1),
        )
        req(portal)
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
