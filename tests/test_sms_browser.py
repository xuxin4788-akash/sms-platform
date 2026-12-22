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
    def setUp(self):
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
        self.server = server

    def test_role_form_and_quick_sms_backdrops(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(7000)
            page.route('https://**/*', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{self.server.server_port}/login')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            page.click('[data-page="role-permissions"]')
            overlay = page.locator('#modal-overlay')
            role = page.locator('#modal-body input[name=role]')

            def drag_out(field, backdrop):
                rect = field.bounding_box()
                y = rect['y'] + rect['height'] / 2
                self.assertEqual(page.evaluate('y => document.elementFromPoint(8, y).id', y), backdrop)
                page.mouse.move(rect['x'] + 90, y)
                page.mouse.down()
                page.mouse.move(8, y, steps=10)
                page.mouse.up()

            page.click('#role-create')
            role.fill('modal_test')
            drag_out(role, 'modal-overlay')
            self.assertTrue(overlay.is_visible())
            page.mouse.click(8, 100)
            self.assertTrue(overlay.is_visible())
            self.assertEqual(role.input_value(), 'modal_test')
            overlay.get_by_text('Cancelar', exact=True).click()
            overlay.wait_for(state='hidden')
            page.click('#role-create')
            overlay.locator('.modal-close').click()
            overlay.wait_for(state='hidden')
            page.click('#role-create')
            role.fill('modal_test')
            page.fill('#modal-body input[name=label]', 'Modal Test')
            with page.expect_response(lambda r: r.url.endswith('/api/role-permissions')
                                      and r.request.method == 'POST') as created:
                overlay.locator('button[type=submit]').click()
            self.assertTrue(created.value.ok)
            overlay.wait_for(state='hidden')
            page.locator('.role-switch').get_by_text('Modal Test', exact=True).wait_for()

            page.evaluate('openQuickSms()')
            sms = page.locator('#quick-sms-content')
            sms.fill('draft text')
            drag_out(sms, 'quick-sms-overlay')
            self.assertTrue(sms.is_visible())
            self.assertEqual(sms.input_value(), 'draft text')
            page.mouse.click(8, 100)
            sms.wait_for(state='hidden')
            browser.close()

    def test_review(self):
        server = self.server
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

    def test_lazy_routes_and_shared_send_guard(self):
        server = self.server
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on('pageerror',lambda e: errors.append(str(e)))
            page.route('https://**/*', lambda route: route.abort())
            modules, previews, sends = [], [], []
            page.on('request', lambda r: modules.append(r.url) if '/pages/' in r.url else None)

            def preview_only(route):
                payload = route.request.post_data_json
                if payload.get('preview'):
                    previews.append(payload['phones'])
                    route.continue_()
                else:
                    sends.append(payload)
                    route.abort()

            page.route('**/api/sms/send', preview_only)
            base = f'http://127.0.0.1:{server.server_port}'
            page.goto(base + '/', wait_until='domcontentloaded')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            page.wait_for_selector('[data-page="users"]')
            version = page.locator('html').get_attribute('data-asset-version')
            sms = base + '/static/js/pages/sms.js?v=' + version
            records = base + '/static/js/pages/records.js?v=' + version
            self.assertNotIn(sms, modules)
            self.assertNotIn(records, modules)
            for name, selector in [('records', 'h1'), ('content-search', '.search-input'),
                                   ('activity', 'input[type=date]'), ('records', 'h1')]:
                page.evaluate('name => navigateTo(name)', name)
                page.wait_for_selector('#page-content ' + selector)
            self.assertEqual(modules.count(records), 1)
            self.assertNotIn(sms, modules)
            page.evaluate("openQuickSms('5512345678')")
            page.fill('#quick-sms-content', 'hola')
            page.evaluate('closeQuickSms()')
            for name, selector in [('send', '#btn-send-sms'), ('templates', '#template-search'),
                                   ('send', '#btn-send-sms')]:
                page.evaluate('name => navigateTo(name)', name)
                page.wait_for_selector(selector)
            self.assertEqual(modules.count(sms), 1)
            page.fill('#phone-input', '5512345678')
            page.click('#phone-add-btn')
            page.fill('#send-content', 'hola')
            page.evaluate("""() => {
                openQuickSms('5512345679');
                document.getElementById('quick-sms-content').value = 'otra';
                handleSendSMS();
                submitQuickSms();
            }""")
            close = page.locator('dialog.sms-check [data-action=close]')
            close.click()
            page.wait_for_selector('#btn-send-sms:enabled')
            self.assertEqual(previews, [['5512345678']])
            page.goto('about:blank')
            page.goto(base + '/panel#/quick-send-embed', wait_until='domcontentloaded')
            page.fill('#quick-phone-input', '5512345679')
            page.fill('#quick-content', 'hola')
            page.evaluate('() => { quickAddManual(); submitQuickSend(); submitQuickSend(); }')
            close.click()
            page.wait_for_selector('#quick-send-btn:enabled')
            self.assertEqual(previews, [['5512345678'], ['5512345679']])
            self.assertEqual(sends, [])
            self.assertEqual(errors, [])
            browser.close()
