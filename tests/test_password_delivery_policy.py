"""Use disposable accounts only, on both supported engines."""
import base64
from time import perf_counter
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
        phases = []
        original_hash, original_lock = a.hash_batch, a._lock_batch
        def hashed(passwords):
            values = original_hash(passwords)
            phases.append(('hashed', len(values), perf_counter()))
            return values
        def locked(*args):
            phases.append(('lock', None, perf_counter()))
            return original_lock(*args)
        with patch.object(a, 'hash_batch', hashed), patch.object(a, '_lock_batch', locked):
            r = c.post(create,json=dict(users=[dict(username='local'),dict(username='new',full_name='=1+1')]))
        self.assertEqual([step[0] for step in phases], ['hashed', 'lock'])
        with patch.object(a, 'hash_batch', return_value=[]) as batch:
            rejected = c.post(create,json=dict(users=[dict(username='oversize', password='x'*257)]))
            self.assertEqual(rejected.json['error_count'], 1)
            self.assertEqual(list(batch.call_args.args[0]), [])
        check('oversize', None)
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
        def changed(passwords):
            values = original_hash(passwords)
            db = a.get_db()
            db.execute("UPDATE users SET full_name='changed' WHERE id=?", (target,))
            db.commit()
            return values
        with patch.object(a, 'hash_batch', changed):
            self.assertEqual(c.post(reset,json=body).status_code,409)
        check('local','before')
        body['confirmation'] = c.post(reset,json=dict(ids=[target],preview=True)).json['confirmation']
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
        phases.clear()
        start = perf_counter()
        with patch.object(a.DBWrapper,'execute',count), patch.object(a, 'hash_batch', hashed), patch.object(a, '_lock_batch', locked):
            result = c.post(reset,json=body)
        end = perf_counter()
        self.assertEqual([step[:2] for step in phases], [('hashed', 500), ('lock', None)])
        print('500 reset total %.3fs, lock request through response %.3fs' % (end-start, end-phases[1][2]))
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


class StaffPasswords(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            initial = a.hash_password('initial')
            ids = {}
            def add(name, role, owner=None):
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,session_token)
                    VALUES (?,?,?,?,'session')""", (name, initial, role, ids.get(owner)))
                ids[name] = db.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()['id']
            add('boss', 'team_admin')
            add('other', 'team_admin')
            add('outside', 'trainer', 'other')
            names = ['hr_recruiter','trainer','data_agent','team_member']
            for name in names:
                add(name, name, 'boss')
            db.commit()

        def client(name):
            c = a.app.test_client()
            with c.session_transaction() as s:
                s.update(user_id=ids[name],session_token='session')
            return c

        boss = client('boss')
        path = '/api/users/bulk-password'
        for name in ('hr_recruiter','trainer','boss','other'):
            self.assertEqual(boss.post(path,json=dict(ids=[ids[name]],preview=True)).status_code,403)
        with a.app.app_context():
            db = a.get_db()
            db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                       (ids['boss'],ids['boss'],'{"staff_onboarding":true}'))
            db.commit()
        self.assertEqual(boss.post(path,json=dict(ids=[ids['outside']],preview=True)).status_code,403)
        own = '/api/auth/password'
        hr = client(names[0])
        for name in names[1:]+['boss']:
            self.assertEqual(client(name).post(own,json={}).status_code,403)
        from auth import routes
        from staff import rate_limit
        from unittest.mock import Mock
        order = Mock()
        with patch.object(rate_limit, 'minute', return_value=123), \
                patch.object(routes, 'hash_password', wraps=routes.hash_password) as hash_new, \
                patch.object(routes, 'lock_users', wraps=routes.lock_users) as lock:
            order.attach_mock(hash_new,'hash')
            order.attach_mock(lock,'lock')
            for i in range(6):
                res = hr.post(own,json=dict(current_password='wrong',new_password='secret123'),
                              headers={'X-Real-IP':f'192.0.2.{i+1}'})
                self.assertEqual(res.status_code,403 if i<5 else 429)
            self.assertEqual([c[0] for c in order.mock_calls],['hash','lock']*5)
        with a.app.test_request_context('/'):
            db=a.get_db()
            for n in range(31):
                self.assertEqual(rate_limit.consume(db,str(n),124,password=True), n<30)
            self.assertTrue(rate_limit.consume(db,'0',124))
        for old,new,status in [('wrong','valid123',403),('initial','short',400),('initial','      ',400),('initial','initial',400),
                               ('initial',123456,400),('initial','a'*257,400),('initial','updated',200)]:
            res=hr.post(own,json=dict(current_password=old,new_password=new))
            self.assertEqual(res.status_code,status)
        self.assertTrue(res.cache_control.no_store)
        self.assertEqual(hr.get('/api/auth/me').status_code,200)
        self.assertEqual(client(names[0]).get('/api/auth/me').status_code,401)
        for password,status in [('initial',401),('updated',200)]:
            self.assertEqual(hr.post('/api/auth/login',json=dict(username=names[0],password=password)).status_code,status)
        targets = [ids[n] for n in names]
        preview = boss.post(path,json=dict(ids=targets,preview=True))
        self.assertEqual(preview.status_code,200)
        body=dict(ids=targets,confirmation=preview.json['confirmation'])
        with patch('business_policy.onboarding_enabled',side_effect=[True,False]):
            self.assertEqual(boss.post(path,json=body).status_code,403)
        with patch.object(a.work_watch,'stop_many',wraps=a.work_watch.stop_many) as stop:
            res=boss.post(path,json=body)
            self.assertEqual(res.status_code,200)
            self.assertEqual(stop.call_args.args[1],targets)
        sheet=load_workbook(BytesIO(base64.b64decode(res.json['xlsx']))).active
        self.assertEqual(sheet.max_row,5)
        for _,name,_,password in list(sheet.values)[1:]:
            old=hr if name==names[0] else client(name)
            self.assertEqual(old.get('/api/auth/me').status_code,401)
            self.assertEqual(old.post('/api/auth/login',json=dict(username=name,password=password)).status_code,200)
