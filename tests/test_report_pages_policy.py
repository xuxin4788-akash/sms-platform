"""Pagination invariants for retries, mixed events and the manual PostgreSQL indexes."""
import csv
import io
import json
from pathlib import Path
import shutil
import subprocess

import test_access_policy as base


class ReportPages(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='report' WHERE role='admin'")
            admin = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            stamp = '2026-11-01 04:00:00'
            history = json.dumps([
                dict(api_code=0, sent_at=stamp),
                dict(api_code=31, submitted_at=stamp, api_msg='old'),
                dict(api_code=32, sent_at=stamp, api_msg='later'),
                dict(api_code=33, submitted_at='2026-11-01 03:59:59')])
            db.execute("""INSERT INTO sms_records(created_by,phone,content,created_at,sent_at,submitted_at,
                       status,api_code,api_msg,billed_segments,retry_history)
                       VALUES (?,'123','match','2026-10-31 04:00:00','2026-10-31 05:00:00',?,
                               'delivered',1,'current',3,?)""", (admin,stamp,history))
            db.execute("""INSERT INTO email_records(created_by,recipient_email,subject,status,created_at,sent_at)
                       VALUES (?,'x@example.org','match','sent','2026-10-31 04:00:00',?)""", (admin,stamp))
            for _ in range(2):
                db.execute("""INSERT INTO email_replies(sender_email,original_record_id)
                              SELECT 'reply@example.org',id FROM email_records WHERE subject='match'""")
            db.commit()
            if db.db_type == 'postgres' and shutil.which('psql'):
                # Use only this test's isolated schema, including for the pause guard.
                schema = db.execute('SELECT current_schema() AS s').fetchone()['s']
                self.assertRegex(schema, '^policy_[a-f0-9]+$')
                db.execute("DELETE FROM email_config")
                db.execute("INSERT INTO email_config(provider,is_active) VALUES ('ses',FALSE)")
                db.commit()
                script = Path('deploy/report-indexes.sql').read_text().replace(
                    'SET search_path = public,', 'SET search_path = ' + schema + ',')
                for _ in range(2):
                    result = subprocess.run(['psql','-X',a.app.config['DATABASE_URL']],
                                            input=script, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr.count(' OK'), 3)

        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=admin, session_token='report')
        args = dict(date_from='2026-11-01', date_to='2026-11-01', search='match', per_page=1)

        def pages(path, field, count):
            rows = []
            for page in range(1, count+2):
                data = client.get(path, query_string=dict(args,page=page)).get_json()
                self.assertEqual(data['total'], count)
                self.assertEqual(len(data[field]), int(page <= count))
                rows.extend(data[field])
            return rows

        def download(path, count):
            response = client.get(path, query_string=dict(args,export=1,page=99))
            self.assertEqual(response.headers['X-Total-Rows'], str(count))
            return list(csv.DictReader(io.StringIO(response.data.decode('utf-8-sig'))))

        rows = pages('/api/sms/records', 'records', 3)
        self.assertEqual([r['retry_index'] for r in rows], [3,2,0])
        self.assertEqual([r['billed_segments'] for r in rows], [3,3,3])
        self.assertTrue(all('report_total' not in r for r in rows))
        def seek(page, hint):
            result = client.get('/api/sms/records', query_string=dict(args,page=page,sms_cursor=hint))
            self.assertEqual(result.status_code, 200)
            return result.get_json()

        rid = rows[0]['id']
        for page, hint in [(2, f'after:{rid}:3'), (2, f'before:{rid}:0'),
                           (1, f'before:{rid}:2'), (3, f'after:{rid}:2'),
                           (2, f'after:{rid}:0'), (2, 'before:9999999999:0'), (2, 'invalid')]:
            data = seek(page, hint)
            self.assertEqual(data['total'], 3)
            self.assertEqual(data['records'], [rows[page-1]])
        self.assertEqual(seek(4, f'after:{rid}:0')['records'], [])
        exported = download('/api/sms/records/export', 3)
        self.assertEqual([r['Respuesta API'] for r in exported], ['later','old','current'])
        mixed = pages('/api/activity', 'rows', 4)
        self.assertEqual([r.get('retry_index') for r in mixed], [3,2,0,None])
        self.assertEqual(mixed[-1]['reply_count'], 2)
        self.assertEqual([r['Con respuesta'] for r in download('/api/activity',4)],['','','','SI'])
        args.update(status='failed')
        pages('/api/sms/records','records',2)
        args.update(search='nonexistent')
        self.assertEqual(download('/api/sms/records/export',0), [])
        self.assertEqual(download('/api/activity',0), [])
