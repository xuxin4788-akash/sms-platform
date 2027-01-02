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
    def test_country_locked_commissions_and_legacy_reads(self):
        from cases.rules import validate

        tier = dict(min=0, min_op='>=', max=None, max_op=None, bonus_micros=7)
        ve = dict(
            country='ve', bucket='S1', metric='collected_count',
            tiers=[dict(tier, tl_bonus_micros=-3)], tl_mode='fixed',
        )
        bo = dict(ve, country='bo', tl_mode='percent', tl_rate_bps=1000, tiers=[tier])
        spec = dict(mode='interval', entries=[ve, bo])
        validate('bonus_tiers', spec)
        for invalid in (
            dict(bo, tl_rate_bps=999), dict(bo, tl_rate_bps=1000.0),
            dict(bo, tiers=ve['tiers']), dict(ve, tl_rate_bps=1000), dict(ve, country='bo'),
            dict(bo, country='ve'), {k: v for k, v in ve.items() if k != 'tl_mode'},
        ):
            with self.assertRaises(ValueError):
                validate('bonus_tiers', dict(spec, entries=[invalid]))
        validate('bonus_tiers', dict(spec, entries=[dict(bo, tl_rate_bps=750)]), stored=True)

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
                # Recheck with the same column visibility as the read-only deployment probe.
                namespace = db.execute('SELECT current_schema() AS n').fetchone()['n']
                db.execute(f'GRANT USAGE ON SCHEMA "{namespace}" TO sms_runtime')
                db.execute('GRANT SELECT ON module_migrations TO sms_runtime')  # From the staff owner install
                db.execute('SET LOCAL ROLE sms_runtime')
                db.execute(schema.contract())
                db.rollback()
                tables = db.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=current_schema() AND tablename LIKE 'payroll_%'"
                ).fetchall()
                self.assertEqual(
                    {r['tablename'] for r in tables},
                    {
                        'payroll_daily_rates',
                        'payroll_unbind_rulings',
                        'payroll_adjustments',
                        'payroll_daily_marks',
                        'payroll_stage_settings',
                        'payroll_lead_configs',
                        'payroll_lead_daily_marks',
                    },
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


def seed(a, *, incentives=False, holidays=False):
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
        db.execute("INSERT INTO access_grants VALUES (?,?,'group_lead','')", (ids['lead'], t))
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
        if incentives:
            from cases.rules import validate

            ve, bo = spec['entries']
            ve.update(tl_mode='fixed')
            ve['tiers'][0].update(bonus_micros=-12, tl_bonus_micros=-3)
            bo.update(tl_mode='percent', tl_rate_bps=1000)
            bo['tiers'][0].update(bonus_micros=-13)
            if holidays:
                ve["tiers"][0].update(bonus_micros=12, tl_bonus_micros=3)
            validate('bonus_tiers', spec)
        db.execute(
            """INSERT INTO case_rule_versions (id,team_id,client_id,kind,version,name,spec_json,is_active,created_by,created_at,effective_from) VALUES ('rule',?,'client','bonus_tiers',1,'bonus',?,TRUE,?,CURRENT_TIMESTAMP,'2000-01-01')""",
            (t, json.dumps(spec), t),
        )
        db.execute(
            """INSERT INTO case_import_batches VALUES ('b',?,'client','repayment','rule','sample','x','2026-01-05','committed',4,4,0,0,0,44,?,CURRENT_TIMESTAMP,NULL,NULL,NULL)""",
            (t, t),
        )
        for cc, account in [('ve', 'one'), ('bo', 'three')]:
            for day in (('2026-12-25','2027-01-01') if holidays else ('2026-01-05', '2026-01-06')):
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
            d=req(path + half)['items'][5]
            if decision!='none':
                self.assertEqual((d['bonus_micros'],d['bonus_detail'],d['rank_bonus_micros'],
                                  d['rank_candidate'],d['tl_bonus_micros']),(0,[],0,False,0))
            else:
                self.assertEqual(d['bonus_micros'],10)
        self.assertEqual(req(path + half)['items'][5]['base_micros'], 3)
        for bad in (-1, 8, True, 1.5, '3'):
            req('rulings', dict(rule, custom_base_micros=bad), 400, 'PUT')
        req('rulings', dict(rule, ruling='full', custom_base_micros=0), 400, 'PUT')
        for amount in (0, 5, 7, None):
            req('rulings', dict(rule, custom_base_micros=amount), method='PUT')
            d = req(path + half)['items'][5]
            self.assertEqual(d['attendance'], 'absent')
            self.assertEqual(d['custom_base_micros'], amount)
            self.assertEqual(d['base_micros'], 3 if amount is None else amount)
            self.assertEqual((d['points_hundredths'], d['bonus_micros'], d['rank_bonus_micros']), (0, 0, 0))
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
        self.assertEqual(req(path + week)['entry']['net_total_micros'], 21)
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
        self.assertEqual(req(path + week)['entry']['net_total_micros'], 22)
        req('rates', dict(stage_id='s', country='ve', daily_base_micros=9, effective_from='2026-01-06'))
        self.assertEqual(req(path + week)['entry']['net_total_micros'], 23)
        req('rates', dict(stage_id='s', country='ve', daily_base_micros=7, effective_from='2026-01-06'))
        self.assertEqual(req(path + week)['entry']['deduction_excess_micros'], 0)
        extra = req('adjustments', dict(change, kind='deduction', amount_micros=40))['id']
        entry = req(path + week)['entry']
        self.assertEqual((entry['net_total_micros'], entry['deduction_excess_micros']), (0, 18))
        file = req('export' + week)
        self.assertEqual(file.headers['Cache-Control'], 'private, no-store')
        self.assertIn('2026-W02', file.headers['Content-Disposition'])
        book = load_workbook(BytesIO(file.data))
        self.assertEqual(book.sheetnames, ['VE_USDT', 'BO_BOB', 'Resumen_Lideres', 'Detalle_diario'])
        self.assertEqual(book.active['F2'].value, '00123456')
        self.assertEqual(book.active['E2'].data_type, 's')
        self.assertEqual(book.worksheets[-1].max_row, 15)
        for sheet in book.worksheets[:2]:
            self.assertEqual(sheet['O1'].value, 'Descuento excedente')
        self.assertEqual(book.active['O2'].value, '0.000018')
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
        for reason,stamp in [('morning_unbind','13:30:00'),('schedule_missing_unbind','04:00:01'),('schedule_off_unbind','04:01:00'),('no_checkin_unbind','15:01:01')]:
            update("UPDATE staff_bindings SET end_reason=?,ended_at=? WHERE id='two'",reason,'2026-01-06 '+stamp)
            item = req(path + week)['items'][1]
            self.assertEqual((item['base_micros'],item['unbound_today'],item['unbind_ruling']),(0,0,'none'))
        self.assertEqual((item['attendance'],item['bonus_micros'],item['points_hundredths']),('absent',0,0))
        req('marks', dict(profile_id='ve',work_date_ve='2026-01-06',attendance='present'),method='PUT')
        self.assertEqual(req(path + week)['items'][1]['attendance'],'present')
        update("UPDATE staff_bindings SET end_reason='approved_unbind',ended_at='2026-01-06 22:17:00' WHERE id='two'")
        self.assertTrue(req(path + week)['items'][1]['unbound_today'])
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
        self.assertNotIn('bonus_detail', own['items'][1])
        update(
            "UPDATE staff_profiles SET enabled=0,resigned_at=?,portal_access_until=? WHERE id='ve'",
            datetime.utcnow(),
            datetime.utcnow() + timedelta(days=1),
        )
        self.assertEqual(req(portal + week)['entry']['net_total_micros'], 22)
        req('/api/staff-portal/payout-capture/token', {}, status=403)
        update("UPDATE staff_profiles SET portal_access_until='2025-01-01' WHERE id='ve'")
        req(portal, status=401)

        login('bo')
        req('/api/staff-portal/payout-capture/token', {}, status=403)
        update("UPDATE users SET must_change_password=1 WHERE id=?", ids['bo'])
        req(portal, status=403)
        update("UPDATE users SET must_change_password=0 WHERE id=?", ids['bo'])
        req(portal)
        update(
            "INSERT INTO staff_blacklist(id,phone_hash,source_profile_id,reason,created_by,created_at) VALUES ('x','blocked','bo','restricted',?,CURRENT_TIMESTAMP)",
            ids['admin'],
        )
        req(portal, status=403)


class PayrollUpgrade(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            if (
                db.db_type == 'postgres'
                and not db.execute("SELECT 1 FROM pg_roles WHERE rolname='sms_runtime'").fetchone()
            ):
                db.execute("CREATE ROLE sms_runtime NOLOGIN")
                db.commit()
            cases.init(db, runtime=True)
            v1 = schema.SCRIPT.read_text().split('-- BEGIN PAYROLL\n')[1].split('-- BEGIN PAYROLL V2')[0]
            for stmt in v1.split(';'):
                if stmt.strip():
                    db.execute(stmt)
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at,country)
                VALUES ('p','V-01','Ana',?,1,?,CURRENT_TIMESTAMP,'ve')""",
                (uid, uid),
            )
            db.execute(
                """INSERT INTO payroll_adjustments(id,team_id,profile_id,work_date_ve,kind,amount_micros,
                country,currency,reason,created_by,created_at)
                VALUES ('old',?,'p','2026-01-01','deduction',33,'ve','USDT','example',?,CURRENT_TIMESTAMP)""",
                (uid, uid),
            )
            db.commit()
            for version in (1, 2, 3, 3):
                if version == 2:
                    v2 = (
                        schema.SCRIPT.read_text()
                        .split('-- BEGIN PAYROLL V2')[1]
                        .split('-- BEGIN PAYROLL V3')[0]
                    )
                    for stmt in v2.split(';'):
                        if stmt.strip():
                            db.execute(stmt)
                    db.execute(
                        """INSERT INTO payroll_lead_configs VALUES
                        (?,?,'ve','weekly','2026-01-01',100,777,?,CURRENT_TIMESTAMP)""",
                        (uid, uid, uid),
                    )
                    db.commit()
                if version == 3:
                    schema.init(db, runtime=True)
                    if db.db_type == 'postgres':
                        db.execute(schema.contract())
                    old = db.execute('SELECT * FROM payroll_lead_configs').fetchone()
                    self.assertEqual(
                        (old['pay_mode'], old['daily_points_target_hundredths'], old['period_base_micros']),
                        ('points', 100, 777),
                    )
                    self.assertEqual(
                        [
                            r['version']
                            for r in db.execute(
                                "SELECT version FROM module_migrations WHERE module='payroll' ORDER BY version"
                            ).fetchall()
                        ],
                        [1, 2, 3, 4],
                    )
                    db.commit()
                    with self.assertRaises(Exception):
                        db.execute("UPDATE payroll_lead_configs SET pay_mode='protected'")
                    db.rollback()
                self.assertEqual(
                    db.execute(
                        "SELECT max(version) v FROM module_migrations WHERE module='payroll'"
                    ).fetchone()['v'],
                    4 if version == 3 else version,
                )
                self.assertEqual(
                    db.execute("SELECT amount_micros FROM payroll_adjustments WHERE id='old'").fetchone()[
                        'amount_micros'
                    ],
                    33,
                )


class Incentives(base.PolicyTest):
    def check_policy(self, a):
        from openpyxl import load_workbook

        ids = seed(a, incentives=True)
        c = a.app.test_client()
        with c.session_transaction() as s:
            s.update(user_id=ids['boss'], session_token='pay')
        week = '?cycle=weekly&period=2026-W02'

        def put(path, body, status=200):
            res = c.put('/api/payroll/' + path, json=body)
            self.assertEqual(res.status_code, status, res.data)

        def get(path):
            res = c.get('/api/payroll/' + path + week)
            self.assertEqual(res.status_code, 200, res.data)
            return res.json

        def day(cc):
            return get('employees/' + cc + '/days')['items'][0]

        def groups():
            return {g['country']: g for g in get('report')['groups']}

        for country in ('ve', 'bo'):
            put(
                'stage-settings',
                dict(
                    stage_id='s',
                    country=country,
                    top1_micros=33,
                    top2_micros=15,
                    points_weight_hundredths=150,
                ),
            )
        target = dict(profile_id='ve', work_date_ve='2026-01-06')
        put('marks', dict(target, rank_type='top1'))
        for ruling, points, rank in [('half',0,0), ('full',0,0), ('none',150,33)]:
            put('rulings',dict(target,ruling=ruling))
            item=get('employees/ve/days')['items'][1]
            self.assertEqual((item['points_hundredths'],item['rank_bonus_micros']),(points,rank))
            if not rank:
                self.assertFalse(item['rank_candidate'])
                self.assertEqual((item['bonus_detail'],item['tl_bonus_micros']),([],0))
        put('marks',dict(target,rank_type=''))
        self.assertTrue(groups()['bo']['missing_config'])
        config = dict(
            lead_id=ids['lead'],
            country='bo',
            cycle_type='weekly',
            effective_from='2026-01-05',
            daily_points_target_hundredths=100,
            period_base_micros=700,
        )
        put('lead-configs', dict(config, lead_id=ids['other']), 403)
        put('lead-configs', config)
        put('lead-configs', dict(config, effective_from='2026-01-12', period_base_micros=1))
        mark = dict(profile_id='bo', work_date_ve='2026-01-05')
        self.assertTrue(day('bo')['rank_candidate'])
        self.assertEqual(day('bo')['tl_bonus_micros'], -2)
        put('marks', dict(mark, rank_type='top1', acta_halves=3))
        self.assertEqual(day('bo')['tl_bonus_micros'], 2)
        g = groups()['bo']
        self.assertEqual(
            (
                g['actual_points_hundredths'],
                g['period_points_target_hundredths'],
                g['points_salary_micros'],
                g['lead_total_micros'],
            ),
            (1050, 700, 1050, 1050),
        )
        put('marks', dict(mark, rank_type='top2'))
        self.assertEqual(day('bo')['rank_bonus_micros'], 15)
        put('marks', dict(mark, rank_type='top1,top2'), 400)
        put('marks', dict(mark, rank_type='top1', rank_bonus_micros=39))
        self.assertEqual(day('bo')['rank_bonus_micros'], 39)
        put('marks', dict(mark, rank_type=''))
        self.assertEqual(day('bo')['rank_bonus_micros'], 0)
        self.assertEqual(groups()['bo']['acta_halves'], 3)
        ve = get('employees/ve/days')['entry']
        self.assertEqual(
            (ve['bonus_total_micros'], ve['tl_bonus_micros'], ve['deduction_excess_micros']), (-24, -6, 24)
        )
        with c.session_transaction() as s:
            s.update(user_id=ids['admin'], session_token='pay')
        x = c.get('/api/payroll/export' + week + '&team_id=' + str(ids['boss']))
        wb = load_workbook(BytesIO(x.data))
        self.assertIn('Bono TL', [v.value for v in wb['Resumen_Lideres'][1]])
        self.assertIn('-0.000012', [v.value for row in wb['Detalle_diario'] for v in row])
        with c.session_transaction() as s:
            s.update(user_id=ids['boss'], session_token='pay')
        c.post(
            '/api/payroll/rates',
            json=dict(stage_id='s', country='bo', daily_base_micros=5, effective_from='2026-01-01'),
        )
        self.assertEqual(day('bo')['base_micros'], 5)
        from datetime import date
        from unittest.mock import patch
        path = 'employees/bo/days'
        closed = get(path)
        with patch('payroll.calc.today', return_value=date(2026, 1, 7)):
            current = get(path)
            half = c.get('/api/payroll/' + path + '?cycle=semimonthly&period=2026-01-H1').json
            self.assertEqual(groups()['bo']['period_points_target_hundredths'], 700)
            self.assertEqual(groups()['bo']['actual_points_hundredths'], 450)
            for result in (current, half):
                entry = result['entry']
                self.assertEqual((entry['base_total_micros'],entry['payable_days_halves'],
                                  entry['actual_points_hundredths']), (15,6,450))
                future = [d for d in result['items'] if d['work_date_ve']>'2026-01-07']
                self.assertEqual(len(future), 4 if result is current else 8)
                empty = dict(bound=0,account_count=0,account_username='',stage_id=None,stage_code='',
                             client_code='',unbound_today=0,unbind_time_ve='',unbind_ruling='none',
                             rate_micros=0,base_micros=0,bonus_micros=0,bonus_detail=[],factor=0,
                             points_hundredths=0,tl_bonus_micros=0)
                for item in future:
                    self.assertEqual({k:item[k] for k in empty},empty)
        with patch('payroll.calc.today', return_value=date(2026, 1, 11)):
            self.assertEqual(get(path),closed)
            self.assertEqual(closed['entry']['base_total_micros'],35)
        for state in ('absent', 'off'):
            put('marks', dict(mark, attendance=state, rank_type='top1', rank_bonus_micros=39))
            d = day('bo')
            self.assertEqual((d['rank_bonus_micros'], d['rank_type'], d['rank_candidate'], d['bonus_detail']),
                             (0, '', False, []))
            self.assertEqual(
                (d['bonus_micros'], d['base_micros'], d['tl_bonus_micros'], d['points_hundredths']),
                (0, 0, 0, 0),
            )
        put('lead-configs', dict(config, daily_points_target_hundredths=200))
        self.assertEqual(groups()['bo']['points_salary_micros'], 450)
        with c.session_transaction() as s:
            s.update(user_id=ids['bo'], session_token='pay')
        receipt = c.get('/api/staff-portal/payroll' + week)
        self.assertEqual(receipt.status_code, 200)
        for secret in (
            'recruiter_id',
            'recruiter_name',
            'tl_bonus', 'pay_mode', 'lead_worked_days_halves', 'points_salary_micros', 'period_base_micros',
            'acta_halves',
            'profile_id',
            'stage_id',
            'lead_id',
            'updated_by',
            'rule_id',
        ):
            self.assertNotIn(secret, receipt.text)
        put('marks', mark, 403)


class LeadPay(base.PolicyTest):
    def check_policy(self, a):
        from datetime import date
        from unittest.mock import patch
        from openpyxl import load_workbook
        from payroll import calc

        ids = seed(a, incentives=True)
        lid, team = ids['lead'], ids['boss']
        c = a.app.test_client()
        with c.session_transaction() as session:
            session.update(user_id=team, session_token='pay')
        root = '/api/payroll/'
        config = dict(
            lead_id=lid,
            country='ve',
            cycle_type='semimonthly',
            effective_from='2026-01-01',
            daily_points_target_hundredths=1000,
            period_base_micros=600_000_000,
        )
        for key, length, expected in [
            ('2026-01-H1', 15, 290322580),
            ('2026-01-H2', 16, 309677419),
            ('2026-02-H1', 15, 321428571),
            ('2026-02-H2', 13, 278571428),
            ('2024-02-H2', 14, 289655172),
            ('2026-04-H1', 15, 300000000),
            ('2026-04-H2', 15, 300000000),
            ('2026-W02', 7, 600000000),
        ]:
            period = calc.selected(
                dict(cycle='weekly' if 'W' in key else 'semimonthly', period=key), date(2026, 1, 1)
            )
            for mode in ('points', 'protected'):
                cfg = dict(
                    config,
                    pay_mode=mode,
                    effective_from='2023-01-01',
                    daily_points_target_hundredths=1000 if mode == 'points' else 0,
                )
                result = calc.lead_pay(
                    period,
                    dict(lead_id=lid, actual_points_hundredths=1000 * length, tl_bonus_micros=7),
                    cfg,
                    {},
                    '2027-01-01',
                )
                # New Year's Day counts twice for protected pay only.
                salary = 309677419 if mode == 'protected' and key == '2026-01-H1' else expected
                self.assertEqual(result['points_salary_micros'], salary, (key, mode))
                self.assertEqual(result['lead_total_micros'], salary + 7)
                if mode == 'points':
                    self.assertEqual(result['period_points_target_hundredths'], length * 1000)

        def put(path, body, status=200):
            response = c.put(root + path, json=body)
            self.assertEqual(response.status_code, status, response.data)
            return response.json

        def groups(params):
            return {g['country']: g for g in c.get(root + 'report' + params).json['groups']}

        clock = self.enterContext(patch('payroll.calc.today', return_value=date(2026, 1, 31)))
        put('lead-configs', dict(config, daily_points_target_hundredths=0), 400)
        put('lead-configs', dict(config, pay_mode='other'), 400)
        put(
            'stage-settings',
            dict(stage_id='s', country='bo', points_weight_hundredths=1000, top1_micros=0, top2_micros=0),
        )
        put('lead-configs', dict(config, country='bo'))
        points = groups('?cycle=semimonthly&period=2026-01-H2')['bo']
        self.assertEqual(
            (
                points['pay_mode'],
                points['period_points_target_hundredths'],
                points['points_denominator_hundredths'],
                points['points_salary_micros'],
            ),
            ('points', 16000, 31000, 309677419),
        )
        protected = dict(config, pay_mode='protected')
        for cc in ('ve', 'bo'):
            saved = put('lead-configs', dict(protected, country=cc))
            self.assertTrue(all(r['daily_points_target_hundredths'] == 0 for r in saved['configs'] if r['country'] == cc))
        h1 = '?cycle=semimonthly&period=2026-01-H1'
        h2 = h1.replace('H1', 'H2')
        for cc, g in groups(h1).items():
            self.assertNotEqual(g['tl_bonus_micros'], 0, cc)
            self.assertEqual(g['lead_total_micros'], 309677419 + g['tl_bonus_micros'])
        self.assertEqual(groups(h2)['ve']['points_salary_micros'], 309677419)
        mark = dict(lead_id=lid, work_date_ve='2026-01-18', attendance='half')
        for state, pay in [('off', 290322580), ('absent', 290322580), ('half', 300000000)]:
            put('lead-marks', dict(mark, attendance=state))
            self.assertEqual([g['points_salary_micros'] for g in groups(h2).values()], [pay, pay])
        put('lead-marks', dict(mark, attendance='invalid'), 400)
        put('lead-marks', dict(mark, work_date_ve='2026-02-01'), 400)
        put('lead-marks', dict(mark, team_id=ids['other']), 403)
        put('lead-marks', dict(mark, lead_id=ids['other']), 403)
        path = root + f'leads/{lid}/days' + h2
        self.assertEqual(c.get(path + '&team_id=' + str(ids['other'])).status_code, 403)
        put('lead-configs', dict(protected, effective_from='2026-01-18'))
        clock.return_value = date(2026, 1, 19)
        items = c.get(path + '&country=ve').json['items']
        self.assertEqual([r['work_date_ve'] for r in items if r['payable']], ['2026-01-18', '2026-01-19'])
        self.assertEqual(items[2]['attendance'], 'half')
        self.assertFalse(items[-1]['editable'])
        self.assertEqual(groups(h2)['ve']['lead_worked_days_halves'], 3)
        self.assertEqual(groups(h2)['bo']['lead_worked_days_halves'], 7)
        clock.return_value = date(2026, 1, 15)
        self.assertEqual(groups(h2)['ve']['points_salary_micros'], 0)
        clock.return_value = date(2026, 1, 31)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_profiles SET lead_id=NULL WHERE team_id=?", (team,))
            db.commit()
        chosen = h2 + f'&lead_id={lid}&country=bo'
        with a.app.app_context():
            db = a.get_db()
            schema.init(db, runtime=True)
            db.commit()
            row = db.execute('SELECT * FROM payroll_lead_daily_marks').fetchall()
            self.assertEqual(len(row), 1)
            self.assertEqual((row[0]['attendance'], row[0]['updated_by']), ('half', team))
            if db.db_type == 'postgres':
                db.execute('GRANT DELETE ON payroll_lead_daily_marks TO sms_runtime')
                with self.assertRaisesRegex(Exception, 'privileges'):
                    db.execute(schema.contract())
                db.rollback()
                db.execute('ALTER TABLE payroll_lead_configs DROP CONSTRAINT payroll_lead_target')
                with self.assertRaisesRegex(Exception, 'payroll_lead_target'):
                    db.execute(schema.contract())
                db.rollback()

        empty = groups(chosen)['bo']
        self.assertEqual((empty['count'], empty['lead_total_micros']), (0, 300000000))
        for extra in ('&q=Ana', '&pending_unbind=1'):
            self.assertEqual(groups(chosen + extra), {})
        with c.session_transaction() as session:
            session.update(user_id=ids['admin'], session_token='pay')
        res = c.get(root + 'export' + chosen + '&team_id=' + str(team))
        sheet = load_workbook(BytesIO(res.data))['Resumen_Lideres']
        self.assertEqual(sheet.max_row, 2)
        self.assertTrue(all(v.data_type == 's' for v in sheet[2]))
        self.assertTrue({'Protección', '15.5 / 31', '300.000000'} <= {v.value for v in sheet[2]})
        with a.app.app_context():
            db = a.get_db()
            db.execute("DELETE FROM access_grants WHERE subject_id=? AND capability='group_lead'", (lid,))
            db.commit()
        self.assertEqual(c.get(path + '&team_id=' + str(team)).status_code, 200)
        self.assertEqual(c.get(root + 'report' + chosen + '&team_id=' + str(team)).json['groups'], [])
        with c.session_transaction() as session:
            session.update(user_id=ids['ve'], session_token='pay')
        self.assertEqual(c.get(path).status_code, 403)
        put('lead-marks', mark, 403)
        receipt = c.get('/api/staff-portal/payroll' + h2)
        self.assertEqual(receipt.status_code, 200)
        for field in (
            'pay_mode',
            'lead_worked_days_halves',
            'period_base_days',
            'lead_total_micros',
            'points_salary_micros',
            'points_denominator_hundredths',
            'tl_bonus_micros',
        ):
            self.assertNotIn(field, receipt.text)


class MultiStagePay(base.PolicyTest):
    def check_policy(self, a):
        from payroll.calc import ledger
        ids = seed(a)
        team = ids['boss']
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE case_rule_versions SET is_active=FALSE,archived_at=CURRENT_TIMESTAMP WHERE id='rule'")
            db.execute("UPDATE case_stages SET code='T0' WHERE id='s'")
            db.execute("""INSERT INTO case_stages(id,team_id,code,name,client_id,created_by,created_at,updated_at)
                VALUES ('next',?,'T-1','Next','client',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (team, team))
            db.execute("UPDATE case_account_stages SET ended_at='2026-01-06 04:00:00'")
            db.execute("""INSERT INTO case_account_stages(id,team_id,account_id,stage_id,started_at,assigned_by,created_at)
                SELECT 'next-'||id,team_id,account_id,'next',ended_at,assigned_by,CURRENT_TIMESTAMP
                FROM case_account_stages WHERE stage_id='s'""")
            db.commit()
        client = a.app.test_client()
        with client.session_transaction() as s:
            s.update(user_id=team, session_token='pay')

        def save(stage, cc, amount, cid='client'):
            entry = dict(bucket=stage, country=cc, metric='collected_count', tl_mode='fixed',
                         tiers=[dict(min=1, min_op='>=', max=None, max_op=None, bonus_micros=amount)])
            if cc == 'bo':
                entry.update(tl_mode='percent', tl_rate_bps=1000)
            result = client.post('/api/cases/rules', json=dict(kind='bonus_tiers', name=stage+cc,
                client_id=cid, spec=dict(mode='interval', entries=[entry]), activate_new=True))
            self.assertEqual(result.status_code, 201, result.json)
            return result.json['id']

        period = dict(date_from='2026-01-05', date_to='2026-01-06')
        def report(**opts):
            response = client.get('/api/cases/performance', query_string=dict(client_id='client', **period, **opts))
            self.assertEqual(response.status_code, 200, response.json)
            return response.json

        def verify(expected):
            data = report()
            totals = data['summary']
            self.assertEqual((totals['bonus_usdt_micros'], totals['bonus_bob_micros']),
                             (40, 20 + expected['T-1','bo'][1]))
            self.assertEqual({(b['bucket'], b['staff_country']): (b['rule_id'], b['bonus_micros'])
                              for row in data['items'] for b in row['buckets']}, expected)
            with a.app.app_context():
                rows, _ = ledger(a.get_db(), team, period, as_of=period['date_to'])
            seen = {}
            for row in rows:
                cc = row['entry']['country']
                for day in row['items']:
                    hit, = day['bonus_detail']
                    seen[hit['stage'], cc] = hit['rule_id'], hit['bonus_micros']
                    self.assertEqual(hit['currency'], 'BOB' if cc == 'bo' else 'USDT')
                    self.assertEqual(day['tl_bonus_micros'], hit['bonus_micros']//10 if cc == 'bo' else 0)
            self.assertEqual(seen, expected)

        expected = {(stage, cc): (save(stage, cc, amount), amount)
                    for stage, cc, amount in [('T0','ve',10), ('T0','bo',20), ('T-1','ve',30), ('T-1','bo',40)]}
        verify(expected)
        self.assertEqual(len(report()['active_rules']), 4)
        specific = expected['T-1','bo'][0]
        save('T0','ve',900,None)
        fallback = save('T-1','bo',80,None)
        verify(expected)
        self.assertEqual(report()['rule']['id'], specific)
        self.assertEqual(client.post('/api/cases/rules/'+specific+'/deactivate', json={}).status_code, 200)
        expected['T-1','bo'] = fallback, 80
        verify(expected)
        explicit = report(rule_version_id=specific)
        self.assertEqual(explicit['active_rules'], [explicit['rule']])
        self.assertEqual(explicit['summary']['bonus_bob_micros'], 40)
        self.assertEqual(explicit['summary']['bonus_usdt_micros'], 0)


class DailyRanking(base.PolicyTest):
    def check_policy(self, a):
        import json
        from payroll.calc import ledger

        ids = seed(a)
        team = ids['boss']
        day = '2026-01-05'
        period = dict(date_from=day, date_to=day)
        client = a.app.test_client()
        with client.session_transaction() as s:
            s.update(user_id=team, session_token='pay')
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE case_repayments SET match_status='voided'")
            db.execute("UPDATE case_account_stages SET ended_at=started_at WHERE id='three'")
            db.execute("UPDATE case_rule_versions SET is_active=FALSE,archived_at=CURRENT_TIMESTAMP WHERE id='rule'")
            db.commit()

        entries = [dict(bucket='S1', country=cc, metric='count_recovery_rate', tl_mode='fixed',
                        tiers=[dict(min=700, min_op='>=', max=None, max_op=None,
                                    bonus_micros=100, tl_bonus_micros=20)]) for cc in ('bo','ve')]
        entries[0].update(tl_mode='percent', tl_rate_bps=1000)
        del entries[0]['tiers'][0]['tl_bonus_micros']
        rule = client.post('/api/cases/rules', json=dict(kind='bonus_tiers', name='Daily',
            client_id='client', spec=dict(mode='interval', entries=entries), activate_new=True))
        self.assertEqual(rule.status_code,201,rule.json)

        for include, ext, expected in [(False,6,False), (True,6,True), (True,8,True), (False,None,None)]:
            # one has S1 assigned despite the sheet's t0. three falls back to s1.
            raw = ('agent,bucket,assigned count,collected count,collected amount,extension count,extension amount\n'
                   'one,t0,100,5,20,3,2\nthree,s1,100,2,5,0,0\n')
            if ext is not None:
                raw += f'M-3D,s1,100,{ext},9000,0,0\nM-Fydi,s1,100,1,9999,0,0\n'
            resp = client.post('/api/cases/imports/commit',data=dict(kind='daily_summary',
                client_id='client', business_date=day, override=json.dumps(dict(include_extensions=include)),
                file=(BytesIO(raw.encode()),'daily.csv')))
            self.assertEqual(resp.status_code,201,resp.json)
            report = client.get('/api/cases/performance', query_string=dict(client_id='client', **period)).json
            self.assertEqual(len(report['items']),2)
            self.assertEqual({b['bucket'] for r in report['items'] for b in r['buckets']},{'S1'})
            total = report['summary']
            self.assertEqual((total['assigned_count'],total['collected_count'],total['collected_amount_micros'],
                              total['bonus_usdt_micros']), (200,10 if include else 7,27000000 if include else 25000000,
                                                             100 if include else 0))
            with a.app.app_context():
                rows,hints = ledger(a.get_db(),team,period,as_of=day)
            self.assertEqual(hints['unmatched_count'],0)
            days = {r['entry']['country']:r['items'][0] for r in rows}
            self.assertEqual(set(days), {'ve','bo'})
            self.assertEqual((days['ve']['bonus_micros'],days['ve']['tl_bonus_micros']),
                             (100,20) if include else (0,0))
            winner, = days['ve']['performance']
            other, = days['bo']['performance']
            self.assertFalse(other['internal_candidate'])
            self.assertFalse(other['candidate'])
            self.assertEqual(winner['count_recovery_rate_bps'],800 if include else 500)
            self.assertTrue(winner['internal_candidate'])
            self.assertIs(winner['external_candidate'],expected)
            self.assertEqual(winner['external_top_value'],None if ext is None else ext*100)
            self.assertIs(winner['candidate'],expected is not False)
            self.assertEqual(client.post('/api/cases/imports/'+resp.json['id']+'/void',
                                         json=dict(void_reason='replace')).status_code,200)


class HolidayPay(base.PolicyTest):
    def check_policy(self, a):
        from datetime import date
        from unittest.mock import patch
        from payroll import calc, reports

        self.enterContext(patch('payroll.calc.today', return_value=date(2027, 1, 2)))
        ids = seed(a, incentives=True, holidays=True)
        t = ids['boss']
        c = a.app.test_client()
        with c.session_transaction() as session:
            session.update(user_id=t, session_token='pay')
        root = '/api/payroll/'
        days = ('2026-12-25', '2027-01-01')
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2027-01-01 22:00:00' WHERE id='one'")
            for day in days:
                db.execute("INSERT INTO staff_duty_schedules VALUES (?,'ve',?,'absent',?,CURRENT_TIMESTAMP)",(t,day,t))
            db.commit()

        def put(path, **kw):
            r = c.put(root+path,json=kw)
            self.assertEqual(r.status_code,200,r.data)

        def item(pid):
            with a.app.app_context():
                records,_ = calc.ledger(a.get_db(),t,dict(date_from=day,date_to=day))
                return next(r['items'][0] for r in records if r['entry']['profile_id']==pid)

        r = c.post(root+'rates',json=dict(stage_id='s',country='ve',daily_base_micros=7,effective_from='2026-01-05'))
        self.assertEqual(r.status_code,200,r.data)
        put('stage-settings',stage_id='s',country='ve',top1_micros=33,top2_micros=15,points_weight_hundredths=150)
        for day in days:
            target = dict(profile_id='ve',work_date_ve=day)
            d = item('ve')
            self.assertEqual((d['attendance'],d['base_micros'],d['bonus_micros'],d['points_hundredths']),('absent',0,0,0))
            put('marks',**target,attendance='present',rank_type='top1',rank_bonus_micros=39)
            for halves in (1,2):
                put('marks',**target,acta_halves=halves)
                d = item('ve')
                self.assertEqual((d['rate_micros'],d['base_micros'],d['bonus_micros'],d['tl_bonus_micros']),(7,14,24,6))
                self.assertEqual((d['rank_base_micros'],d['rank_bonus_micros'],d['points_hundredths']),(39,78,300))
            put('marks',profile_id='bo',work_date_ve=day,rank_type='top1',rank_bonus_micros=39)
            bo = item('bo')
            self.assertEqual((bo['bonus_micros'],bo['tl_bonus_micros']),(-13,6))
            put('marks',**target,attendance='off')
            self.assertEqual(item('ve')['holiday_multiplier'],1)
        put('rulings',**target,ruling='half',custom_base_micros=5)
        self.assertEqual(item('ve')['base_micros'],0)
        put('marks',**target,attendance='present')
        d = item('ve')
        self.assertEqual((d['holiday_multiplier'],d['base_micros'],d['factor'],d['rank_candidate']),(1,5,0,False))
        row = dict(metric='recovery_rate',assigned_amount_micros=0,assigned_count=1,
                   count_recovery_rate_bps=4567,recovery_rate_bps=1234)
        self.assertEqual(reports.displayed_rate(row),'45.67%')
        row.update(assigned_amount_micros=10)
        self.assertEqual(reports.displayed_rate(row),'12.34%')
        self.assertEqual(reports.displayed_rate(dict(row,metric='count_recovery_rate')),'45.67%')
