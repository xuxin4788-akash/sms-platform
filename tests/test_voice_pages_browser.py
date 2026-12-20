"""Voice page isolation and operator timestamps on isolated SQLite accounts."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class VoicePages(unittest.TestCase):
    def test_lazy_routes_keep_ve_time(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (a.hash_password('sample123'),))
            db.execute("INSERT INTO voice_configs(name,country) VALUES('QA','mx') ON CONFLICT(country) DO NOTHING")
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
            modules = []
            page.on('request', lambda r: modules.append(r.url) if '/pages/' in r.url else None)
            page.on('pageerror', lambda e: errors.append(str(e)))

            page.route('https://**/*', lambda route: route.abort())
            local = '2026-12-20 00:15:00'
            data = dict(country='mx', records=[dict(inicio=local)], total=1, rows=[])
            page.route('**/api/admin/voice/**', lambda route: route.fulfill(json=data))
            origin = f'http://127.0.0.1:{server.server_port}'
            page.goto(origin + '/', wait_until='domcontentloaded')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            page.wait_for_selector('[data-page="users"]')
            version = page.locator('html').get_attribute('data-asset-version')
            def loads(name):
                return modules.count(f'{origin}/static/js/pages/{name}.js?v={version}')

            self.assertEqual((loads('extensions'), loads('voice')), (0, 0))
            for route, selector in [
                ('extensions', '#ext-upload-btn'),
                ('extension-stats', '#extension-summary-body .stat-num'),
                ('voice-cdr', '#voice-cdr-export-btn'),
                ('voice-cdr-stats', '#voice-cdr-stats-export-btn'),
                ('voice-monitor', '#page-content h1'),
                ('voice-config', '[data-vc-id]'),
                ('api-config', '[data-vc-id]'),
                ('voice-cdr', '#voice-cdr-export-btn'),
            ]:
                page.evaluate('route => navigateTo(route)', route)
                page.wait_for_selector(selector, state='attached')
                if route == 'extension-stats':
                    self.assertEqual(loads('voice'), 0)
                if route == 'voice-cdr':
                    self.assertIn(local, page.locator('#page-content').inner_text())
                self.assertEqual(errors, [], route)
            self.assertEqual((loads('extensions'), loads('voice'), loads('voice-filters')), (1, 1, 1))
            browser.close()
