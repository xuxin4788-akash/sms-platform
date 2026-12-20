"""Use disposable accounts only, on both supported engines."""
import base64
from werkzeug.security import check_password_hash
from io import BytesIO
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
import test_access_policy as base


class Delivery(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            initial = a.hash_password('before')
            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                              VALUES (?,?,?,'mx',?,'session')""", (name,initial,role,team))
                return db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            team = add('leader','team_admin')
            other = add('elsewhere','team_admin')
            target = add('local','team_member',team)
            outside = add('other','team_member',other)
            archived = add('archived','team_member',team)
            db.execute('UPDATE users SET deleted_at=CURRENT_TIMESTAMP WHERE id=?',(archived,))
            db.commit()

        c = a.app.test_client()
        with c.session_transaction() as sess:
            sess.update(user_id=team,session_token='session')

        def check(name, pwd, session='session'):
            with a.app.app_context():
                r = a.get_db().execute('SELECT password_hash,session_token FROM users WHERE username=?',(name,)).fetchone()
                if pwd is None:
                    self.assertIsNone(r)
                else:
                    self.assertTrue(check_password_hash(r['password_hash'],pwd))
                    self.assertEqual(r['session_token'],session)

        def read(response):
            self.assertEqual(response.status_code,200,response.json)
            self.assertTrue(response.cache_control.no_store)
            self.assertNotIn(b'"password"',response.data)
            self.assertNotIn(b'password_hash',response.data)
            sheet = load_workbook(BytesIO(base64.b64decode(response.json['xlsx']))).active
            self.assertEqual(sheet.max_column,4)
            self.assertEqual(sheet.max_row,2)
            self.assertFalse(any(cell.data_type == 'f' for cell in sheet[2]))
            return list(sheet.values)[1]

        create = '/api/users/bulk'
        reset = '/api/users/bulk-password'
        with patch.object(a,'_password_file',side_effect=ValueError()):
            self.assertEqual(c.post(create,json=dict(users=[dict(username='rollback')])).status_code,500)
        check('rollback',None)
        r = c.post(create,json=dict(users=[dict(username='local'),dict(username='new',full_name='=1+1')]))
        self.assertEqual(r.json['error_count'],1)
        team_name,name,full,pwd = read(r)
        self.assertEqual((team_name,name,full),('leader','new','=1+1'))
        check('new',pwd,'')
        buf = BytesIO()
        wb = Workbook()
        wb.active.append(['usuario','nombre','password'])
        wb.active.append(['excel','test','000123'])
        wb.save(buf)
        buf.seek(0)
        r = c.post('/api/users/bulk-import',data={'file':(buf,'users.xlsx')})
        self.assertEqual(read(r),('leader','excel','test','000123'))
        check('excel','000123','')
        for uid in (team,other,outside,archived):
            self.assertEqual(c.post(reset,json=dict(ids=[target,uid],preview=True)).status_code,403)
        self.assertEqual(c.post(reset,json=dict(ids=[target])).status_code,400)
        self.assertEqual(c.post(reset,json=dict(ids=[target,target],preview=True)).status_code,400)
        ticket = c.post(reset,json=dict(ids=[target],preview=True)).json['confirmation']
        body = dict(ids=[target],confirmation=ticket)
        from itsdangerous import TimestampSigner
        clock = TimestampSigner.get_timestamp
        def expired(signer):
            return clock(signer) + (121 if signer.salt == b'account-batch-v1' else 0)
        with patch.object(TimestampSigner,'get_timestamp',expired):
            self.assertEqual(c.post(reset,json=body).status_code,409)
        self.assertEqual(c.post(reset,json=dict(body,confirmation='invalid')).status_code,409)
        with patch.object(a,'_password_file',side_effect=ValueError()):
            self.assertEqual(c.post(reset,json=body).status_code,500)
        check('local','before')
        self.assertEqual(c.post(reset,json=dict(body,ids=[outside])).status_code,403)
        result = read(c.post(reset,json=body))
        self.assertEqual(result[:2],('leader','local'))
        self.assertEqual(c.post(reset,json=body).status_code,409)
        check('local',result[-1],None)
        check('other','before')
        check('archived','before')
        self.assertEqual(c.post('/api/users/export-passwords',json={}).status_code,410)
        directory = load_workbook(BytesIO(c.get('/api/users/export').data)).active
        self.assertFalse(any(result[-1] in row for row in directory.values))

        # Maximum batch, reversed selection. Match the actual workbook back to all
        # stored hashes, including after a failed download rolls back the transaction.
        with a.app.app_context():
            db = a.get_db()
            ids = [add('batch%03d'%i,'team_member',team) for i in range(500)]
            db.commit()
        ids.reverse()
        ticket = c.post(reset,json=dict(ids=ids,preview=True)).json['confirmation']
        body = dict(ids=ids,confirmation=ticket)
        with patch.object(a,'_password_file',side_effect=ValueError()):
            self.assertEqual(c.post(reset,json=body).status_code,500)
        check('batch000','before')
        check('batch499','before')
        execute = a.DBWrapper.execute
        statements = []
        def count(db, sql, params=None):
            statements.append(sql.strip().upper())
            return execute(db,sql,params)
        with patch.object(a.DBWrapper,'execute',count):
            result = c.post(reset,json=body)
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json['updated_count'],500)
        self.assertTrue(result.cache_control.no_store)
        book = load_workbook(BytesIO(base64.b64decode(result.json['xlsx'])),read_only=True)
        delivered = {row[1]:row[3] for row in list(book.active.values)[1:]}
        self.assertEqual(len(delivered),500)
        with a.app.app_context():
            db = a.get_db()
            if db.db_type == 'postgres':
                self.assertEqual(sum('FOR UPDATE' in sql for sql in statements),1)
                self.assertEqual(sum(sql.startswith('UPDATE USERS') for sql in statements),1)
            rows = db.execute("SELECT username,password_hash,session_token FROM users WHERE username LIKE 'batch%'").fetchall()
            self.assertEqual({r['username'] for r in rows},set(delivered))
            for r in rows:
                self.assertTrue(check_password_hash(r['password_hash'],delivered[r['username']]))
            self.assertTrue(all(r['session_token'] is None for r in rows))
        self.assertEqual(c.post(reset,json=body).status_code,409)
        check('other','before')
        check('archived','before')
