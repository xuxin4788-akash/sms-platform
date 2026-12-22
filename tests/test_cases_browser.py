"""Exercise the lazy import workspace on a disposable local database."""

import shutil
import threading
import unittest

from werkzeug.serving import make_server
from cases import schema

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires local Chromium')
class CasesBrowser(unittest.TestCase):
    def test_import(self):
        import voice_test_util as V

        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            schema.init(db)
            pw = a.hash_password('sample123')
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (pw,))
            db.execute(
                "INSERT INTO users(username,role,password_hash) VALUES ('owner','team_admin',?)", (pw,)
            )
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                SELECT 'p','N123','Example',id,1,id,'2024-01-01' FROM users WHERE username='owner'"""
            )
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=shutil.which('chromium'))

            def login(name):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.route('https://**/*', lambda route: route.abort())
                page.goto(f'http://127.0.0.1:{server.server_port}/login')
                page.fill('#login-username', name)
                page.fill('#login-password', 'sample123')
                page.press('#login-password', 'Enter')
                page.wait_for_selector('.topbar')
                return page

            closed = login('owner')
            expect(closed.locator('#cases-home')).to_be_hidden()
            closed.close()
            p = login('admin')
            p.click('#cases-home')
            p.select_option('.topbar .language-picker', 'zh')
            expect(p.locator('.case-panel h1')).to_have_text('导入与规则')
            p.select_option('.topbar .language-picker', 'es')
            for key, value in dict(name='Demo', country='MX', currency='MXN', code='T1').items():
                p.fill('.case-panel [name=' + key + ']', value)
            p.click('.case-panel form button')
            p.wait_for_selector('[data-action=toggle]')
            p.click('[data-id=upload]')
            p.set_input_files(
                '.case-panel input[type=file]',
                dict(name='test.csv', mimeType='text/csv', buffer=b'caso,principal,agente\nA,42,missing'),
            )
            p.click('.case-panel form button')
            p.click('[data-action=draft]')
            expect(p.locator('.case-panel output')).to_have_text('Regla válida')
            p.fill('.case-panel input[name=name]', 'Mapping')
            p.click('.case-panel form button.selected')
            p.click('[data-action=activate]')
            expect(p.locator('.case-panel tbody')).to_contain_text('Activo')
            p.click('[data-id=upload]')
            p.set_input_files(
                '.case-panel input[type=file]',
                dict(name='test.csv', mimeType='text/csv', buffer=b'caso,principal,agente\nA,42,missing'),
            )
            p.click('.case-panel form button')
            p.click('[data-action=commit]')
            p.click('[data-action=detail]')
            p.once('dialog', lambda d: d.accept('N123'))
            p.click('[data-action=resolve]')
            expect(p.locator('.case-panel section')).to_contain_text('Resuelto')
            p.once('dialog', lambda d: d.accept('test'))
            p.click('[data-action=void]')
            expect(p.locator('.case-panel article')).to_contain_text('Anulado')
            browser.close()
