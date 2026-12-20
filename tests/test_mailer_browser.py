"""Lazy mail pages and paused sending on isolated SQLite accounts."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class MailBrowser(unittest.TestCase):
    def test_paused_mail_navigation(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (a.hash_password('sample123'),))
            db.execute("DELETE FROM email_config")
            db.execute("INSERT INTO email_config(provider,is_active) VALUES ('ses',false)")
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
            page.on('request', lambda r: modules.append(r.url) if '/pages/email.js' in r.url else None)
            page.on('pageerror', lambda e: errors.append(str(e)))

            def check_response(response):
                if '/api/email/' in response.url or '/api/config/email' in response.url:
                    if response.status >= 400 or response.request.method != 'GET':
                        errors.append((response.request.method, response.url, response.status))

            page.on('response', check_response)
            page.route('https://**/*', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            page.wait_for_selector('[data-page="users"]')
            self.assertEqual(modules, [])
            for route, selector in [
                ('email', '#email-send-btn[data-paused="1"]:disabled'),
                ('email-records', '#email-records-body'),
                ('email-records-team', '#email-records-body'),
                ('email-replies', '#email-replies-search'),
                ('email-config', '#em-freq-limit'),
                ('email-senders', '#es-app'),
                ('email-pricing', '#ep-price'),
                ('api-config', '#unified-email-body #em-provider'),
                ('email', '#email-send-btn[data-paused="1"]:disabled'),
            ]:
                page.evaluate('route => navigateTo(route)', route)
                page.wait_for_selector(selector, state='attached')
                self.assertEqual(errors, [], route)
                if route == 'email':
                    self.assertTrue(page.evaluate("typeof handleSendEmail === 'function'"))
            version = page.locator('html').get_attribute('data-asset-version')
            self.assertEqual(modules, [f'http://127.0.0.1:{server.server_port}/static/js/pages/email.js?v={version}'])
            browser.close()
