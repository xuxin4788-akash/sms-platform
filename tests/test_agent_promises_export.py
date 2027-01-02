"""Current promise agent exports on both disposable databases."""
import io
import json
from datetime import datetime, timezone
from unittest.mock import patch

from openpyxl import load_workbook

import test_access_policy as base
from account_grants import MEMBER_BUNDLE


class PromiseExport(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()

            def add(name, role='team_member', team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,country,
                    team_creator_id,session_token) VALUES (?,'!',?,'mx',?,'test')""",
                    (name, role, team)).lastrowid

            team, other = add('blue', 'team_admin'), add('green', 'team_admin')
            admin = add('root-test', 'admin')
            lead, peer, reader = [add(name, 'data_agent', team) for name in ('lead', 'peer', 'reader')]
            trainer = add('coach', 'trainer', team)
            z, alpha, pool, outside, restricted = [add(name, team=team)
                                                   for name in ('zulu', 'alpha', 'pool', 'outside', 'restricted')]
            foreign = add('foreign', team=other)
            settings = dict(staff_onboarding=True, data=True, manage=True, export=True)
            db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                       (team, team, json.dumps(settings)))

            def grant(user, cap, resource=''):
                db.execute('INSERT INTO access_grants VALUES (?,?,?,?)', (user, team, cap, str(resource)))

            for user in (trainer, lead, peer):
                grant(user, 'group_lead')
            grant(team, 'training_account', pool)
            grant(trainer, 'read_export')
            for user, mid in ((lead, z), (lead, alpha), (lead, restricted), (reader, z), (peer, outside)):
                for cap in MEMBER_BUNDLE:
                    grant(user, cap, mid)
                if mid != restricted:
                    grant(user, 'read_export', mid)
            db.execute("""INSERT INTO staff_profiles
                (id,number,training_number,full_name,team_id,enabled,created_by,created_at,recruiter_id)
                VALUES ('binding','=cmd','TR-0001','Sensitive Name',?,1,?,CURRENT_TIMESTAMP,?)""", (team, team, lead))
            db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                VALUES ('binding','binding',?,1,?,CURRENT_TIMESTAMP)""", (z, team))

            for uid, phone, due in [(z, '1234567890', '2026-12-16 01:00:00.123456'),
                                    (z, '2234567890', '2026-12-15 19:00:00'),
                                    (z, '3234567890', '2026-12-12 21:00:00'),
                                    (z, '4234567890', None),
                                    (alpha, '5234567890', None),
                                    (pool, '6234567890', '2026-12-01 10:00:00')]:
                db.execute("""INSERT INTO contacts(name,phone,email,created_by,next_follow_up_at,follow_up_note)
                    VALUES ('Private Client',?,?,?,?,'Private Note')""",
                    (phone, 'Private@example.org' if uid == alpha else '', uid, due))
            db.execute("UPDATE contacts SET remark='Promesa de pago' WHERE created_by=?", (alpha,))
            if db.db_type != 'postgres':
                db.execute("UPDATE contacts SET next_follow_up_at=? WHERE created_by=?", (' \t\n　', alpha))
                db.execute("UPDATE contacts SET next_follow_up_at=? WHERE created_by=?", (' 2026-12-01T10:00 ', pool))
            from reports.promises import list_member_promises, count_member_promises
            ids = [alpha, *range(-400, 0), z, alpha]
            counts = count_member_promises(db, ids)
            self.assertEqual(counts, {k: len(v) for k, v in list_member_promises(db, ids).items()})
            self.assertEqual((counts[alpha], counts[z]), (0, 3))
            db.commit()

        def get(uid, *members, export=True, status=200):
            client = a.app.test_client()
            with client.session_transaction() as session:
                session.update(user_id=uid, session_token='test')
            args = dict(kind='promises', day='2020-01-01', end='2020-01-02', member=list(members))
            if export:
                args['export'] = '1'
            response = client.get('/api/agent/report', query_string=args)
            self.assertEqual(response.status_code, status, (uid, members, response.get_json(silent=True)))
            if status == 200:
                self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
                self.assertIn('promesas-2026-12-15.xlsx', response.headers['Content-Disposition'])
                return load_workbook(io.BytesIO(response.data))

        clock = self.enterContext(patch('access_policy.datetime', wraps=datetime))
        clock.now.return_value = datetime(2026, 12, 16, 2, tzinfo=timezone.utc)
        sync = self.enterContext(patch('infinity_archive.sync'))
        touches = self.enterContext(patch('reports.promises.quality_touches', side_effect=AssertionError))
        book = get(lead, z, alpha, z)
        self.assertEqual(book.sheetnames, ['Promesas'])
        sheet = book.active
        self.assertEqual(sheet.freeze_panes, 'B2')
        self.assertEqual(sheet.auto_filter.ref, 'A1:D5')
        self.assertEqual(list(sheet.values), [
            ('Cuenta', 'Empleado vinculado', 'Promesas', 'Fecha de promesa VE'),
            ('zulu', '=cmd', 3, '2026-12-12 21:00:00'),
            ('zulu', '=cmd', 3, '2026-12-15 19:00:00'),
            ('zulu', '=cmd', 3, '2026-12-16 01:00:00'),
            ('alpha', None, 0, None),
            ('Total', None, 3, None)])
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str):
                    self.assertEqual(cell.data_type, 's')
                    self.assertNotRegex(cell.value, r'(?i)private|sensitive|@|\d{10}|Promesa de pago')
        self.assertEqual([r[0] for r in get(lead).active.values], ['Cuenta', 'alpha', 'zulu', 'zulu', 'zulu', 'Total'])
        self.assertEqual(list(get(lead, alpha).active.values)[-1], ('Total', None, 0, None))
        self.assertEqual(list(get(trainer, pool).active.values)[1], ('pool', None, 1, '2026-12-01 10:00:00'))
        touches.assert_not_called()
        sync.assert_not_called()
        get(lead, export=False, status=400)
        for bad in ('', '0', '-1', '1.5', 'all'):
            get(lead, z, bad, status=400)
        for uid in (reader, admin, team, z, trainer):
            get(uid, z, status=403)
        for mid in (outside, foreign, restricted, pool):
            get(lead, z, mid, status=403)

        def change(sql, *args):
            with a.app.app_context():
                db = a.get_db()
                db.execute(sql, args)
                db.commit()

        change("DELETE FROM access_grants WHERE subject_id=? AND capability='read_export'", trainer)
        get(trainer, pool, status=403)
        change("INSERT INTO access_grants VALUES (?,?,'read_export','')", trainer, team)
        change('UPDATE business_access SET settings=? WHERE uid=?',
               json.dumps(dict(settings, staff_onboarding=False)), team)
        get(trainer, pool, status=403)
        change('UPDATE business_access SET settings=? WHERE uid=?', json.dumps(dict(settings, export=False)), team)
        get(lead, z, status=403)
