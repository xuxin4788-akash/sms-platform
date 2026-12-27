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
            for name, role in [('role_editor','admin'),('boss','team_admin'),('worker','team_member'),('observer','data_agent')]:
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
            url = f'http://127.0.0.1:{server.server_port}'
            home = browser.new_page()
            home.route('https://**/*',lambda r:r.abort())
            home.add_init_script("localStorage.setItem('panel.language','zh')")
            home.goto(url+'/home')
            self.assertEqual(home.locator('html').get_attribute('lang'),'es')
            home.select_option('.language-picker','zh')
            self.assertEqual(home.locator('html').get_attribute('lang'),'zh-CN')
            home.reload()
            self.assertEqual(home.locator('html').get_attribute('lang'),'es')
            home.goto(url+'/home?src=saved#/agent-report')
            home.wait_for_url(url+'/login?src=saved#/agent-report',timeout=5000)
            self.assertEqual(home.locator('html').get_attribute('lang'),'zh-CN')
            home.close()
            def login(name):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.on('pageerror',lambda e: errors.append(str(e)))
                page.route('https://**/*', lambda route: route.abort())
                page.goto(url+'/panel',wait_until='domcontentloaded')
                page.wait_for_url(url+'/login')
                page.fill('#login-username',name)
                page.fill('#login-password','sample123')
                page.press('#login-password','Enter')
                page.wait_for_url(url+'/panel*')
                return page
            editor = login('role_editor')
            editor.click('[data-page="role-permissions"]')
            tab = editor.locator('.role-switch button').filter(has_text='Líder de grupo')
            tab.click()
            self.assertEqual(editor.locator('.role-grid input').count(),31)
            self.assertFalse(editor.locator('#role-delete').is_visible())
            language = editor.locator('.topbar .language-picker')
            language.select_option('zh')
            editor.locator('.role-center h2',has_text='组长').wait_for()
            editor.locator('.role-help',has_text='已分配员工').wait_for()
            language.select_option('es')
            editor.locator('.role-center h2',has_text='Líder de grupo').wait_for()
            voice = editor.locator('.role-grid input[value="voice-cdr"]')
            voice.uncheck()
            with editor.expect_response('**/api/role-permissions/group-lead') as response:
                editor.click('#role-save')
            self.assertTrue(response.value.ok)
            editor.reload()
            tab.click()
            self.assertFalse(voice.is_checked())
            voice.check()
            with editor.expect_response('**/api/role-permissions/group-lead'):
                editor.click('#role-save')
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
            for role, name in [('data_agent','observer'),('group-lead','lead')]:
                with manager.expect_response('**/api/users?role='+role):
                    manager.select_option('#user-role-filter',role)
                manager.wait_for_function('name => window._users.length===1 && window._users[0].username===name',arg=name)
            manager.select_option('#user-role-filter','')
            manager.wait_for_function('window._users.length===3')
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
            # Keep employee records separate from account creation and lead permissions.
            # The ordinary manager path must work without the private document UI.
            self.assertFalse(manager.evaluate("performance.getEntriesByType('resource').some(r=>r.name.includes('/staff/directory.js'))"))
            manager.route('**/staff/documents.js*',lambda r:r.abort())
            manager.click('[data-staff]')
            manager.click('[data-action=new]')
            manager.fill('dialog [name=number]', '0007')
            manager.fill('dialog [name=full_name]', 'Ana')
            manager.select_option('dialog [name=owner]',str(ids['lead']))
            manager.press('dialog [name=full_name]','Enter')
            manager.locator('dialog tbody',has_text='0007').wait_for()
            self.assertEqual(manager.locator('[data-action=docs]').count(),0)
            self.assertFalse(manager.evaluate("performance.getEntriesByType('resource').some(r=>r.name.includes('/staff/documents.js'))"))
            import io
            import os
            from unittest.mock import patch
            from PIL import Image
            with patch.dict(os.environ,STAFF_DOCUMENT_KEY='ab'*32):
                editor.click('[data-page="users"]')
                editor.click('[data-staff]')
                editor.click('[data-action=docs]')
                docs=editor.locator('dialog dialog')
                docs.locator('[name=identity]').fill('TEST0009')
                photo=io.BytesIO()
                Image.new('RGB',(64,64),'green').save(photo,format='PNG')
                docs.locator('[name=front]').set_input_files(dict(name='demo.png',mimeType='image/png',buffer=photo.getvalue()))
                docs.locator('button[type=submit]').click()
                docs.locator('form > p').filter(has_text='••••09 Ver número').wait_for()
                docs.locator('[name=identity]').wait_for(state='hidden')
                docs.get_by_role('button',name='Ver número',exact=True).click()
                docs.get_by_text('TEST0009').wait_for()
                docs.get_by_role('button',name='Ver',exact=True).click()
                docs.locator('img').wait_for()
                docs.get_by_role('button',name='Cerrar').click()
                editor.click('dialog [data-close]')
            page.on('dialog',lambda d:d.accept())
            manager.on('dialog',lambda d:d.accept())
            from datetime import datetime
            self.enterContext(patch('staff.handover.clock',return_value=datetime(2026,12,24,14)))
            page.click('[data-staff]')
            page.select_option('dialog tbody select',str(ids['worker']))
            page.click('[data-action=bind]')
            page.click('[data-action=request]')
            page.locator('dialog tbody',has_text='Pendiente').wait_for()
            manager.click('dialog [data-refresh]')
            manager.click('[data-action=approve]')
            manager.check('dialog input[value=none]')
            manager.click('dialog form button.primary')
            manager.locator('dialog [data-dismiss]').wait_for()
            manager.locator('dialog [data-pick]').wait_for(state='detached')
            manager.click('dialog [data-dismiss]')
            page.click('dialog [data-refresh]')
            page.locator('[data-action=bind]').wait_for()
            page.click('dialog [data-close]')
            manager.click('dialog [data-close]')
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
