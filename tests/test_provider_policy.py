"""Exercise credential writes without sending or calling a provider."""
import os
from unittest.mock import patch
from pathlib import Path

import test_access_policy as base


class ProviderConfig(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET session_token='admin-session' WHERE role='admin'")
            uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()['id']
            sid = db.execute("SELECT id FROM sms_api_configs LIMIT 1").fetchone()['id']
            vid = db.execute("SELECT id FROM voice_configs LIMIT 1").fetchone()['id']
            db.execute("UPDATE sms_api_configs SET api_pwd='legacy' WHERE id=?", (sid,))
            db.execute("UPDATE voice_configs SET voice_accesskey='legacy',voice_token='old' WHERE id=?", (vid,))
            # Simulate an installation with additional mail fields.
            for field in ('smtp_password', 'imap_password'):
                db.execute(f'ALTER TABLE email_config ADD COLUMN {field} VARCHAR(255)')
            db.commit()
            if db.db_type == 'postgres':
                sql = (Path(a.__file__).parent/'deploy/provider-secrets.sql').read_text()
                for _ in range(2):
                    db.executescript(sql)
                    db.commit()
                row = db.execute("""SELECT data_type FROM information_schema.columns
                    WHERE table_schema=current_schema() AND table_name='email_config'
                    AND column_name='imap_password'""").fetchone()
                self.assertEqual(row['data_type'], 'text')
        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=uid, session_token='admin-session')
        sms = '/api/config/sms/'+str(sid)
        with patch.dict(os.environ, PROVIDER_SECRET_KEY=''):
            with a.app.app_context():
                self.assertEqual(a.get_sms_api_config(sid)['api_pwd'], 'legacy')
            for url, field in ((sms,'api_pwd'), ('/api/config/voice/'+str(vid),'voice_accesskey')):
                for body in ({'is_active':False}, {field:'legacy'}, {field:''}):
                    self.assertEqual(client.put(url, json=body).status_code, 200)
                with self.assertLogs(a.app.logger):
                    self.assertEqual(client.put(url, json={field:'new'}).status_code, 503)
            self.assertEqual(client.put(sms,json={'unit_price':0.013}).status_code, 200)
            with a.app.app_context():
                db = a.get_db()
                row = db.execute('SELECT * FROM sms_api_configs WHERE id=?',(sid,)).fetchone()
                self.assertFalse(row['is_active'])
                self.assertEqual(float(row['unit_price']),0.013)
                self.assertEqual(row['api_pwd'],'legacy')
                row = db.execute('SELECT * FROM voice_configs WHERE id=?',(vid,)).fetchone()
                self.assertFalse(row['is_active'])
                self.assertEqual((row['voice_accesskey'],row['voice_token']),('legacy','old'))
        self.assertEqual(client.put(sms, json={'api_pwd':'fixture'}).status_code, 200)
        self.assertEqual(client.put(sms, json={'name':'new'}).status_code, 200)
        self.assertEqual(client.put('/api/config/voice/'+str(vid), json={
            'voice_accesskey':'access', 'api_domain':'example.invalid','voice_appid':'fixture'}).status_code, 200)
        mail = '/api/config/email'
        self.assertEqual(client.post(mail, json={'password':'smtp', 'imap_password':'imap',
                                                'is_active':False}).status_code, 200)
        self.assertFalse(set(client.get(mail).get_json()) & {'password','smtp_password','imap_password'})
        with a.app.app_context():
            db = a.get_db()
            self.assertEqual(a.get_sms_api_config(sid)['api_pwd'], 'fixture')
            self.assertTrue(db.execute("SELECT api_pwd FROM sms_api_configs WHERE id=?", (sid,)).fetchone()['api_pwd'].startswith('enc:v1:'))
            a._persist_voice_scheme_and_token({'id':vid}, 'https', 'token', 0)
            row = db.execute("SELECT * FROM voice_configs WHERE id=?", (vid,)).fetchone()
            for field in ('voice_token', 'voice_accesskey'):
                self.assertTrue(row[field].startswith('enc:v1:'))
            cfg = a._voice_cfg_to_dict(row)
            self.assertEqual((cfg['voice_token'],cfg['voice_accesskey']), ('token','access'))
            for field in ('password','smtp_password','imap_password'):
                self.assertTrue(a.get_email_config_row()[field].startswith('enc:v1:'))
            cfg = a.get_email_config()
            self.assertEqual((cfg['password'],cfg['imap_password']), ('smtp','imap'))
            self.assertTrue(a.email_paused(cfg))
            with patch.dict(os.environ, PROVIDER_SECRET_KEY='ab'*32):
                with self.assertRaises(a.provider_secrets.SecretError):
                    a.get_email_config()
