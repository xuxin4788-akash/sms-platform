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
            p.click('[data-id=priority]')
            panel=p.locator('.case-panel')
            expect(panel.locator('tbody')).to_contain_text('42.00')
            expect(panel.locator('section')).to_contain_text('Configure una regla de prioridad')
            panel.locator('[name=staff_profile_id]').select_option('p')
            panel.locator('form button').click()
            expect(panel.locator('tbody')).to_contain_text('Example')
            p.select_option('.topbar .language-picker','zh')
            expect(panel.locator('[data-id=priority]')).to_have_text('催收优先级')
            expect(panel.locator('thead')).to_contain_text('剩余应还')
            p.click('[data-id=performance]')
            expect(panel.locator('section')).to_contain_text('未启用奖金规则')
            expect(panel.locator('tbody')).to_contain_text('N123')
            expect(panel.locator('[data-id=performance]')).to_have_text('业绩与奖金试算')
            with p.expect_download() as download:
                panel.locator('a[download]').click()
            self.assertIn('N123',download.value.path().read_text(encoding='utf-8-sig'))
            panel.locator('[name=group_by]').select_option('lead')
            panel.locator('form button').click()
            expect(panel.locator('section')).to_contain_text('未匹配金额')
            p.select_option('.topbar .language-picker','es')
            expect(panel.locator('thead')).to_contain_text('Bono estimado')
            p.click('[data-id=history]')
            p.once('dialog', lambda d: d.accept('test'))
            p.click('[data-action=void]')
            expect(p.locator('.case-panel article')).to_contain_text('Anulado')
            browser.close()
