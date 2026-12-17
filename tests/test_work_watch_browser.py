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
            a.access_policy.replace(db,ids['boss'],ids['observer'],ids['boss'],
                [[k,str(ids['worker'])] for k in a.access_policy.MEMBER_BUNDLE])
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
            with a.app.app_context():
                db=a.get_db()
                db.execute('UPDATE work_watch SET last_ms=last_ms-370000,since_ms=since_ms-370000 WHERE uid=?',(ids['worker'],))
                db.commit()
                a.work_watch.scan(db,a._real_infin8linx_rows,a._parse_cdr_datetime)
            manager=login('watchadmin')
            manager.wait_for_selector('#main-layout',state='visible')
            self.assertFalse(manager.locator('#work-watch').count())
            observer=login('observer')
            observer.wait_for_selector('#work-watch b')
            observer.click('#work-watch')
            observer.wait_for_selector('.watch-msg.watch-new')
            self.assertIn('worker',observer.locator('.watch-msg').inner_text())
            observer.click('.watch-msg')
            observer.wait_for_selector('#work-watch b',state='hidden')
            observer.click('.watch-dialog header button')
            observer.click('[data-warning]')
            observer.wait_for_selector('.watch-msg')
            self.assertEqual(observer.locator('.watch-msg').count(),1)
            with worker.expect_response('**/api/work/shift') as saved:
                worker.locator('.watch-dialog section button').first.click()
            self.assertEqual(saved.value.json()['phase'],'break')
            self.assertFalse(errors)
            browser.close()
