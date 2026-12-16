"""Real creation paths, isolated catalogues, no external calls."""
from datetime import datetime, timedelta
from io import BytesIO
import json
from unittest.mock import patch

from openpyxl import Workbook
import infinity_archive as archive
import test_access_policy as base


def sheet(*countries):
    file = BytesIO()
    book = Workbook()
    book.active.append(['usuario','pais'])
    for i, cc in enumerate(countries):
        book.active.append(['xls%d' % i,cc])
    book.save(file)
    file.seek(0)
    return file, 'test.xlsx'


def seed(a):
    with a.app.app_context():
        db = a.get_db()
        leader = db.execute("""INSERT INTO users(username,password_hash,role,country,session_token)
            VALUES ('leader',?,'team_admin','mx','test')""",(a.hash_password('sample123'),)).lastrowid
        settings = dict(sms_countries=['mx','pe'],voice_countries=['mx','pe'])
        db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                   (leader,leader,json.dumps(settings)))
        db.execute("""INSERT INTO extensions(country,extnumber) VALUES
            ('mx','7001'),('pe','8001'),('pe','8002'),('mx','7002')""")
        db.execute("UPDATE extensions SET assigned_to=? WHERE extnumber='7002'",(leader,))
        db.commit()
    return leader


class AutoExtensions(base.PolicyTest):
    def check_policy(self,a):
        team = seed(a)
        client = a.app.test_client()
        with client.session_transaction() as sess:
            sess.update(user_id=team,session_token='test')
        url = '/api/users'
        def free():
            return client.get(url+'/extension-availability').json['agent_countries'][str(team)]['free']
        self.assertEqual(free(),dict(mx=1,pe=2))
        preview = client.post(url+'/extension-preview',data={'file':sheet('MX','秘鲁','')})
        self.assertEqual(preview.json,dict(countries=['mx','pe','']))
        self.assertFalse(client.get(url).json['users'])
        def create(*codes):
            rows = [dict(username='agent%d'%i,country=cc) for i,cc in enumerate(codes)]
            return client.post(url+'/bulk',json=dict(users=rows,assign_extensions='eligible'))
        self.assertEqual(create('pe','mx','mx').status_code,409)
        self.assertFalse(client.get(url).json['users'])
        claim = a._extensions_mark_assigned
        with patch.object(a,'_extensions_mark_assigned',side_effect=lambda *args,**kw:
                          args[2]!='mx' and claim(*args,**kw)):
            self.assertEqual(create('pe','mx').status_code,409)
        self.assertFalse(client.get(url).json['users'])
        self.assertEqual(free(),dict(mx=1,pe=2))
        self.assertEqual(create('mx','pe').status_code,200)
        self.assertEqual(free(),dict(mx=0,pe=1))
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                       (json.dumps(dict(voice_countries=['pe'],sms_countries=['pe','mx'])),team))
            db.commit()
        self.assertEqual(free(),dict(pe=1))
        result = client.post(url+'/bulk-import',data=dict(file=sheet('mx',''),country='pe',
                                                            assign_extensions='eligible'))
        self.assertEqual(result.status_code,200)
        rows = {r['username']:r for r in client.get(url).json['users']}
        self.assertFalse(rows['xls0']['extnumber'])
        self.assertIn(rows['xls1']['extnumber'],('8001','8002'))
        self.assertEqual(free(),dict(pe=0))
        self.assertEqual(client.post(url,json=dict(username='no-phone',country='pe',
                                                   assign_extension=False)).status_code,201)
        # Reclaim a used number. Lookup is based on call start, never ingestion time.
        old = rows['xls1']
        number = old['extnumber']
        with a.app.app_context():
            db = a.get_db()
            stamp = datetime.fromisoformat(str(db.execute(
                'SELECT MAX(observed_at) AS t FROM infinity_bindings').fetchone()['t']))
            db.execute("UPDATE users SET extnumber=NULL WHERE id=?",(old['id'],))
            db.execute("UPDATE extensions SET assigned_to=NULL WHERE assigned_to=?",(old['id'],))
            with patch.object(archive,'utcnow',return_value=stamp+timedelta(seconds=1)):
                db.commit()
        bound = stamp+timedelta(seconds=2)
        with patch.object(archive,'utcnow',return_value=bound):
            self.assertEqual(client.post(url,json=dict(username='new-agent',country='pe',
                                                       assign_extension=True)).status_code,201)
        new = next(u for u in client.get(url).json['users'] if u['username']=='new-agent')
        self.assertEqual(new['extnumber'],number)
        with a.app.app_context():
            lookup = archive.binding_lookup(a.get_db(),stamp,bound+timedelta(seconds=1))
            self.assertEqual(lookup('pe',number,stamp)[1],old['id'])
            self.assertIsNone(lookup('pe',number,bound-timedelta(microseconds=1))[1])
            self.assertEqual(lookup('pe',number,bound)[1:4],(new['id'],'new-agent',team))
        with a.app.app_context():
            db = a.get_db()
            if db.db_type != 'postgres':
                return
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('pe','8099')")
            other = db.execute("""INSERT INTO users(username,password_hash,role,country,session_token)
                VALUES ('other-manager','unused','team_admin','pe','test')""").lastrowid
            db.commit()
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)", (other,other,'{"voice_countries":["pe"]}'))
            db.commit()
        # Two managers see the last free line before either transaction claims it.
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        gate = Barrier(2,timeout=10)
        def simultaneous(*args,**kwargs):
            gate.wait()
            return claim(*args,**kwargs)
        def submit(uid):
            manager = a.app.test_client()
            with manager.session_transaction() as sess:
                sess.update(user_id=uid,session_token='test')
            return manager.post(url+'/bulk',json=dict(country='pe',assign_extensions='eligible',
                users=[dict(username='race'+str(uid))])).status_code
        with patch.object(a,'_extensions_mark_assigned',side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(submit,[team,other])),[200,409])
        with a.app.app_context():
            db = a.get_db()
            winners = db.execute("SELECT id,extnumber FROM users WHERE username LIKE 'race%'").fetchall()
            self.assertEqual(len(winners),1)
            self.assertEqual(winners[0]['extnumber'],'8099')
            self.assertEqual(winners[0]['id'],db.execute(
                "SELECT assigned_to FROM extensions WHERE extnumber='8099'").fetchone()['assigned_to'])
