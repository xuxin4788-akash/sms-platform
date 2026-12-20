"""Count complete admin requests, including access checks and cold cache writes."""
from io import BytesIO
from unittest.mock import patch

from openpyxl import load_workbook
import test_access_policy as base


class TeamScale(base.PolicyTest):
    def check_policy(self, a):
        client = a.app.test_client()
        with a.app.app_context():
            db = a.get_db()
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            db.execute("UPDATE users SET session_token='scale' WHERE id=?", (admin,))
            with client.session_transaction() as session:
                session.update(user_id=admin, session_token='scale')
            db.execute("""INSERT INTO sms_records(phone,content,status,billed_segments,created_at)
                          VALUES ('123','pool','sent',1,'2026-04-01 04:00:00')""")
            a.set_sms_unit_price(0.25, db)
            db.commit()

        def add_teams(start, stop):
            with a.app.app_context():
                db = a.get_db()
                for i in range(start, stop):
                    name = f'scale{i}'
                    db.execute("""INSERT INTO users(username,password_hash,role,country)
                                  VALUES (?,'stub','team_admin','mx')""", (name,))
                    owner = db.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()['id']
                    db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,deleted_at)
                                  VALUES (?,'stub','team_member','mx',?,CURRENT_TIMESTAMP)""", (name+'old',owner))
                    member = db.execute("SELECT id FROM users WHERE username=?", (name+'old',)).fetchone()['id']
                    for uid, status, stamp in (
                        (owner,'sent','2026-04-01 04:00:00'),
                        (member,'failed','2026-04-02 03:59:59'),
                        (member,'pending','2026-04-02 04:00:00'),
                    ):
                        db.execute("""INSERT INTO sms_records(created_by,phone,content,status,
                                      billed_segments,created_at) VALUES (?,'123','x',?,2,?)""", (uid,status,stamp))
                    db.execute("""INSERT INTO email_records(created_by,recipient_email,status,billed_micros,created_at)
                                  VALUES (?,'test@example.invalid','sent',12500,'2026-04-01 04:00:00')""", (member,))
                db.commit()

        def measure():
            counts = {}
            responses = {}
            original = a.DBWrapper.execute
            for path in ('team-stats', 'export-teams', 'unified-stats'):
                with patch.object(a.DBWrapper, 'execute', autospec=True, side_effect=original) as calls:
                    r = client.get('/api/admin/'+path+'?refresh=1&date_from=2026-04-01&date_to=2026-04-01')
                    self.assertEqual(r.status_code, 200)
                    counts[path] = calls.call_count
                    responses[path] = r
            print('SQL', db.db_type, counts)
            row = next(t for t in responses['team-stats'].json['teams'] if t['username']=='scale0')
            self.assertEqual([row[k] for k in ('total_sms','sent_sms','failed_sms','pending_sms','member_count')],
                             [3,1,1,1,0])
            self.assertEqual(len(row['daily_chart']), 30)
            page = next(t for t in responses['unified-stats'].json['all_teams_list']
                        if t['admin_username']=='scale0')
            book = load_workbook(BytesIO(responses['export-teams'].data))
            self.assertEqual(book.sheetnames, ['Equipos','Sin asignar'])
            self.assertEqual(book['Sin asignar']['H2'].value, 0.25)
            self.assertEqual(sum(row[7] for sheet in book for row in list(sheet.values)[1:]),
                             responses['unified-stats'].json['all_teams']['total_cost'])
            excel = next(r for r in book.active.values if r[1]=='scale0')
            self.assertEqual(excel, ('scale0','scale0',1,2,4,1,1,1,page['today'],'50.0%',
                                     0.5,0.5,0.25,1,0.0125,0.0125))
            self.assertEqual(excel[10:], tuple(page[k] for k in (
                'sent_cost','failed_cost','unit_price','email_sent','email_cost','email_unit_price')))
            return counts

        add_teams(0, 1)
        small = measure()
        add_teams(1, 12)
        self.assertEqual(small, measure())
