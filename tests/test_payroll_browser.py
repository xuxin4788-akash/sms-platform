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
        from unittest.mock import patch
        from datetime import date

        clock = patch('payroll.calc.today', return_value=date(2026, 1, 8))
        clock.start()
        self.addCleanup(clock.stop)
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
                entry = 'empleado' if name in ('ve','bo') else 'login'
                p.goto(f'http://127.0.0.1:{server.server_port}/{entry}')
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

            rows = p.locator('[data-grid] tbody tr')
            expect(rows).to_have_count(2)
            requests = []
            p.on('request', lambda r: requests.append(r.url) if '/api/payroll/report?' in r.url else None)
            p.fill('[data-filter] [name=q]', 'VE-001')
            expect(rows).to_have_count(1)
            expect(p.locator('[data-kpis]')).to_contain_text('0 BOB')
            p.select_option('[data-filter] [name=country]', 'bo')
            expect(rows).to_have_count(0)
            p.select_option('[data-filter] [name=country]', '')
            p.fill('[data-filter] [name=q]', '')
            expect(rows).to_have_count(2)
            self.assertEqual(requests, [])
            click('settings')
            p.fill('dialog [name=points]', '1.5')
            p.fill('dialog [name=first]', '10')
            save()
            click('configs')
            p.fill('dialog [name=points]', '8')
            p.fill('dialog [name=base]', '560')
            save()
            click('rates')
            expect(p.locator('dialog [name=stage_id] option').last).to_have_text('AC · S1')
            p.fill('[name=effective_from]', '2026-01-01')
            p.fill('[name=rate]', '10.000001')
            save()
            expect(p.locator('[name=period] option')).to_have_count(26)
            row = p.locator('[data-grid] tr').filter(has_text='ve-001')
            row.locator('[data-op^=details]').click()
            day = p.locator('dialog [data-day="2026-01-06"]')
            expect(day).to_have_value('pending')
            day.select_option('half')
            expect(p.locator('dialog [name=custom]')).to_have_value('5')
            p.locator('dialog').last.locator('button[type=submit]').click()
            expect(p.locator('[data-op=half-2026-01-06]')).to_be_visible()
            expect(p.locator('dialog')).to_contain_text('15.000011 USDT')
            p.fill('dialog [name=amount]', '2')
            p.fill('dialog [name=reason]', '=Travel')
            p.click('dialog button[type=submit]')
            expect(p.locator('dialog')).to_contain_text('17.000011 USDT')
            p.click('dialog [data-op=close]')
            p.select_option('.payroll [name=cycle]', 'semimonthly')
            expect(p.locator('[name=period]')).to_have_value('2026-01-H1')
            expect(row).to_contain_text('17.000011 USDT')
            with p.expect_download() as dl:
                click('export')
            self.assertIn('2026-01-H1', dl.value.suggested_filename)
            click('groups')
            expect(p.locator('[data-grid]')).to_contain_text('BOB')
            for cc, currency in [('ve', 'USDT'), ('bo', 'BOB')]:
                q = login(cc)
                expect(q.locator('.payroll [data-days]')).to_contain_text(currency)
                if cc == 've':
                    expect(q.locator('.payroll [data-days]')).to_contain_text('=Travel')
                    expect(q.locator('.payroll [data-days]')).to_contain_text('Media jornada · ausencia con base ajustable')
                q.click('.payroll [data-op=previous]')
                expect(q.locator('.payroll [name=period]')).to_have_value('2026-W01')
                q.close()
            click('employees')
            row.locator('[data-op^=details]').click()
            p.on('dialog', lambda d: d.accept())
            p.click('dialog [data-op^=void-]')
            expect(p.locator('dialog')).not_to_contain_text('=Travel')
            p.click('dialog [data-op=close]')
            rows = p.locator('[data-grid] tbody tr')
            expect(rows).to_have_count(2)
            requests = []
            p.on('request', lambda r: requests.append(r.url) if '/api/payroll/report?' in r.url else None)
            p.fill('[data-filter] [name=q]', 'VE-001')
            expect(rows).to_have_count(1)
            expect(p.locator('[data-kpis]')).to_contain_text('0 BOB')
            p.select_option('[data-filter] [name=country]', 'bo')
            expect(rows).to_have_count(0)
            p.select_option('[data-filter] [name=country]', '')
            p.fill('[data-filter] [name=q]', '')
            expect(rows).to_have_count(2)
            self.assertEqual(requests, [])
            row.locator('[data-op^=details]').click()
            p.click('[data-op=rank-2026-01-05-top1]')
            expect(p.locator('dialog [data-days]')).to_contain_text('Top1 · Externo · 10')
            p.click('[data-op=mark-2026-01-05]')
            p.fill('dialog [name=acta]','0.5')
            p.select_option('dialog [name=attendance]','off')
            p.click('dialog [name=acta] >> xpath=ancestor::form//button[@type="submit"]')
            expect(p.locator('dialog [data-days]')).to_contain_text('Libre')
            p.click('dialog [data-op=close]')
            click('groups')
            expect(p.locator('[data-grid]')).to_contain_text('Base del líder')
            click('configs')
            expect(p.locator('dialog')).to_contain_text('Base mensual')
            p.select_option('dialog [name=cycle_type]', 'weekly')
            expect(p.locator('dialog')).to_contain_text('Base semanal')
            p.select_option('dialog [name=cycle_type]', 'semimonthly')
            p.select_option('dialog [name=pay_mode]', 'protected')
            expect(p.locator('dialog [name=points]')).to_be_disabled()
            expect(p.locator('dialog [name=points]')).to_have_value('')
            p.fill('dialog [name=effective_from]', '2026-01-01')
            p.fill('dialog [name=base]', '600')
            save()
            protected = rows.filter(has_text='Protección por días')
            expect(protected).to_contain_text('174.193548')
            protected.locator('[data-op^=attendance-]').click()
            expect(p.locator('[data-lead-day="2026-01-09"]')).to_be_disabled()
            p.select_option('[data-lead-day="2026-01-08"]', 'half')
            expect(protected).to_contain_text('164.516129')
            expect(protected).to_contain_text('8.5 / 31')
            p.click('dialog [data-op=close]')
            with p.expect_download() as dl:
                click('export')
            self.assertTrue(dl.value.suggested_filename.endswith('.xlsx'))
            self.assertTrue(dl.value.path().read_bytes().startswith(b'PK'))
            click('rates')
            expect(p.locator('dialog [name=stage_id] option').last).to_have_text('AC · S1')
            p.click('[data-op=import]')
            with p.expect_download() as dl:
                p.click('[data-template]')
            self.assertTrue(dl.value.path().read_bytes().startswith(b'PK'))
            browser.close()
