"""Use a temporary database and independent manager and employee browsers."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class WatchBrowser(unittest.TestCase):
    def test_shift_and_warning(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            ids = {}
            for name, role in [('boss','team_admin'),('worker','team_member'),('observer','data_agent'),('watchadmin','admin')]:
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
            worker = login('worker')
            worker.click('#work-watch')
            worker.click('.watch-dialog section button')
            worker.locator('.watch-dialog section button').nth(1).wait_for()
            self.assertFalse(worker.locator('.watch-list').count())
            observer = login('observer')
            observer.wait_for_selector('#main-layout',state='visible')
            self.assertFalse(observer.locator('#work-watch').count())
            with a.app.app_context():
                db = a.get_db()
                db.execute('UPDATE work_watch SET last_ms=last_ms-185000,since_ms=since_ms-185000 WHERE uid=?',(ids['worker'],))
                db.commit()
            manager = login('watchadmin')
            manager.evaluate("""() => {
                window.messages = [];
                speechSynthesis.speak = s => messages.push(s.text);
                const delay = window.setTimeout;
                window.setTimeout = (fn,ms,...args) => delay(fn,ms===10000 ? 150 : ms,...args);
            }""")
            manager.click('#work-watch')
            manager.wait_for_selector('.watch-alert')
            self.assertIn('worker',manager.locator('.watch-alert').inner_text())
            manager.click('.watch-tools button')
            manager.wait_for_function("messages.some(x=>x.includes('worker'))")
            for _ in range(2):
                with manager.expect_response('**/api/work/watch'):
                    manager.wait_for_timeout(200)
            self.assertEqual(manager.evaluate("messages.filter(x=>x.includes('worker')).length"),1)
            manager.click('.watch-dialog header button')
            with worker.expect_response('**/api/work/shift') as saved:
                worker.locator('.watch-dialog section button').first.click()
            self.assertEqual(saved.value.json()['phase'],'break')
            manager.click('#work-watch')
            manager.wait_for_selector('.watch-list tbody tr')
            self.assertEqual(manager.locator('.watch-alert').count(),0)
            self.assertFalse(errors)
            browser.close()
