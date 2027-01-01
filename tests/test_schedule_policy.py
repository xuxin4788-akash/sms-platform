"""Real policy and worker transactions on both disposable engines."""

from datetime import datetime, timezone
from unittest.mock import patch

import test_access_policy as base
from test_payroll_policy import seed
from staff import schedule, handover, schema


def client(a, uid):
    c = a.app.test_client()
    with c.session_transaction() as session:
        session.update(user_id=uid, session_token='pay')
    return c


class Duty(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team = ids['boss']
        lead, boss, outside, admin = [client(a, ids[k]) for k in ('lead', 'boss', 'other', 'admin')]
        url = '/api/staff/schedule'
        queue = url + '/requests'
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2026, 12, 30, 5)))
        item = dict(profile_id='ve', work_date_ve='2027-01-01', status='off')
        for c in (lead, boss, admin):
            r = c.get(url + '?team_id=' + str(team))
            self.assertEqual(r.status_code, 200, r.data)
            self.assertEqual(r.headers['Cache-Control'], 'private, no-store')
            self.assertTrue(r.json['transition'] and r.json['direct'])
        self.assertEqual(outside.get(url + '?team_id=' + str(team)).status_code, 403)
        self.assertEqual(boss.put(url, json=dict(items=[item])).status_code, 200)
        self.assertEqual(lead.put(url, json=dict(items=[item])).status_code, 200)
        self.assertEqual(
            lead.put(url, json=dict(items=[dict(item, profile_id='outside')])).status_code, 403
        )
        clock.return_value = datetime(2027, 1, 1, 4)
        self.assertFalse(lead.get(url).json['transition'])
        self.assertEqual(lead.put(url, json=dict(items=[item])).status_code, 409)
        next_day = dict(item, work_date_ve='2027-01-04')
        for value in ('duty', 'off'):
            if value == 'off':
                clock.return_value = datetime(2027, 1, 4, 3, 59, 59)  # Sunday, 23:59:59 VE
            self.assertEqual(
                lead.put(url, json=dict(items=[dict(next_day, status=value)])).status_code, 200
            )
        self.assertEqual(boss.get(url + '?week=2027-01-04').json['progress'][0]['filled'], 1)
        clock.return_value = datetime(2027, 1, 4, 4)
        self.assertEqual(lead.put(url, json=dict(items=[next_day])).status_code, 409)
        request = dict(items=[dict(next_day, status='duty')], reason='swap')
        for day in ('2027-01-03', '2027-01-11', '2027-02-01'):
            bad = dict(next_day, work_date_ve=day)
            self.assertEqual(lead.post(queue, json=dict(items=[bad], reason='swap')).status_code, 409)
        self.assertEqual(lead.get(url + '?week=2027-01-11').status_code, 200)
        self.assertEqual(boss.get(url).json['requests'], [])
        for reason in ('', 'x' * 501):
            self.assertEqual(lead.post(queue, json=dict(request, reason=reason)).status_code, 400)
        self.assertEqual(lead.post(queue, json=dict(request, items=[next_day])).status_code, 409)
        for action in ('cancel', 'reject', 'approve'):
            self.assertEqual(lead.post(queue, json=request).status_code, 200)
            self.assertEqual(lead.post(queue, json=request).status_code, 409)
            rid = queue + '/' + boss.get(url).json['requests'][0]['id']
            for c in (outside, lead):
                self.assertEqual(c.post(rid + '/review', json=dict(action='approve')).status_code, 403)
            if action == 'cancel':
                self.assertEqual(lead.post(rid + '/cancel').status_code, 200)
            else:
                self.assertEqual(
                    boss.post(rid + '/review', json=dict(action=action, review_note='OK')).status_code, 200
                )
            self.assertEqual(lead.post(rid + '/cancel').status_code, 409)
        self.assertEqual(boss.get(url).json['counts'][0], 1)
        self.assertEqual(lead.post(queue, json=dict(request, items=[next_day])).status_code, 200)
        self.assertEqual(
            boss.post(
                '/api/staff/roster/ve/resign', json=dict(revision=1, reason='QA', account_ids=[])
            ).status_code,
            200,
        )
        self.assertEqual(boss.get(url).json['requests'], [])
        with a.app.app_context():
            db = a.get_db()
            p = dict(id='new', team_id=team, confirmed_at='2027-01-04 03:59:59')
            self.assertEqual(schedule.effective_status(db, p, '2027-01-03'), 'duty')
            self.assertIsNone(schedule.effective_status(db, p, '2027-01-04'))
            self.assertIsNone(schedule.effective_status(db, p, '2027-01-02'))


class Attendance(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team = ids['boss']
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2026, 1, 6, 13, 29)))
        url = '/api/staff/schedule?team_id=' + str(team)
        boss, lead, admin = [client(a, ids[k]) for k in ('boss', 'lead', 'admin')]

        def read(c=boss, week=''):
            response = c.get(url + week)
            self.assertEqual(response.status_code, 200, response.data)
            data = response.json
            return data, {p['id']: p['days'] for p in data['people']}

        with a.app.app_context():
            db = a.get_db()
            for pid in ('ve', 'bo'):
                for day in ('05', '06', '07'):
                    db.execute("INSERT INTO staff_duty_schedules VALUES (?,?,?,'duty',?,CURRENT_TIMESTAMP)",
                               (team, pid, '2026-01-' + day, ids['lead']))
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-06 12:00:00' WHERE id='one'")
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-06 04:00:00',end_reason='no_checkin_unbind' WHERE id='two'")
            db.execute("UPDATE staff_bindings SET end_reason='schedule_off_unbind',ended_at='2026-01-06 05:00:00' WHERE id='three'")
            db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                VALUES ('moved','bo',?,1,?,'2026-01-06 12:00:00')""", (ids['one'], team))
            db.commit()
        data, days = read()
        self.assertFalse(data['monitored'])
        # 'two' ends exactly at VE midnight. Neither Tuesday release erases Monday.
        self.assertEqual(days['ve'][0], dict(state='worked', accounts=['one', 'two'], reason=''))
        self.assertEqual(days['bo'][0], dict(state='worked', accounts=['three'], reason=''))
        self.assertEqual(days['bo'][1], dict(state='worked', accounts=['one'], reason='', active_count=1, pending_bind=False))
        self.assertEqual(days['ve'][1], dict(state='absent', accounts=[], reason='unbound', active_count=0, pending_bind=False))
        self.assertEqual(days['bo'][2:], [None] * 5)
        self.assertEqual(data['absent_counts'], [0, 1, 0, 0, 0, 0, 0])

        def millis(hour):
            return int(datetime(2026, 1, 6, hour, tzinfo=timezone.utc).timestamp() * 1000)

        with a.app.app_context():
            db = a.get_db()
            db.execute("""UPDATE business_access SET settings='{"work_watch":true}' WHERE uid=?""", (team,))
            monday = millis(12) - 86400000
            db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')", (ids['three'], team, monday, monday))
            for hour in (4, 14):
                ms = millis(hour)
                db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')", (ids['one'], team, ms, ms))
            db.commit()
        self.assertEqual(read(lead)[1]['bo'][1]['active_count'], 0)
        self.assertEqual(read(lead)[1]['bo'][1]['accounts'], [])
        with a.app.app_context():
            db = a.get_db()
            for name in ('one','three'):
                for cap in a.access_policy.MEMBER_BUNDLE:
                    db.execute('INSERT INTO access_grants VALUES (?,?,?,?)',(ids['lead'],team,cap,str(ids[name])))
            db.commit()
        data, days = read(lead)
        self.assertTrue(data['monitored'])
        self.assertFalse(data['after_cutoff'])
        self.assertEqual(days['ve'][0]['reason'], 'no_checkin')
        self.assertEqual(days['bo'][0], dict(state='worked', accounts=['three'], reason=''))
        self.assertEqual(days['ve'][1], dict(state='worked', accounts=['one'], reason='', active_count=0, pending_bind=False))
        self.assertEqual(days['bo'][1], dict(state='bound', accounts=['one'], reason='', active_count=1, pending_bind=False))
        clock.return_value = datetime(2026, 1, 6, 13, 30)
        data, days = read(admin)
        self.assertTrue(data['after_cutoff'])
        self.assertEqual(days['bo'][1], dict(state='absent', accounts=['one'], reason='no_checkin', active_count=1, pending_bind=False))
        self.assertEqual(data['absent_counts'], [1, 1, 0, 0, 0, 0, 0])
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO work_watch VALUES (?,?,'break',?,?,'start')",
                       (ids['one'], team, millis(12), millis(12)))
            db.execute("UPDATE staff_profiles SET lead_id=NULL WHERE id='bo'")
            db.commit()
        self.assertEqual(read()[1]['bo'][1]['state'], 'worked')
        self.assertEqual(set(read(lead)[1]), {'ve'})
        self.assertEqual(client(a, ids['other']).get(url).status_code, 403)
        future, days = read(admin, '&week=next')
        self.assertEqual(future['absent_counts'], [0] * 7)
        self.assertEqual(days['bo'], [None] * 7)

        # Review on Wednesday, with one cross-day binding per employee.
        clock.return_value = datetime(2026, 1, 7, 14)
        unbound = dict(state='absent', accounts=[], reason='unbound')
        worked = dict(state='worked', accounts=['three'], reason='')
        with a.app.app_context():
            db = a.get_db()
            db.execute("DELETE FROM staff_bindings WHERE id IN ('moved','one')")
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-06 13:40:00' WHERE id='two'")
            db.execute("UPDATE business_access SET settings='{}' WHERE uid=?", (team,))
            db.commit()
        _, days = read()
        self.assertEqual(days['ve'][:2], [dict(state='worked', accounts=['two'], reason=''), unbound])
        self.assertEqual(days['bo'][:2], [worked, unbound])

        for reason, end, expected in (
            ('schedule_missing_unbind', '05:00:00', unbound),
            ('morning_unbind', '12:30:00', unbound),
            ('morning_unbind', '13:30:00', unbound),
            ('morning_unbind', '13:30:01', worked),
        ):
            with self.subTest(reason=reason, end=end):
                with a.app.app_context():
                    db = a.get_db()
                    db.execute("UPDATE staff_bindings SET end_reason=?,ended_at=? WHERE id='three'",
                               (reason, '2026-01-06 ' + end))
                    db.commit()
                self.assertEqual(read()[1]['bo'][:2], [worked, expected])
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-06 12:30:00' WHERE id='three'")
            db.execute('''UPDATE business_access SET settings='{"work_watch":true}' WHERE uid=?''', (team,))
            db.commit()
        self.assertEqual(read()[1]['bo'][:2], [worked, unbound])
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')",
                       (ids['three'], team, millis(12), millis(12)))
            db.commit()
        self.assertEqual(read()[1]['bo'][:2], [worked, worked])


class BindingOwnership(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team, account = ids['boss'], ids['one']
        lead = client(a, ids['lead'])
        first, second = 'a' * 32, 'b' * 32
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2027, 1, 1, 12, 50)))

        def post(action, profile, **extra):
            res = lead.post('/api/staff', json=dict(team=team, account=account, action=action,
                                                    profile=profile, **extra))
            self.assertEqual(res.status_code, 200, res.data)

        def binding(pid):
            people = lead.get('/api/staff').json['profiles']
            return next(p for p in people if p['id'] == pid)['bindings'][0]

        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE staff_bindings SET ended_at='2026-12-31' WHERE id='three'")
            db.execute("""UPDATE business_access SET settings='{"work_watch":true}' WHERE uid=?""", (team,))
            for cap in a.access_policy.MEMBER_BUNDLE:
                db.execute("INSERT INTO access_grants VALUES (?,?,?,?)", (ids['lead'], team, cap, str(account)))
            for pid in (first, second):
                db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                    VALUES (?,?,'QA',?,?,1,?,'2026-12-01')""", (pid, pid[:4], team, ids['lead'], team))
                db.execute("INSERT INTO staff_duty_schedules VALUES (?,?,'2027-01-01','duty',?,CURRENT_TIMESTAMP)",
                           (team, pid, ids['lead']))
            db.commit()

        post('bind', first)
        with a.app.app_context():
            db = a.get_db()
            ms = int(datetime(2027, 1, 1, 12, 51, tzinfo=timezone.utc).timestamp()) * 1000
            db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')", (account, team, ms, ms))
            db.commit()
        clock.return_value = datetime(2027, 1, 1, 12, 54)
        post('request', first, binding=binding(first)['id'])
        clock.return_value = datetime(2027, 1, 1, 12, 55)
        post('bind', second)
        current = binding(second)
        self.assertIs(current['checked_in'], False)
        self.assertIsNone(current['checkin_time_ve'])
        with a.app.app_context():
            db = a.get_db()
            logs = db.execute("SELECT * FROM staff_handover_log ORDER BY occurred_at").fetchall()
            self.assertEqual([(r['event_type'], r['checked_in']) for r in logs],
                             [('same_day_assign', 0), ('morning_unbind', 1), ('same_day_assign', 0)])
            cutoff = datetime(2027, 1, 1, 13, 30)
            alert, = handover.overdue_no_checkin(db, [team], cutoff)['items']
            self.assertEqual(alert['binding_id'], current['id'])
            self.assertIsNone(alert['late_checkin_ve'])
            late = datetime(2027, 1, 1, 13, 35)
            stamp = ms + 44 * 60000
            db.execute("INSERT INTO work_watch VALUES (?,?,'working',?,?,'')", (account, team, stamp, stamp))
            alert, = handover.overdue_no_checkin(db, [team], late)['items']
            self.assertEqual(alert['late_checkin_ve'], '09:35:00')
            db.rollback()  # Replay without the late check-in for the 09:40 sweep.
            self.assertEqual(schedule.enforce_daily(db, datetime(2027, 1, 1, 13, 40)), 1)
            row = db.execute("SELECT end_reason FROM staff_bindings WHERE id=?", (current['id'],)).fetchone()
            self.assertEqual(row['end_reason'], 'no_checkin_unbind')


class DisplayAccounts(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team = ids['boss']
        with a.app.app_context():
            db = a.get_db()
            db.execute("DELETE FROM staff_bindings")
            db.execute("""UPDATE business_access SET settings='{"work_watch":true}' WHERE uid=?""", (team,))
            db.execute("INSERT INTO staff_duty_schedules VALUES (?,'ve','2026-01-05','duty',?,CURRENT_TIMESTAMP)",
                       (team, team))
            now = datetime(2026, 1, 5, 18)
            ms = int(datetime(2026, 1, 5, 10, tzinfo=timezone.utc).timestamp()) * 1000

            def add(name, slot, hour):
                db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                    VALUES (?,'ve',?,?,?,?)""", (name, ids[name], slot, team, now.replace(hour=hour)))

            def check(names):
                data = schedule.matrix(db, team, None, schedule.calendar(now), now).json
                monday = next(p for p in data['people'] if p['id'] == 've')['days'][0]
                self.assertEqual(monday, dict(state='worked', accounts=names, reason='', active_count=len(names), pending_bind=False))

            db.commit()
            for old, new, slot in [('two', 'one', 1), ('one', 'two', 2)]:
                add(old, 1, 9)
                db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')", (ids[old], team, ms, ms))
                db.execute("UPDATE staff_bindings SET ended_at='2026-01-05 12:00:00' WHERE id=?", (old,))
                add(new, slot, 12)
                check([new])
                db.rollback()

            add('two', 1, 9)
            add('one', 2, 9)
            db.execute("INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')", (ids['one'], team, ms, ms))
            check(['two', 'one'])
            db.execute("UPDATE staff_bindings SET ended_at='2026-01-05 12:00:00' WHERE id='one'")
            add('three', 2, 12)
            check(['two', 'three'])


class SchedulingScope(base.PolicyTest):
    def check_policy(self, a):
        from staff import bindings
        ids = seed(a)
        team, uid = ids['boss'], ids['lead']
        lead, boss = client(a, uid), client(a, team)
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2027, 1, 5, 4)))
        url = '/api/staff/schedule'
        queue = url + '/requests'
        def apply(pid, day='2027-01-05', status='off', expected=200):
            item = dict(profile_id=pid, work_date_ve=day, status=status)
            res = lead.post(queue, json=dict(items=[item], reason='test'))
            self.assertEqual(res.status_code, expected, res.data)
        def pending():
            return {r['profile_id']:r['id'] for r in boss.get(url).json['requests']}
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO staff_duty_schedules VALUES (?,'bo','2027-01-05','duty',?,CURRENT_TIMESTAMP)", (team,uid))
            db.commit()
        apply('bo', '2027-01-04', expected=409)
        apply('bo')
        review = queue + '/' + pending()['bo'] + '/review'
        self.assertEqual(boss.post(review, json=dict(action='approve')).status_code, 409)
        self.assertEqual(boss.get(url).json['counts'][1], 1)
        clock.return_value = datetime(2027, 1, 6, 4)
        self.assertEqual(boss.post(review, json=dict(action='approve')).status_code, 409)
        self.assertEqual(boss.post(review, json=dict(action='reject')).status_code, 200)
        apply('bo', '2027-01-10')
        apply('ve', '2027-01-06')
        review = queue + '/' + pending()['ve'] + '/review'
        self.assertEqual(boss.post(review, json=dict(action='approve')).status_code, 200)
        apply('ve', '2027-01-07')
        self.assertEqual(boss.put('/api/staff/roster/ve',json=dict(revision=1,lead_id=None)).status_code,200)
        self.assertEqual(set(pending()), {'bo'})
        for i in (1, 2):
            pid = str(i)*32
            with a.app.app_context():
                db = a.get_db()
                db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                    VALUES (?,?,'QA',?,?,1,?,CURRENT_TIMESTAMP)""",(pid,'X-'+str(i),team,uid,team))
                db.commit()
            apply(pid, '2027-01-06')
            response = boss.post('/api/staff', json=dict(team=team, action='edit', profile=pid, revision=1,
                                 full_name='QA', lead_id=uid if i==1 else None, enabled=i==2))
            self.assertEqual(response.status_code,200,response.data)
            self.assertEqual(set(pending()), {'bo'})
        with a.app.app_context():
            db = a.get_db()
            bindings.remove_lead(db, uid, team)
            db.commit()
            rows = db.execute("SELECT * FROM staff_duty_change_requests WHERE status='canceled'").fetchall()
            self.assertEqual(len(rows),4)
            self.assertTrue(all(r['reviewed_by']==team and r['reviewed_at'] for r in rows))
        self.assertFalse(pending())


class Releases(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team = ids['boss']
        pid = 'a' * 32
        lead = client(a, ids['lead'])
        with a.app.app_context():
            db = a.get_db()
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at)
                VALUES (?,'X-001','QA',?,?,1,?,CURRENT_TIMESTAMP)""",
                (pid, team, ids['lead'], team),
            )
            for cap in a.access_policy.MEMBER_BUNDLE:
                db.execute(
                    "INSERT INTO access_grants VALUES (?,?,?,?)", (ids['lead'], team, cap, str(ids['one']))
                )
            db.execute("UPDATE staff_bindings SET ended_at=NULL WHERE id='two'")
            db.execute(
                """INSERT INTO staff_duty_schedules VALUES (?,'ve','2027-01-01','off',?,CURRENT_TIMESTAMP)""",
                (team, team),
            )
            db.execute(
                """INSERT INTO staff_requests(id,binding_id,requested_by,requested_at)
                   VALUES ('r','two',?,CURRENT_TIMESTAMP)""",
                (ids['lead'],),
            )
            db.commit()
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2027, 1, 1, 3, 59)))

        def bind():
            return lead.post(
                '/api/staff', json=dict(action='bind', team=team, profile=pid, account=ids['one'])
            )

        self.assertEqual(bind().status_code, 200)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(schedule.enforce_daily(db), 0)
            clock.return_value = datetime(2027, 1, 1, 4)
            if db.db_type == 'postgres':
                import psycopg2

                other = psycopg2.connect(a.app.config['DATABASE_URL'])
                try:
                    with other.cursor() as cur:
                        cur.execute('SELECT id FROM users WHERE id=%s FOR UPDATE', (team,))
                        self.assertEqual(schedule.enforce_daily(db), 0)
                finally:
                    other.close()
            db.execute("UPDATE users SET is_active=0 WHERE id=?", (ids['one'],))
            db.execute("UPDATE users SET deleted_at=CURRENT_TIMESTAMP WHERE id=?", (ids['two'],))
            db.commit()
            self.assertEqual([r['account_id'] for r in db.execute(
                schedule._BINDINGS, ('2027-01-01',)).fetchall()], [ids['three']])
            db.execute("UPDATE users SET is_active=1 WHERE id=?", (ids['one'],))
            db.execute("UPDATE users SET deleted_at=NULL WHERE id=?", (ids['two'],))
            db.commit()
            original = handover.rotate
            attempts = []
            def race(*args):
                if db.db_type == 'postgres':
                    for key, value in [('statement_timeout', '15s'), ('lock_timeout', '5s')]:
                        self.assertEqual(db.execute('SHOW ' + key).fetchone()[key], value)
                attempts.append(args[1][0]['id'])
                if len(attempts) == 1:
                    raise schedule.StaffError(409)
                return original(*args)
            with patch.object(handover, 'rotate', side_effect=race), self.assertLogs('staff.schedule'):
                self.assertEqual(schedule.enforce_daily(db), 2)
            self.assertEqual(db.execute("SELECT id FROM staff_bindings WHERE ended_at IS NULL").fetchone()['id'], attempts[0])
            self.assertEqual(schedule.enforce_daily(db), 1)
            self.assertEqual(schedule.enforce_daily(db), 0)
            self.assertEqual(
                db.execute("SELECT decision FROM staff_requests WHERE id='r'").fetchone()['decision'],
                'closed',
            )
            logs = db.execute(
                "SELECT * FROM staff_handover_log WHERE event_type='schedule_unbind'"
            ).fetchall()
            self.assertEqual({r['note'] for r in logs}, {'schedule_missing', 'schedule_off'})
            self.assertTrue(
                all(
                    r['actor_id'] is None and r['password_rotated'] == 1 and not r['checked_in']
                    for r in logs
                )
            )
            self.assertFalse(
                db.execute(
                    "SELECT id FROM users WHERE role='team_member' AND session_token IS NOT NULL"
                ).fetchall()
            )
            self.assertEqual(bind().status_code, 409)
            db.execute(
                "INSERT INTO staff_duty_schedules VALUES (?,?,'2027-01-01','off',?,CURRENT_TIMESTAMP)",
                (team, pid, team),
            )
            db.commit()
            self.assertEqual(bind().status_code, 409)
            db.execute("UPDATE staff_duty_schedules SET status='duty' WHERE profile_id=?", (pid,))
            db.commit()
            self.assertEqual(bind().status_code, 200)
            cutoff = datetime(2027, 1, 1, 13, 40)
            self.assertEqual(schedule.enforce_daily(db, cutoff), 0)
            db.execute("""UPDATE business_access SET settings='{"work_watch":true}' WHERE uid=?""", (team,))
            db.execute("UPDATE staff_bindings SET ended_at=NULL WHERE id='three'")
            db.execute(
                "INSERT INTO staff_duty_schedules VALUES (?,'bo','2027-01-01','duty',?,CURRENT_TIMESTAMP)",
                (team, team),
            )
            ms = int(cutoff.replace(tzinfo=timezone.utc).timestamp() * 1000)
            db.execute(
                "INSERT INTO work_activity_mark VALUES (?,?,?,?,'start','')", (ids['three'], team, ms, ms)
            )
            db.commit()
            self.assertEqual(handover.overdue_no_checkin(db, [team], cutoff)['count'], 2)
            db.execute("UPDATE staff_duty_schedules SET status='off' WHERE profile_id='bo'")
            self.assertEqual(handover.overdue_no_checkin(db, [team], cutoff)['count'], 1)
            db.rollback()
            self.assertEqual(schedule.enforce_daily(db, datetime(2027, 1, 1, 13, 39)), 0)
            before = db.execute("SELECT password_hash FROM users WHERE id=?", (ids['one'],)).fetchone()[
                'password_hash'
            ]
            self.assertEqual(schedule.enforce_daily(db, cutoff), 1)
            self.assertEqual(schedule.enforce_daily(db, cutoff), 0)
            after = db.execute("SELECT password_hash FROM users WHERE id=?", (ids['one'],)).fetchone()[
                'password_hash'
            ]
            self.assertNotEqual(before, after)
            log = db.execute(
                "SELECT * FROM staff_handover_log WHERE event_type='no_checkin_unbind'"
            ).fetchone()
            self.assertEqual((log['note'], log['actor_id'], log['checked_in']), ('auto_0940', None, 0))
            self.assertEqual(
                db.execute('SELECT id FROM staff_bindings WHERE ended_at IS NULL').fetchone()['id'], 'three'
            )


class Accounts(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team = ids['boss']
        with a.app.app_context():
            db = a.get_db()
            for name in ('three', 'one'):
                db.execute(
                    "INSERT INTO access_grants VALUES (?,?,'read_sms',?)",
                    (ids['lead'], team, str(ids[name])),
                )
            db.execute(
                "INSERT INTO access_grants VALUES (?,?,'training_account',?)", (team, team, str(ids['two']))
            )
            db.execute(
                """INSERT INTO staff_profiles(id,training_number,full_name,stage,enabled,recruiter_id,created_by,created_at)
                VALUES ('t','TR-0006','Secret','in_training',0,?,?,CURRENT_TIMESTAMP)""",
                (ids['lead'], team),
            )
            db.execute(
                """INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                 VALUES ('b','t',?,1,?,CURRENT_TIMESTAMP)""",
                (ids['two'], team),
            )
            db.commit()

        def users(c, q=''):
            return {u['username']: u for u in c.get('/api/users?search=' + q).json['users']}

        c = client(a, team)
        self.assertEqual(set(users(c, 'bo-001')), {'three'})
        self.assertEqual(set(users(c, 'LEAD')), {'three', 'one', 'lead'})
        self.assertEqual(users(c, 'TR-0006')['two']['bound_employee_training'], True)
        self.assertTrue(users(c)['two']['in_training_pool'])
        self.assertFalse(users(c)['lead']['bound_employee_number'])
        self.assertFalse(users(client(a, ids['other']), 'bo-001'))
        with a.app.app_context():
            db = a.get_db()
            from staff.attribution import current_numbers
            from access_policy import directory_owners
            many = list(range(10000,10800)) + [ids['three']]
            for lookup in (current_numbers, directory_owners):
                with patch.object(db, 'execute', wraps=db.execute) as execute:
                    self.assertIn((ids['three'],team), lookup(db,many))
                    self.assertEqual([len(c.args[1]) for c in execute.call_args_list], [400,400,1])
            db.execute("UPDATE staff_profiles SET team_id=? WHERE id='bo'", (ids['other'],))
            db.execute("UPDATE users SET is_active=0 WHERE id=?", (ids['lead'],))
            db.commit()
        self.assertFalse(users(c, 'bo-001'))
        self.assertFalse(users(c)['three']['bound_lead_name'])


class Upgrade(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("DELETE FROM module_migrations WHERE module='staff' AND version=7")
            db.execute('DROP TABLE staff_duty_schedules')
            db.execute('DROP TABLE staff_duty_change_requests')
            old = (
                schema.SCRIPT.read_text()
                .split('CREATE TABLE IF NOT EXISTS staff_handover_log (', 1)[1]
                .split(';', 1)[0]
            )
            db.execute('DROP TABLE staff_handover_log')
            db.execute('CREATE TABLE staff_handover_log (' + old.replace(",'schedule_unbind'", ''))
            db.execute("""INSERT INTO staff_handover_log
                (id,team_id,account_id,work_date_ve,event_type,note,occurred_at)
                SELECT 'log',id,id,'2026-12-31','morning_unbind','old',CURRENT_TIMESTAMP
                FROM users WHERE role='admin' LIMIT 1""")
            before = dict(db.execute('SELECT * FROM staff_handover_log').fetchone())
            db.commit()
            for _ in range(2):
                schema.init(db)
                db.commit()
                self.assertEqual(
                    [dict(r) for r in db.execute('SELECT * FROM staff_handover_log').fetchall()], [before]
                )
            self.assertEqual(
                db.execute("SELECT max(version) v FROM module_migrations WHERE module='staff'").fetchone()[
                    'v'
                ],
                11,
            )


class RequestExpiry(base.PolicyTest):
    def check_policy(self, a):
        from payroll.calc import ledger
        from staff import shift_api

        ids = seed(a)
        team, account = ids['boss'], ids['one']
        boss, lead = client(a, team), client(a, ids['lead'])
        pid, bid = 'a' * 32, 'b' * 32
        item = dict(profile=pid, binding=bid, account=account)
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2026, 1, 7, 19)))
        with a.app.app_context():
            db = a.get_db()
            for cap in a.access_policy.MEMBER_BUNDLE:
                db.execute("INSERT INTO access_grants VALUES (?,?,?,?)", (ids['lead'], team, cap, str(account)))
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,
                created_at,confirmed_at,country) VALUES (?,'X-001','QA',?,?,1,?,'2026-01-07','2026-01-07','ve')""",
                (pid, team, ids['lead'], team))
            db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                VALUES (?,?,?,1,?,'2026-01-07 10:00:00')""", (bid, pid, account, team))
            db.commit()

        def submit(actor, action, status=200, **extra):
            body = dict(item, team=team, action=action, **extra)
            if action == 'approve':
                body['ruling'] = 'none'
            response = actor.post('/api/staff', json=body)
            self.assertEqual(response.status_code, status)
            return response.json

        def pending():
            result = boss.get('/api/staff')
            self.assertEqual(result.status_code, 200)
            return next(b['pending'] for p in result.json['profiles'] for b in p['bindings'] if b['id'] == bid)

        def snapshot(db):
            day = '2026-01-07'
            pay, _ = ledger(db, team, dict(date_from=day, date_to=day), as_of=day)
            self.assertTrue(any(e['entry']['profile_id'] == pid and e['items'][0]['bound'] for e in pay))
            attendance = schedule.attendance(db, team, None, [day], clock.return_value, False)
            self.assertIn((pid, 0), attendance[1])
            binding = db.execute("""SELECT b.ended_at,u.password_hash,u.session_token FROM staff_bindings b
                JOIN users u ON u.id=b.account_id WHERE b.id=?""", (bid,)).fetchone()
            self.assertIsNone(binding['ended_at'])
            counts = [db.execute(f'SELECT COUNT(*) AS n FROM {table}').fetchone()['n']
                      for table in ('staff_handover_log', 'payroll_unbind_rulings')]
            return pay, attendance, dict(binding), counts

        def closed(db, rid):
            row = db.execute("SELECT decision,decided_by,decided_at FROM staff_requests WHERE id=?", (rid,)).fetchone()
            self.assertEqual((row['decision'], row['decided_by']), ('closed', None))
            self.assertEqual(datetime.fromisoformat(str(row['decided_at'])), clock.return_value)

        self.assertTrue(submit(lead, 'request')['requested'])
        rid = pending()
        self.assertTrue(rid)
        clock.return_value = datetime(2026, 1, 8, 5, 59, 59)
        with a.app.app_context():
            db = a.get_db()
            handover.scan_expired_requests(db)
            before = snapshot(db)
        self.assertEqual(pending(), rid)
        # Simulate a lock wait completing exactly at 02:00 after reading the old pending ID.
        validate = shift_api.validate

        def cross_boundary(*args):
            rows = validate(*args)
            if len(args) == 6:
                clock.return_value = datetime(2026, 1, 8, 6)
            return rows

        with patch.object(shift_api, 'validate', cross_boundary):
            submit(boss, 'reject', 409, pending=rid)
        self.assertEqual(handover.request_cutoff(clock.return_value), datetime(2026, 1, 8, 6))
        # The stale page must fail even before a scanner has visited this row.
        for action in ('approve', 'reject'):
            submit(boss, action, 409, pending=rid)
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(handover.expire_unbind_requests(db, team=ids['other']), 0)
            if db.db_type == 'postgres':
                db.execute("SELECT id FROM staff_requests WHERE id=? FOR UPDATE", (rid,)).fetchone()
                with a.app.app_context():
                    other = a.get_db()
                    other.execute("SET LOCAL lock_timeout='250ms'")
                    self.assertEqual(handover.expire_unbind_requests(other), 0)
                    self.assertIsNone(pending())
                db.rollback()
            handover.scan_expired_requests(db)
            closed(db, rid)
            self.assertEqual(handover.expire_unbind_requests(db), 0)
            self.assertEqual(snapshot(db), before)
        self.assertIsNone(pending())

        # Directory fallback commits expiry without a worker tick.
        clock.return_value = datetime(2026, 1, 8, 14)
        self.assertTrue(submit(lead, 'request')['requested'])
        rid = pending()
        clock.return_value = datetime(2026, 1, 9, 6)
        self.assertIsNone(pending())
        with a.app.app_context():
            closed(a.get_db(), rid)

        # No intermediate directory read on either write path.
        for day in (9, 10):
            clock.return_value = datetime(2026, 1, day, 14)
            self.assertTrue(submit(lead, 'request')['requested'])
            if day == 10:
                with a.app.app_context():
                    closed(a.get_db(), rid)
            rid = pending()
            self.assertTrue(rid)
        clock.return_value = datetime(2026, 1, 11, 12, 30)
        self.assertFalse(submit(lead, 'release')['requested'])
        with a.app.app_context():
            closed(a.get_db(), rid)


class AdminSchedule(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a)
        team, pid = ids['boss'], 'a' * 32
        lead, boss, admin = (client(a, ids[k]) for k in ('lead', 'boss', 'admin'))
        url = '/api/staff/schedule'
        clock = self.enterContext(patch('staff.handover.clock', return_value=datetime(2027, 1, 5, 12)))
        with a.app.app_context():
            db = a.get_db()
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,lead_id,enabled,created_by,created_at,country)
                VALUES (?,'TEST','Amy',?,?,1,?,'2026-01-01','ve')""", (pid,team,ids['lead'],team))
            db.commit()
            if db.db_type == 'sqlite':
                db.execute('PRAGMA foreign_keys=ON')
                for table in ('staff_duty_schedules','staff_duty_change_requests'):
                    ddl = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()['sql']
                    db.execute('DROP TABLE ' + table)
                    db.execute(ddl.replace(",'absent'", ''))
                db.execute("DELETE FROM module_migrations WHERE module='staff' AND version=11")
                db.execute("INSERT INTO staff_duty_schedules VALUES (?,?,'2027-01-03','off',?,CURRENT_TIMESTAMP)",
                           (team,pid,team))
                for _ in range(2):
                    schema.init(db)
                    self.assertEqual(db.conn.execute('PRAGMA foreign_keys').fetchone()[0],1)
                    self.assertEqual(db.execute("SELECT status FROM staff_duty_schedules").fetchone()['status'],'off')
                db.commit()

        def save(c, status, code=200, day='2027-01-05'):
            item = dict(profile_id=pid, work_date_ve=day, status=status)
            r = c.put(url, json=dict(team_id=team,items=[item]))
            self.assertEqual(r.status_code, code, r.data)

        def bind(c, account, code):
            r = c.post('/api/staff', json=dict(team=team,profile=pid,action='bind',account=ids[account]))
            self.assertEqual(r.status_code, code, r.data)

        save(admin,'duty',409,'2027-01-04')
        save(admin,'absent')
        bind(boss,'one',409)
        req = dict(profile_id=pid, work_date_ve='2027-01-05', status='off')
        self.assertEqual(lead.post(url+'/requests',json=dict(items=[req],reason='swap')).status_code,200)
        save(boss,'duty')
        bind(admin,'one',200)
        with a.app.app_context():
            db = a.get_db()
            for name in ('one', 'two'):
                for cap in a.access_policy.MEMBER_BUNDLE:
                    db.execute('INSERT INTO access_grants VALUES (?,?,?,?)',(ids['lead'],team,cap,str(ids[name])))
            db.commit()

        def today():
            people = lead.get(url+'?team_id='+str(team)).json['people']
            return next(p for p in people if p['id']==pid)['days'][1]

        self.assertEqual(today()['active_count'], 1)
        self.assertFalse(today()['pending_bind'])
        for name, code in [('three',403), ('two',200)]:
            r = lead.post('/api/staff', json=dict(team=team,profile=pid,action='request_bind',account=ids[name]))
            self.assertEqual(r.status_code, code, r.data)
        self.assertTrue(today()['pending_bind'])
        clock.return_value = datetime(2027,1,5,12,11)
        self.assertFalse(today()['pending_bind'])
        bind(boss,'two',200)
        bind(boss,'three',409)
        for value in ('off','absent'):
            save(boss,value,409)
        save(admin,'absent',day='2027-01-06')
        clock.return_value = datetime(2027,1,5,15)
        with a.app.app_context():
            db = a.get_db()
            bid = db.execute("SELECT id FROM staff_bindings WHERE profile_id=? AND slot=1",(pid,)).fetchone()['id']
        release = dict(action='release',team=team,profile=pid,account=ids['one'],binding=bid,ruling='half')
        for amount, code in ((1,400),(0,200)):
            r = boss.post('/api/staff',json=dict(release,custom_base_micros=amount))
            self.assertEqual(r.status_code,code,r.data)
        with a.app.app_context():
            db = a.get_db()
            row = db.execute("SELECT * FROM staff_duty_change_requests WHERE profile_id=?", (pid,)).fetchone()
            self.assertEqual((row['status'],row['reviewed_by']),('canceled',team))
            clock.return_value = datetime(2027,1,6,4)
            schedule.enforce_daily(db,clock.return_value)
            rows = db.execute('SELECT end_reason FROM staff_bindings WHERE profile_id=?',(pid,)).fetchall()
            self.assertEqual(sum(r['end_reason']=='schedule_absent_unbind' for r in rows),1)
            self.assertEqual(db.execute("SELECT custom_base_micros FROM payroll_unbind_rulings WHERE profile_id=?",
                                        (pid,)).fetchone()['custom_base_micros'],0)
