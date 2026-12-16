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
        team = seed(app)
        with app.app.app_context():
            db = app.get_db()
            db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                       ('{"voice":true,"manage":true,"cross":false,"voice_countries":["mx","pe","ar"],"sms_countries":["mx","pe"]}',team))
            db.execute("INSERT INTO extensions(country,extnumber) VALUES ('ar','9001')")
            db.commit()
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
            page.route('**/api/user-categories',lambda route:route.fulfill(status=503,json={'error':'offline'}),times=1)
            page.click('[onclick="showAddUserModal()"]')
            expect(page.locator('#modal-body [role=alert]')).to_contain_text('Error al cargar')
            page.evaluate('hideModal()')
            page.click('[onclick="showAddUserModal()"]')
            expect(page.locator('#user-category')).to_be_visible()
            single = page.locator('#modal-body [name=assign_extension]')
            page.evaluate('refreshManagerMenu()')
            expect(single).to_be_disabled()
            self.assertEqual(page.locator('#add-user-country').input_value(),'')
            page.select_option('#add-user-country','ar')
            expect(single).to_be_enabled(timeout=1000)
            expect(single).to_be_checked()
            expect(page.locator('#modal-body [role=status]')).to_contain_text('AR · Disponibles 1')
            page.select_option('#add-user-country','pe')
            expect(single).to_be_checked()
            expect(page.locator('#modal-body [role=status]')).to_contain_text('Disponibles 2')
            single.uncheck()
            page.evaluate('refreshManagerMenu()')
            expect(single).not_to_be_checked()
            page.select_option('#add-user-country','mx')
            expect(single).not_to_be_checked()
            page.evaluate('hideModal()')
            page.click('[onclick="showBulkCreateModal()"]')
            self.assertEqual(page.locator('[onclick="showBulkImportModal()"]').count(),0)
            page.wait_for_selector('#modal-body #bulk-import-file:visible')
            self.assertEqual(page.locator('#modal-body #bulk-import-file').count(),1)
            bulk = page.locator('#bulk-assign-ext')
            page.fill('#bulk-users-text','first,,,pe\nsecond,,,mx\nthird,,,mx')
            page.evaluate('refreshManagerMenu()')
            expect(bulk).to_be_checked()
            self.assertFalse(bulk.evaluate('e=>e.checkValidity()'))
            bulk.uncheck()
            self.assertTrue(bulk.evaluate('e=>e.checkValidity()'))
            page.select_option('#bulk-country','ar')
            upload = dict(name='agents.xlsx',mimeType='application/octet-stream',buffer=sheet('ar')[0].getvalue())
            page.set_input_files('#bulk-import-file',upload)
            expect(page.locator('#bulk-users-text')).to_be_hidden()
            expect(page.locator('#user-category')).to_be_visible()
            expect(page.locator('#modal-body [role=status]')).to_contain_text('AR · Disponibles 1')
            expect(bulk).not_to_be_checked()
            page.click('#bulk-remove-file')
            expect(page.locator('#bulk-users-text')).to_have_value('first,,,pe\nsecond,,,mx\nthird,,,mx')
            page.set_input_files('#bulk-import-file',upload)
            expect(page.locator('#modal-body [role=status]')).to_contain_text('AR · Disponibles 1')
            bulk.check()
            with page.expect_response('**/api/users/bulk-import') as response:
                page.click('#bulk-create-submit')
            self.assertEqual(response.value.json()['created_count'],1)
            with app.app.app_context():
                owner = app.get_db().execute("SELECT username FROM users WHERE extnumber='9001'").fetchone()
                self.assertEqual(owner['username'],'xls0')
            page.evaluate('hideModal()')
            page.click('[onclick="showBulkCreateModal()"]')
            page.select_option('#bulk-country','pe')
            page.set_input_files('#bulk-import-file',dict(name='agents.xlsx',
                mimeType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                buffer=sheet('mx','','mx')[0].getvalue()))
            check = page.locator('#bulk-assign-ext')
            expect(page.locator('#modal-body [role=status]')).to_contain_text('Faltan extensiones')
            page.evaluate('refreshManagerMenu()')
            expect(check).to_be_checked()
            self.assertFalse(check.evaluate('e=>e.checkValidity()'))
            check.uncheck()
            self.assertTrue(check.evaluate('e=>e.form.checkValidity()'))
            # Losing account management must also remove phone delegation.
            with app.app.app_context():
                db = app.get_db()
                db.execute("UPDATE business_access SET settings=? WHERE uid=?",
                           ('{"manage":false,"voice":true,"voice_countries":["mx","pe","ar"]}',team))
                db.commit()
            page.evaluate('refreshManagerMenu()')
            expect(check).to_be_disabled()
            expect(page.locator('#modal-body [role=status]')).to_contain_text('Sin permiso')
            self.assertFalse(errors,errors)
            browser.close()
