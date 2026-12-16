"""End-to-end SMS preview on isolated SQLite accounts."""
import shutil
import threading
import unittest



from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class SmsBrowser(unittest.TestCase):
    def test_review(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (a.hash_password('sample123'),))
            db.execute("UPDATE sms_api_configs SET domain='test.invalid',spid='test',api_pwd='test',is_active=1 WHERE lower(country)='mx'")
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
            page.on('pageerror',lambda e: errors.append(str(e)))
            page.route('https://**/*', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')

            page.wait_for_selector('[data-page="users"]')
            page.evaluate('''()=>{window.result=reviewSms(['0445512345678','+525512345678','x'],'hola',[])}''')
            dialog=page.locator('dialog.sms-check')
            dialog.locator('tbody tr').first.wait_for()
            self.assertEqual(dialog.locator('tbody tr').count(),3)
            with page.expect_download() as download:
                dialog.locator('[data-action=export]').click()
            self.assertIn('x',download.value.path().read_text())
            dialog.locator('input').last.fill('5512345679')
            self.assertTrue(dialog.locator('[data-action=send]').is_disabled())
            dialog.locator('[data-action=review]').click()
            dialog.locator('[data-action=send]').click()
            self.assertEqual(page.evaluate('window.result')['numbers'],['+525512345678','+525512345679'])
            page.evaluate('''()=>renderUnifiedConfig(document.getElementById('page-content'))''')
            panel=page.locator('#sms-audit')
            panel.locator('.badge').first.wait_for()
            self.assertIn('test.invalid',page.locator('input[name="domain"]').first.input_value())
            self.assertNotIn('test.invalid',panel.inner_text())
            with page.expect_response('**/api/config/sms/reconciliation?*') as event:
                panel.locator('button').click()
            self.assertTrue(event.value.ok)
            for prefix, sample in [('+51', '912345678'), ('+52', '5512345678')]:
                page.evaluate('prefix => { state.user.team_country_code = prefix; showBatchImportModal(); }', prefix)
                self.assertEqual(page.locator('#batch-phones').get_attribute('placeholder'), prefix + sample + '\n' + sample)
                page.evaluate('hideModal()')
                page.evaluate('openQuickSms()')
                self.assertIn(prefix, page.locator('#quick-sms-phone').get_attribute('placeholder'))
                page.evaluate('closeQuickSms()')
            self.assertFalse(errors)
            browser.close()
