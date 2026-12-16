"""Contact APP scope across forms, templates and file imports."""
import io

from openpyxl import Workbook, load_workbook
import test_access_policy as base


class ContactApps(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()

            def add(name, role, team=None):
                db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id,session_token)
                            VALUES (?,'unused',?,'mx',?,'test')""", (name, role, team))
                return db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']

            team = add('lead', 'team_admin')
            other = add('elsewhere', 'team_admin')
            member = add('worker', 'team_member', team)
            for name, owner in [('Local', team), ('Public', None), ('Other', other)]:
                db.execute('INSERT INTO email_app_senders(app_name,team_creator_id) VALUES (?,?)', (name, owner))
            db.execute("""INSERT INTO contacts(name,phone,app_name,created_by)
                          VALUES ('Legacy','+525512345678','Other',?)""", (member,))
            cid = db.execute("SELECT id FROM contacts WHERE name='Legacy'").fetchone()['id']
            db.commit()

        def login(uid, role):
            c = a.app.test_client()
            with c.session_transaction() as session:
                session.update(user_id=uid, role=role, session_token='test')
            return c

        url = '/api/contacts'
        edit = f'{url}/{cid}'
        worker = login(member, 'team_member')
        lead = login(team, 'team_admin')
        payload = dict(name='New', phone='+525512345679', app_name='Other')
        for c in (worker, lead):
            self.assertEqual(c.get('/api/apps').json['apps'], ['Local', 'Public'])
            self.assertEqual(c.post(url, json=payload).status_code, 403)
        template = load_workbook(io.BytesIO(worker.get(url+'/template-xlsx').data))
        self.assertNotIn('Other', [cell.value for cell in template['_APPS']['A']])
        for name in ('local','Public',''):
            self.assertEqual(worker.post(url, json=dict(payload, app_name=name)).status_code, 201)
        self.assertEqual(worker.put(edit, json={'notes':'keep'}).status_code, 200)
        self.assertEqual(worker.put(edit, json={'app_name':'Other'}).status_code, 200)
        self.assertEqual(worker.put(edit, json={'app_name':'Unknown'}).status_code, 403)
        with a.app.app_context():
            row = a.get_db().execute('SELECT app_name FROM contacts WHERE id=?',(cid,)).fetchone()
            self.assertEqual(row['app_name'], 'Other')
        self.assertEqual(worker.put(edit, json={'app_name':'Local'}).status_code, 200)
        self.assertEqual(lead.put(edit, json={'app_name':'Other'}).status_code, 403)
        self.assertEqual(worker.put(edit, json={'app_name':''}).status_code, 200)
        self.assertEqual(worker.put(edit, json={'app_name':'Other'}).status_code, 403)

        def upload(ext, expected):
            rows = [('name','phone','app_name'), ('Good','5512345678','Public'),
                    ('Bad','5512345679','Other'), ('Blank','5512345680','')]
            if ext == 'csv':
                buf = io.BytesIO('\n'.join(','.join(r) for r in rows).encode())
            else:
                book = Workbook()
                for r in rows:
                    book.active.append(r)
                buf = io.BytesIO()
                book.save(buf)
                buf.seek(0)
            res = worker.post(url+'/import', data={'file':(buf, 'sample.'+ext)})
            self.assertEqual(res.status_code, 201, res.data)
            self.assertEqual(res.json['imported'], expected, res.json)
            self.assertEqual(len(res.json['errors']), 3-expected)

        for ext in ('csv','xlsx'):
            upload(ext, 2)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE email_app_senders SET team_creator_id=? WHERE app_name IN ('Local','Public')", (other,))
            db.commit()
        self.assertEqual(worker.get('/api/apps').json['apps'], [])
        self.assertEqual(worker.put(edit, json={'app_name':'Local'}).status_code, 403)
        for ext in ('csv','xlsx'):
            upload(ext, 1)
