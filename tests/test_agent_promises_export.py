"""Count-only agent exports on both disposable databases."""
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
                VALUES ('binding','=QA','TR-0001','Sensitive Name',?,1,?,CURRENT_TIMESTAMP,?)""", (team, team, lead))
            db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                VALUES ('binding','binding',?,1,?,CURRENT_TIMESTAMP)""", (z, team))

            for uid, phone, due in [(z, '1234567890', '2026-12-12 21:00:00'),
                                    (z, '2234567890', '2026-12-15 19:00:00'),
                                    (z, '3234567890', '2026-12-16 01:00:00'),
                                    (z, '4234567890', None),
                                    (alpha, '5234567890', '2026-12-15 20:00:00'),
                                    (pool, '6234567890', '2026-12-01 10:00:00')]:
                db.execute("""INSERT INTO contacts(name,phone,email,created_by,next_follow_up_at,follow_up_note)
                    VALUES ('Private Client',?,?,?,?,'Private Note')""",
                    (phone, 'Private@example.org' if uid == alpha else '', uid, due))
            for uid, phone in ((alpha, '1234567890'), (z, '+522234567890')):
                db.execute("""INSERT INTO sms_records(created_by,phone,content,status,created_at,retry_history)
                    VALUES (?,?,'x','sent','2026-12-15 23:00:00','[]')""", (uid, phone))
            db.execute("""INSERT INTO email_records(recipient_email,status,created_by,created_at)
                VALUES ('private@example.org','sent',?,'2026-12-16 01:30:00')""", (alpha,))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
            db.execute("""UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                        voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx'""")
            src = a.infinity_archive.source(a._real_infin8linx_rows()[0])
            db.execute("""INSERT INTO infinity_progress VALUES
                (?,'mx','2026-12-15 04:00:00','2026-12-16 01:00:00')""", (src,))
            # An archived call can set the latest touch even for a contact without a promise.
            for tag, phone, stamp, binding in (
                ('valid', '524234567890', '00:30:00', 'matched'),
                ('gap', '521234567890', '01:01:00', 'matched'),
                ('unknown', '521234567890', '00:45:00', 'unknown'),
            ):
                db.execute("""INSERT INTO infinity_cdr VALUES
                    (?,?,'mx',?,'700',0,0,?,?,?,'employee',?,'team')""",
                    (src, tag, '2026-12-16 ' + stamp, json.dumps({'destnumber': phone}), binding, z, team))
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
        book = get(lead, z, alpha, z)
        self.assertEqual(book.sheetnames, ['Promesas', 'Info'])
        sheet = book['Promesas']
        self.assertEqual(sheet.freeze_panes, 'B2')
        self.assertEqual(sheet.auto_filter.ref, 'A1:K3')
        self.assertEqual(sheet['I2'].number_format, '0.00')
        self.assertEqual(list(sheet.values), [
            ('Cuenta', 'Empleado vinculado', 'Contactos', 'Promesas', 'Vencidas', 'Cumplidas',
             'Próximas', 'Sin promesa', 'Vencidas (%)', 'Máx. atraso (días)', 'Últ. contacto VE'),
            ('zulu', '=QA', 4, 3, 1, 1, 1, 1, 33.33, 3, '2026-12-15 20:30:00'),
            ('alpha', None, 1, 1, 0, 1, 0, 0, 0, 0, '2026-12-15 21:30:00'),
            ('Total', None, 5, 4, 1, 2, 1, 1, 25, 3, '2026-12-15 21:30:00')])
        self.assertEqual(list(book['Info'].values), [
            ('Generado VE', '2026-12-15 22:00:00'),
            ('Alcance', 'Solo conteo de promesas, sin datos de clientes'), ('Cuentas', 2)])
        for page in book:
            for row in page:
                for cell in row:
                    if isinstance(cell.value, str):
                        self.assertEqual(cell.data_type, 's')
                        self.assertNotRegex(cell.value, r'(?i)private|sensitive|@|\d{10}')
        self.assertEqual([r[0] for r in get(lead)['Promesas'].values], ['Cuenta', 'alpha', 'zulu', 'Total'])
        self.assertEqual([r[0] for r in get(lead, z)['Promesas'].values], ['Cuenta', 'zulu', 'Total'])
        self.assertEqual(list(get(trainer, pool)['Promesas'].values)[1],
                         ('pool', None, 1, 1, 1, 0, 0, 0, 100, 14, None))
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
