"""Exercise payroll and employee receipts on a disposable local database."""

import shutil
import threading
import unittest

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Chromium')
class PayrollBrowser(unittest.TestCase):
    def test_payroll(self):
        import voice_test_util as V
        from test_payroll_policy import seed

        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        ids = seed(a)
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=shutil.which('chromium'))

            def login(name):
                p = browser.new_page()
                p.set_default_timeout(5500)
                p.on("pageerror", lambda e: print(str(e)[:160]))
                p.route('https://**/*', lambda route: route.abort())
                p.goto(f'http://127.0.0.1:{server.server_port}/login')
                p.fill('#login-username', name)
                p.fill('#login-password', 'Sample123!')
                p.press('#login-password', 'Enter')
                p.wait_for_selector('.topbar')
                return p

            p = login('admin')
            p.click('#payroll-home')
            p.select_option('[data-team]', str(ids['boss']))
            p.select_option('.topbar .language-picker', 'zh')
            expect(p.locator('.payroll h1')).to_have_text('工资与奖金')
            p.select_option('.topbar .language-picker', 'es')
            expect(p.locator('.payroll h1')).to_have_text('Nómina y bonos')

            def click(action):
                p.click('.payroll [data-op="' + action + '"]')

            def save():
                p.click('dialog[open] button[type=submit]')
                expect(p.locator('dialog[open]')).to_have_count(0)

            click('rates')
            p.fill('[name=effective_from]', '2026-01-01')
            p.fill('[name=rate]', '10.000001')
            save()
            expect(p.locator('[data-op=fx]')).to_have_count(0)
            click('new')
            p.fill('dialog [name=date_from]', '2026-01-05')
            p.fill('dialog [name=date_to]', '2026-01-11')
            save()
            row = p.locator('[data-grid] tr').filter(has_text='ve-001')
            row.locator('[data-op=details]').click()
            p.select_option('dialog [name="2026-01-06"]', 'half')
            p.fill('dialog [name=allowance]', '2')
            expect(p.locator('dialog output')).to_have_text('17.000021 USDT')
            save()
            expect(row).to_contain_text('17.000021 USDT')
            p.locator('[data-grid] tr').filter(has_text='bo-001').locator('input').check()
            row.locator('input').check()
            click('verify')
            expect(row).to_contain_text('Verificado')
            p.on('dialog', lambda d: d.accept())
            row.locator('input').check()
            click('pay')
            expect(row).to_contain_text('Pagado')
            with p.expect_download() as dl:
                click('export')
            self.assertTrue(dl.value.path().read_bytes().startswith(b'PK'))
            click('groups')
            expect(p.locator('[data-grid]')).to_contain_text('BOB')
            for cc, currency in [('ve', 'USDT'), ('bo', 'BOB')]:
                q = login(cc)
                q.click('.payroll button')
                expect(q.locator('dialog[open]')).to_contain_text(currency)
                expect(q.locator('dialog[open]')).to_contain_text('S1')
                hit = q.locator('dialog details').first
                hit.locator('summary').click()
                expect(hit).to_contain_text('0.00001 USDT' if cc == 've' else '0.000013 BOB')
                expect(hit).to_contain_text('MXN')
                expect(hit).to_contain_text('>= 1')
                q.close()
            browser.close()
