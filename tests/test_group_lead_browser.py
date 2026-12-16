"""Use a temporary database and independent manager and lead browsers."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class GroupLeadBrowser(unittest.TestCase):
    def test_assign_and_reset(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            ids = {}
            for name, role in [('boss','team_admin'),('worker','team_member'),('observer','data_agent')]:
                db.execute('INSERT INTO users(username,password_hash,role,team_creator_id) VALUES (?,?,?,?)',
                           (name,a.hash_password('sample123'),role,ids.get('boss')))
                ids[name] = db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            db.commit()
        server = make_server('127.0.0.1',0,a.app,threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        errors = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            def login(name):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.on('pageerror',lambda e: errors.append(str(e)))
                page.route('https://**/*', lambda route: route.abort())
                page.goto(f'http://127.0.0.1:{server.server_port}/',wait_until='domcontentloaded')
                page.fill('#login-username',name)
                page.fill('#login-password','sample123')
                page.press('#login-password','Enter')
                return page
            manager = login('boss')
            manager.click('[data-page="users"]')
            manager.click('[onclick="showAddUserModal()"]')
            manager.select_option('#add-user-role', 'group_lead')
            form = manager.locator('#modal-body form')
            self.assertTrue(form.locator('[name=assign_extension]').is_disabled())
            form.locator('[name=username]').fill('lead')
            form.locator('[name=password]').fill('sample123')
            with manager.expect_response(lambda r: r.url.endswith('/api/users') and r.request.method=='POST') as created:
                form.locator('[type=submit]').click()
            self.assertEqual(created.value.status,201)
            with a.app.app_context():
                ids['lead'] = a.get_db().execute("SELECT id FROM users WHERE username='lead'").fetchone()['id']
            manager.click(f'button[onclick="showPermModal({ids["lead"]})"]')
            panel = manager.locator('#perm-panel')
            panel.locator('[data-all="1"]').click()
            self.assertTrue(panel.locator('[name=member]').is_checked())
            self.assertTrue(panel.locator('[name=group_lead]').is_checked())
            panel.locator('[name=group_lead]').check()
            with manager.expect_response('**/api/access/'+str(ids['lead'])) as saved:
                panel.locator('[type=submit]').click()
            self.assertEqual(saved.value.status,200)
            manager.wait_for_selector('#modal-overlay',state='hidden')
            manager.click(f'button[onclick="showPermModal({ids["observer"]})"]')
            panel.locator("[data-owner]").wait_for(state="attached")
            worker = panel.locator('[name=member]')
            switch = panel.locator('[name=group_lead]')
            worker.check()
            switch.check()
            self.assertTrue(panel.locator('[type=submit]').is_disabled())
            self.assertIn('lead',panel.locator('[data-owner]').inner_text())
            worker.uncheck()
            self.assertTrue(worker.is_disabled())
            panel.locator('[data-all="1"]').click()
            self.assertFalse(worker.is_checked())
            switch.uncheck()
            self.assertTrue(worker.is_enabled())
            page = login('lead')
            page.click('button[data-lead-reset]')
            self.assertFalse(errors)
            page.fill('dialog [name=first]','newpass123')
            page.fill('dialog [name=again]','newpass123')
            with page.expect_response('**/api/agent/members/*/password') as reset:
                page.click('dialog [type=submit]')
            self.assertEqual(reset.value.status,200)
            page.wait_for_selector('dialog[open]',state='hidden')
            self.assertFalse(errors)
            manager.evaluate('hideModal()')
            manager.wait_for_selector('#modal-overlay',state='hidden')
            manager.click(f'button[onclick="showPermModal({ids["lead"]})"]')
            switch = panel.locator('[name=group_lead]')
            # The previous observer form can still be mounted during the async fetch.
            panel.locator('[data-release]').wait_for(state='attached')
            self.assertTrue(switch.is_checked())
            switch.uncheck()
            panel.locator('[data-release]').wait_for(state='visible')
            self.assertFalse(panel.locator('[name=member]').is_visible())
            switch.check()
            self.assertTrue(panel.locator('[name=member]').is_checked())
            switch.uncheck()
            with manager.expect_response('**/api/access/'+str(ids['lead'])) as released:
                panel.locator('[type=submit]').click()
            self.assertEqual(released.value.status,200)
            self.assertEqual(released.value.request.post_data_json['rights'],[])
            self.assertFalse(errors)
            browser.close()
