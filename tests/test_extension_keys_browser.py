import os
import shutil
import threading
import unittest
from unittest.mock import patch
from werkzeug.serving import make_server
from test_agent_extensions_browser import sync_playwright
from test_agent_extensions_policy import seed


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class PhoneBrowser(unittest.TestCase):
    @patch.dict(os.environ,EXTENSION_KEY='02'*32)
    def test_web_and_app(self):
        import voice_test_util as fixture
        import extension_keys
        a = fixture.setup_db()
        self.addCleanup(fixture.teardown_db)
        team = seed(a)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                       ('{"voice_countries":["mx"],"voice":true,"manage":false,"create":false}', team))
            uid = db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,country)
                VALUES ('newuser',?,'team_member',?,'mx')""",(a.hash_password('sample123'),team)).lastrowid
            row = db.execute("SELECT id FROM extensions WHERE extnumber='7001'").fetchone()
            extension_keys.store(db,row,'007test')
            db.commit()
        server = make_server('127.0.0.1',0,a.app,threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            def login(name,native=False):
                page = browser.new_page(permissions=['clipboard-read','clipboard-write'])
                if native:
                    page.add_init_script('window.Capacitor={isNativePlatform:()=>true}')
                page.set_default_timeout(5000)
                page.route('https://**/*',lambda r:r.abort())
                page.goto(f'http://127.0.0.1:{server.server_port}/',wait_until='domcontentloaded')
                page.fill('#login-username',name)
                page.fill('#login-password','sample123')
                page.press('#login-password','Enter')
                page.wait_for_selector('#main-layout')
                return page
            page = login('leader')
            page.click('[data-page="users"]')
            page.wait_for_selector('#refill-phones',state='attached')
            self.assertFalse(page.locator('#refill-phones').is_visible())
            self.assertEqual(page.locator('.user-row-check').count(),0)
            self.assertFalse(page.locator('#bulk-delete-btn').is_visible())
            self.assertFalse(page.locator('[onclick="showBulkPasswordModal()"]').is_visible())
            self.assertFalse(page.locator('[onclick^="showEditUserModal("]').is_visible())
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                           ('{"voice_countries":["mx"],"voice":true,"manage":true,"create":false}',team))
                db.commit()
            page.reload(wait_until='domcontentloaded')
            page.check(f'.user-row-check[data-id="{uid}"]')
            page.on('dialog',lambda d:d.accept())
            page.evaluate('window.panelConfirm=()=>true')
            with page.expect_response('**/api/users/refill-extensions') as result:
                page.click('#refill-phones')
            self.assertEqual(result.value.json()['assigned'],1)
            page.close()
            for native in (False,True):
                page = login('newuser',native)
                if native:
                    self.assertEqual(page.locator('#my-extension-btn').count(),0)
                    page.click('[data-page="my-account"]')
                    page.click('[onclick="showOwnExtension()"]')
                else:
                    page.click('#user-name')
                page.wait_for_selector('#own-extension input[type=password]')
                for i,value in [(0,'7001'),(1,'007test')]:
                    with page.expect_response('**/api/my-extension'):
                        page.locator('#own-extension > div').nth(i).locator('button').last.click()
                    page.wait_for_function('async value => (await navigator.clipboard.readText())===value',arg=value)
                page.evaluate('hideModal()')
                self.assertEqual(page.locator('#own-extension').count(),0)
                page.close()
            browser.close()
