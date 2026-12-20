"""Exercise authentication and browser policy using disposable databases only."""
import hashlib
import os
import unittest
from unittest.mock import Mock, patch

from flask import Flask, session
from werkzeug.security import check_password_hash
from auth.security import configure, CALLBACKS
import test_access_policy as base


class Login(base.PolicyTest):
    def check_policy(self, a):
        client = a.app.test_client()
        credentials = dict(username='legacy', password='old-pass')
        legacy = hashlib.sha256(b'old-pass').hexdigest()
        with a.app.app_context():
            db = a.get_db()
            db.execute("INSERT INTO users(username,password_hash,role) VALUES ('legacy',?,'admin')",(legacy,))
            db.commit()

        def stored():
            with a.app.app_context():
                return a.get_db().execute("SELECT password_hash FROM users WHERE username='legacy'").fetchone()['password_hash']

        def login(**changes):
            return client.post('/api/auth/login',json={**credentials,**changes})

        for body in ['[1]', 'null', '{', '{"username":1,"password":true}', '{"username":"a","password":"\\ud800"}']:
            self.assertEqual(client.post('/api/auth/login',data=body,content_type='application/json').status_code,400)
        self.assertEqual(login(password='wrong').status_code,401)
        self.assertEqual(stored(),legacy)
        with patch.dict(a.app.config, PROPAGATE_EXCEPTIONS=False), patch.object(a.work_watch,'pulse',side_effect=RuntimeError('probe')), self.assertLogs(a.app.logger):
            self.assertEqual(login().status_code,500)
        self.assertEqual(stored(),legacy)
        self.assertEqual(login().status_code,200)
        upgraded = stored()
        self.assertTrue(upgraded.startswith('scrypt:'))
        self.assertTrue(check_password_hash(upgraded,'old-pass'))
        self.assertEqual(login().status_code,200)
        self.assertEqual(stored(),upgraded)
        self.assertNotEqual(a.hash_password('old-pass'),upgraded)
        self.assertEqual(login(password='wrong').status_code,401)

        # Simulate a committed reset between validation and the login UPDATE.
        def reset(*args):
            db = a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE username='legacy'",(upgraded,))
            db.commit()
            return True, a.hash_password('old-pass')
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE username='legacy'",(legacy,))
            db.commit()
        with patch.object(a,'verify_and_upgrade',side_effect=reset):
            self.assertEqual(login().status_code,401)
        self.assertEqual(stored(),upgraded)


class BrowserSecurity(unittest.TestCase):
    def build(self, key='x'*40, **options):
        app = Flask(__name__)
        app.config['APP_ENVIRONMENT']='production'
        with patch.dict(os.environ,dict(FLASK_SECRET_KEY=key,**options),clear=True):
            configure(app)

        @app.post('/api/save')
        def save():
            session['test']=1
            return 'ok'
        return app

    def test_key_cookie_and_whitelist(self):
        for key in ('','a'*31,'change_me_in_production_use_random_hex',' '*40):
            with self.assertRaises(RuntimeError):
                self.build(key)
        for value in ('*','https://*.example.com','https://test.example.org/path','null'):
            with self.assertRaises(RuntimeError):
                self.build(CORS_ALLOWED_ORIGINS=value)
        app = self.build(SESSION_COOKIE_SECURE='0',CORS_ALLOWED_ORIGINS='https://trusted.example')
        c = app.test_client()
        res = c.post('/api/save',headers={'Origin':'https://trusted.example'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.headers.get('Access-Control-Allow-Origin'),'https://trusted.example')
        for flag in ('Secure','HttpOnly','SameSite=Lax'):
            self.assertIn(flag,res.headers['Set-Cookie'])
        for origin in ('https://trusted.example.evil','https://trustedXexample','null','https://localhost:5000'):
            res=c.post('/api/save',headers={'Origin':origin})
            self.assertEqual(res.status_code,403)
            self.assertNotIn('Access-Control-Allow-Origin',res.headers)
        self.assertEqual(c.post('/api/save',headers={'Origin':'https://localhost'}).status_code,200)

    def test_routes(self):
        app = base.V.A.app
        c = app.test_client()
        for method in ('POST','PUT','PATCH','DELETE'):
            for headers in ({'Origin':'https://outside.invalid'}, {'Sec-Fetch-Site':'cross-site'},
                            {'Sec-Fetch-Site':'same-site'}, {'Referer':'https://outside.invalid/page'}):
                self.assertEqual(c.open('/api/auth/logout',method=method,headers=headers).status_code,403)
        self.assertEqual(c.post('/api/auth/logout',headers={'Origin':'capacitor://localhost'}).status_code,200)
        self.assertEqual(c.post('/api/auth/logout').status_code,200)
        for path in ('/api/staff','/api/staff/p/documents','/api/extensions'):
            res = c.options(path,headers={'Origin':'capacitor://localhost','Access-Control-Request-Method':'POST'})
            self.assertNotIn('Access-Control-Allow-Origin',res.headers)
        callbacks = {rule.endpoint for rule in app.url_map.iter_rules() if rule.endpoint in CALLBACKS}
        self.assertEqual(callbacks,CALLBACKS)
        for path in ('/api/voice/cdr','/api/voice/cdr/status','/api/email/unsubscribe',
                     '/api/email/sns/callback','/api/email/inbound/sns'):
            with app.test_request_context(path,method='POST',headers={'Origin':'https://outside.invalid'}):
                self.assertIsNone(app.preprocess_request())

    def test_error_id(self):
        a = base.V.A
        app = self.build()
        app.register_error_handler(500,a.internal_error)
        db = Mock()
        @app.post('/failure/<kind>')
        def fail(kind):
            try:
                raise RuntimeError('SELECT sensitive FROM private_table')
            except RuntimeError as exc:
                if kind=='db':
                    return a.db_error(exc,db)
                raise
        for kind in ('db','unexpected'):
            with self.assertLogs(a.app.logger) as logs:
                res=app.test_client().post('/failure/'+kind)
            self.assertEqual(res.status_code,500)
            self.assertEqual(set(res.json),{'error','error_id'})
            self.assertRegex(res.json['error_id'],r'^[a-f0-9]{16}$')
            self.assertNotIn('private_table',res.get_data(as_text=True))
            self.assertIn(res.json['error_id'],' '.join(logs.output))
            self.assertIn('private_table',' '.join(logs.output))
        db.rollback.assert_called_once()
