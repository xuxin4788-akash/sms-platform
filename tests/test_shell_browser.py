"""Check the dashboard, role settings and report chunks on an isolated account."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class ShellBrowser(unittest.TestCase):
    def test_report_and_config_routes(self):
        import voice_test_util as fixture
        app = fixture.setup_db().app
        self.addCleanup(fixture.teardown_db)
        with app.app_context():
            db = fixture.A.get_db()
            db.execute("""INSERT INTO contacts(name,phone,created_by,next_follow_up_at)
                          SELECT 'sample','123',id,'2026-12-15 12:00:00' FROM users WHERE username='admin'""")
            db.commit()
        server = make_server('127.0.0.1', 0, app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(6000)
            modules, errors = [], []
            page.on('request', lambda req: modules.append(req.url) if '/pages/' in req.url else None)
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            page.route('https://**/*', lambda route: route.abort())
            response = page.goto(base + '/login', wait_until='domcontentloaded')
            self.assertEqual(response.headers['cache-control'], 'no-cache, no-store, must-revalidate')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'admin123')
            page.press('#login-password', 'Enter')
            page.wait_for_selector('#main-layout')
            card = page.locator('#page-content .stat-card', has_text='Promesas')
            self.assertEqual(card.locator('.stat-value').inner_text(), '1')
            version = page.locator('html').get_attribute('data-asset-version')
            self.assertEqual(modules, [])
            self.assertEqual(page.evaluate('voiceCdrClock(1162440)'), '322:54:00')
            for route, selector in [('all-teams', 'input[type=date]'), ('team-stats', 'canvas'),
                                    ('work-quality', 'input[type=date]'), ('role-permissions', '#role-create'),
                                    ('team-api-select', '#global-email-daily-limit'),
                                    ('retention', '#retention-cats-card'), ('ai-assist', '#ai-send-btn'),
                                    ('my-account', 'input[type=date]')]:
                with self.subTest(route=route):
                    page.evaluate('name => navigateTo(name)', route)
                    page.wait_for_selector('#page-content ' + selector, state='attached')
            self.assertEqual(modules, [f'{base}/static/js/pages/{name}.js?v={version}'
                                       for name in ('reports', 'config')])
            self.assertFalse(errors)
            browser.close()
