"""Historical email billing with real queries and no network delivery."""
from io import BytesIO
from unittest.mock import patch

from openpyxl import load_workbook
import test_access_policy as base


class MailBilling(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='test' WHERE role='admin'")
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            # Recreate the pre-upgrade schema in the disposable test DB.
            db.execute("DROP TABLE mail_billing_baseline")
            db.execute("ALTER TABLE email_records DROP COLUMN billed_micros")
            db.execute("INSERT INTO email_config(is_active,unit_price) VALUES(FALSE,0.0123)")
            for status in ('sent','failed','suppressed','simulated'):
                db.execute("INSERT INTO email_records(recipient_email,status,created_by) VALUES('old@example.com',?,?)",
                           (status,uid))
            db.commit()
            def history():
                return [dict(r) for r in db.execute('SELECT * FROM email_records ORDER BY id').fetchall()]
            old = history()
            a._init_mail_billing(db)
            self.assertEqual(history(), [dict(r,billed_micros=None) for r in old])
            self.assertFalse(a.get_email_config()['is_active'])
            self.assertEqual(a._mail_baseline(db),12300)

        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=uid, role='admin', session_token='test')
        url = '/api/config/email'
        def price(n):
            self.assertEqual(client.post(url+'/pricing',json={'unit_price':n}).status_code,200)
        price(0)
        self.assertFalse(client.get(url).json['is_active'])
        self.assertEqual(client.get('/api/email/statistics').json['cost'],0.0123)
        cfg = dict(host='smtp.invalid',username='test',password='secret',from_email='test@example.com')
        with patch('smtplib.SMTP') as transport, patch.object(a,'EMAIL_WORKERS',1):
            self.assertEqual(client.post(url,json=dict(cfg,is_active=True)).status_code,200)
            for unit in (0,0.0200):
                with a.app.app_context():
                    db = a.get_db()
                    db.execute("""INSERT INTO email_records(recipient_email,subject,body,status,created_by)
                                 VALUES('new@example.com','test','test','pending',?)""",(uid,))
                    db.commit()
                price(unit)
                with a.app.app_context():
                    self.assertEqual(a._process_email_queue_once(),1)
            self.assertEqual(transport.return_value.send_message.call_count,2)
        self.assertEqual(client.post(url,json=dict(cfg,is_active=False)).status_code,200)
        price(0.99)
        with a.app.app_context():
            db = a.get_db()
            a._init_mail_billing(db)
            self.assertEqual(a._mail_baseline(db),12300)
            self.assertFalse(a.get_email_config()['is_active'])
            self.assertEqual([r['billed_micros'] for r in history()], [None]*4+[0,20000])
        self.assertEqual(client.get('/api/email/statistics').json['cost'],0.0323)
        result = client.get('/api/admin/settlement').json
        self.assertEqual(result['review']['legacy_mail_sent'],1)
        self.assertEqual(result['summary']['mail_cost'],0.03)
        teams = client.get('/api/admin/unified-stats').json['all_teams_list']
        self.assertEqual(sum(t['email_cost'] for t in teams),0.0323)
        report = client.get('/api/admin/export-teams')
        self.assertEqual(report.status_code,200)
        sheet = load_workbook(BytesIO(report.data)).active
        self.assertEqual(sum(row[14] for row in sheet.iter_rows(min_row=2,values_only=True)),0.0323)
