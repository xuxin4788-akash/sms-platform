import shutil
import threading
import unittest
from werkzeug.serving import make_server
from test_agent_extensions_policy import seed, sheet

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class ExtensionBrowser(unittest.TestCase):
    def test_defaults(self):
        import voice_test_util as fixture
        app = fixture.setup_db()
        self.addCleanup(fixture.teardown_db)
        seed(app)
        server = make_server('127.0.0.1',0,app.app,threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.route('https://**/*',lambda r:r.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/',wait_until='domcontentloaded')
            page.fill('#login-username','leader')
            page.fill('#login-password','sample123')
            page.press('#login-password','Enter')
            page.click('[data-page="users"]')
            page.click('[onclick="showAddUserModal()"]')
            single = page.locator('#modal-body [name=assign_extension]')
            page.select_option('#add-user-country','pe')
            expect(single).to_be_checked()
            expect(page.locator('#modal-body [role=status]')).to_contain_text('Disponibles 2')
            single.uncheck()
            page.select_option('#add-user-country','mx')
            expect(single).not_to_be_checked()
            page.evaluate('hideModal()')
            page.click('[onclick="showBulkCreateModal()"]')
            bulk = page.locator('#bulk-assign-ext')
            page.fill('#bulk-users-text','first,,,pe\nsecond,,,mx\nthird,,,mx')
            expect(bulk).to_be_checked()
            self.assertFalse(bulk.evaluate('e=>e.checkValidity()'))
            bulk.uncheck()
            self.assertTrue(bulk.evaluate('e=>e.checkValidity()'))
            page.evaluate('hideModal()')
            page.click('[onclick="showBulkImportModal()"]')
            page.select_option('#bulk-import-country','pe')
            page.set_input_files('#bulk-import-file',dict(name='agents.xlsx',
                mimeType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                buffer=sheet('mx','','mx')[0].getvalue()))
            check = page.locator('#bulk-import-assign-ext')
            expect(page.locator('#modal-body [role=status]')).to_contain_text('Faltan extensiones')
            expect(check).to_be_checked()
            self.assertFalse(check.evaluate('e=>e.checkValidity()'))
            check.uncheck()
            self.assertTrue(check.evaluate('e=>e.form.checkValidity()'))
            self.assertFalse(errors,errors)
            browser.close()
