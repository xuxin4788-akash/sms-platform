"""End-to-end Excel handoff on isolated SQLite accounts."""
import shutil
import threading
import unittest
from io import BytesIO

from openpyxl import Workbook, load_workbook
from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class BatchBrowser(unittest.TestCase):
    def test_delivery(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (a.hash_password('sample123'),))
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(5000)
            errors = []
            modules = []
            page.on('request', lambda r: modules.append(r.url) if '/pages/users.js' in r.url else None)
            page.on('pageerror',lambda e: errors.append(str(e)))
            page.route('https://**/*', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            page.wait_for_selector('[data-page="users"]')
            self.assertEqual(modules, [])
            page.click('[data-page="users"]')
            page.wait_for_selector('#user-role-filter')
            page.click('[data-page="dashboard"]')
            page.wait_for_selector('#user-role-filter', state='detached')
            page.click('[data-page="users"]')
            page.wait_for_selector('#user-role-filter')
            version = page.locator('html').get_attribute('data-asset-version')
            self.assertEqual(modules, [f'http://127.0.0.1:{server.server_port}/static/js/pages/users.js?v={version}'])

            with a.app.app_context():
                db = a.get_db()
                db.execute("INSERT INTO user_categories(name,retention_days) VALUES ('Test category',7)")
                db.commit()
                cat = db.execute("SELECT id FROM user_categories WHERE name='Test category'").fetchone()['id']

            def download(selector):
                with page.expect_download() as event:
                    page.click(selector)
                content = event.value.path().read_bytes()
                row = list(load_workbook(BytesIO(content)).active.values)[1]
                self.assertNotIn(row[-1],page.locator('#modal-body').inner_text())
                return row

            page.click('[onclick="showBulkCreateModal()"]')
            self.assertEqual(page.locator('[onclick="showBulkImportModal()"]').count(),0)
            page.wait_for_selector('#modal-body #bulk-import-file:visible')
            self.assertEqual(page.locator('#modal-body #bulk-import-file').count(),1)
            page.select_option('#bulk-country','mx')
            page.select_option('#user-category',str(cat))
            # Reject the entire invalid paste without rendering or submitting a password as a login.
            submitted = []
            page.on('request', lambda req: submitted.append(req.url) if req.url.endswith('/api/users/bulk') else None)
            page.fill('#bulk-users-text','valid\n\tsecret123\tNombre\tpe')
            page.click('#bulk-create-submit')
            page.wait_for_selector('#bulk-result li')
            self.assertIn('Linea 2',page.inner_text('#bulk-result'))
            self.assertNotIn('secret123',page.inner_text('#bulk-result'))
            self.assertFalse(submitted)
            parsed = page.evaluate(r"""() => parseBulkUsersText(
                'a\t\tPerez, Juan\tpe\r\nb;;B;ar\nc,,,mx\nd\t\t\t\n', 'sample123', 'co')""")
            self.assertFalse(parsed['errors'])
            self.assertEqual([(u['username'],u['full_name'],u['country']) for u in parsed['users']],
                             [('a','Perez, Juan','pe'),('b','B','ar'),('c','','mx'),('d','','co')])
            self.assertTrue(all(u['password']=='sample123' for u in parsed['users']))
            for invalid in (',secret123,Nombre,pe', ';secret123;Nombre;pe', 'user,a,b,c,d', 'user;secret123,Nombre,pe'):
                result = page.evaluate("line => parseBulkUsersText(line, '', 'mx')", invalid)
                self.assertFalse(result['users'])
                self.assertEqual(len(result['errors']),1)
                self.assertNotIn('secret123',str(result))
            page.fill('#bulk-users-text','sample-team')
            row = download('#bulk-create-submit')
            self.assertEqual(row[:2],('sample-team','sample-team'))
            self.assertEqual(download('#bulk-result a[download]'),row)
            page.evaluate('hideModal()')
            self.assertEqual(page.locator('form[data-batch]').count(),0)
            page.locator('[data-username="sample-team"].user-row-check').check()
            page.click('[onclick="showBulkPasswordModal()"]')
            page.once('dialog', lambda d: d.dismiss())
            page.click('#bulk-password-submit')
            page.wait_for_selector('#bulk-password-submit:enabled')
            page.once('dialog', lambda d: d.accept())
            new = download('#bulk-password-submit')
            self.assertEqual(new[:2],row[:2])
            self.assertNotEqual(new[-1],row[-1])
            page.evaluate('hideModal()')
            page.click('[onclick="showBulkCreateModal()"]')
            page.select_option('#bulk-country','mx')
            page.select_option('#user-category',str(cat))
            buf = BytesIO()
            wb = Workbook()
            wb.active.append(['usuario','nombre'])
            wb.active.append(['team-import','demo'])
            wb.save(buf)
            page.set_input_files('#bulk-import-file',dict(name='users.xlsx',mimeType='application/octet-stream',buffer=buf.getvalue()))
            self.assertEqual(download('#bulk-create-submit')[1],'team-import')
            page.evaluate('hideModal()')
            with a.app.app_context():
                db = a.get_db()
                team = db.execute("SELECT id FROM users WHERE username='sample-team'").fetchone()['id']
                db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                           (team,team,'{"sms_countries":["mx","pe"],"voice_countries":["mx"]}'))
                db.commit()
            page.evaluate("renderUsers(document.getElementById('page-content'))")
            page.click('[onclick="showAddUserModal()"]')
            page.select_option('#add-user-role','team_member')
            page.select_option('#user-equipo-select',str(team))
            page.select_option('#add-user-country','pe')
            self.assertTrue(page.is_disabled('#modal-body [name=assign_extension]'))
            page.select_option('#user-category',str(cat))
            page.fill('#modal-body [name=username]','peru-agent')
            page.fill('#modal-body [name=password]','example123')
            page.click('#modal-body button[type=submit]')
            page.wait_for_selector('[data-username="peru-agent"].user-row-check')
            with a.app.app_context():
                self.assertEqual(a.get_db().execute("SELECT country FROM users WHERE username='peru-agent'").fetchone()['country'],'pe')
                for username in ('sample-team','team-import','peru-agent'):
                    self.assertEqual(a.get_db().execute('SELECT category_id FROM users WHERE username=?',(username,)).fetchone()['category_id'],cat)
            page.select_option('#user-role-filter','team_member')
            page.fill('#user-search','peru-agent')
            page.wait_for_function("""() => document.querySelector('#page-content').dataset.usersQuery ===
                                    'search=peru-agent&role=team_member'""")
            with page.expect_download() as exported:
                page.click('[onclick="exportUsers()"]')
            sheet = load_workbook(BytesIO(exported.value.path().read_bytes())).active
            self.assertEqual([row[1] for row in list(sheet.values)[1:]], ['peru-agent'])
            page.evaluate('logout()')
            self.assertEqual(page.locator('form[data-batch]').count(),0)
            self.assertFalse(errors,errors)
            browser.close()
