"""Landscape preference, report fullscreen and APK export bridge in a real browser.

The Android shell is simulated with a fake ``window.Capacitor`` exposing the
``AppShell`` plugin so we can assert the calls the web layer makes.
"""
import base64
import shutil
import threading
import unittest

from werkzeug.serving import make_server
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


FAKE_APP = """
window.__shell = {calls: [], files: {}};
const shell = {
  setOrientation: async o => { __shell.calls.push(['orientation', o.mode]); return {mode: o.mode}; },
  setImmersive: async o => { __shell.calls.push(['immersive', o.enabled]); return o; },
  fileBegin: async o => { const id = 'f' + Object.keys(__shell.files).length;
    __shell.files[id] = {name: o.name, mime: o.mime, parts: []}; return {id}; },
  fileAppend: async o => { __shell.files[o.id].parts.push(o.data); },
  fileFinish: async o => { __shell.files[o.id].done = true;
    return {saved: true, name: __shell.files[o.id].name, location: 'Download/' + __shell.files[o.id].name}; },
  fileAbort: async o => { __shell.files[o.id].aborted = true; },
};
window.Capacitor = {getPlatform: () => 'android', isNativePlatform: () => true,
  isPluginAvailable: n => n === 'AppShell', Plugins: {AppShell: shell, App: {
    addListener: async (name, handler) => {
      __shell[name] = handler;
      return {remove: () => delete __shell[name]};
    }
  }}};
"""


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class ScreenModeBrowser(unittest.TestCase):
    def test_landscape_fullscreen_and_exports(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            ids = {}
            for name, role in [('boss', 'team_admin'), ('worker', 'team_member')]:
                db.execute('INSERT INTO users(username,password_hash,role,team_creator_id) VALUES (?,?,?,?)',
                           (name, a.hash_password('sample123'), role, ids.get('boss')))
                ids[name] = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()['id']
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        errors = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))

            def login(name, app):
                ctx = browser.new_context(viewport={'width': 844, 'height': 390})
                if app:
                    ctx.add_init_script(FAKE_APP)
                page = ctx.new_page()
                page.set_default_timeout(5000)
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.route('https://**/*', lambda route: route.abort())
                page.goto(url + '/panel', wait_until='domcontentloaded')
                page.fill('#login-username', name)
                page.fill('#login-password', 'sample123')
                page.press('#login-password', 'Enter')
                page.locator('#main-layout').wait_for(state='visible')
                return page

            calls = lambda p: p.evaluate('__shell.calls')

            # team_admin in the APK: landscape by default, switchable and remembered.
            boss = login('boss', True)
            self.assertIn(['orientation', 'landscape'], calls(boss))
            orient = boss.locator('#orientation-btn')
            orient.wait_for(state='visible')
            self.assertEqual(orient.get_attribute('data-mode'), 'landscape')
            # Short landscape: sidebar becomes a drawer, content uses the full width.
            boss.locator('#menu-toggle').wait_for(state='visible')
            self.assertEqual(boss.evaluate("getComputedStyle(document.querySelector('.main-content')).marginLeft"), '0px')
            orient.click()
            self.assertEqual(orient.get_attribute('data-mode'), 'portrait')
            self.assertEqual(calls(boss)[-1], ['orientation', 'portrait'])
            orient.click()
            self.assertEqual(calls(boss)[-1], ['orientation', 'auto'])
            orient.click()
            self.assertEqual(calls(boss)[-1], ['orientation', 'landscape'])
            self.assertEqual(boss.evaluate("localStorage.getItem('sms_screen_orientation')"), 'landscape')

            # Fullscreen hides the chrome and toggles immersive mode.
            boss.click('#fullscreen-btn')
            self.assertTrue(boss.evaluate("document.body.classList.contains('report-fullscreen')"))
            self.assertFalse(boss.locator('.topbar').is_visible())
            self.assertEqual(calls(boss)[-1], ['immersive', True])
            boss.click('#fullscreen-exit')
            boss.locator('.topbar').wait_for(state='visible')
            self.assertEqual(calls(boss)[-1], ['immersive', False])

            boss.click('#fullscreen-btn')
            boss.evaluate('__shell.backButton()')
            boss.locator('.topbar').wait_for(state='visible')
            boss.wait_for_function("!__shell.backButton")
            self.assertEqual(calls(boss)[-1], ['immersive', False])

            # Blob downloads (revoked right after click) are streamed to the native plugin.
            boss.evaluate("""() => {
                const a = document.createElement('a');
                a.href = URL.createObjectURL(new Blob(['id,name\\n1,Ana\\n'], {type: 'text/csv'}));
                a.download = 'registros_sms.csv';
                a.click();
                URL.revokeObjectURL(a.href);
            }""")
            boss.wait_for_function("Object.values(__shell.files).some(f => f.done)")
            saved = boss.evaluate('Object.values(__shell.files)[0]')
            self.assertEqual(saved['name'], 'registros_sms.csv')
            self.assertEqual(saved['mime'], 'text/csv')
            self.assertEqual(b''.join(base64.b64decode(p) for p in saved['parts']), b'id,name\n1,Ana\n')
            boss.locator('.toast', has_text='Download/registros_sms.csv').wait_for()

            # The record export must wait for native storage, including late failures.
            path = '/api/sms/records/export?fixture=1'
            payload = b'a' * (768 * 1024) + b'end'
            def csv(route):
                route.fulfill(body=payload, content_type='text/csv',
                              headers={'X-Exported-Rows': '10', 'X-Total-Rows': '20',
                                       'X-Export-Truncated': '1'})
            boss.route(url + path, csv)
            boss.evaluate("""path => {
                window.exportBtn = document.createElement('button');
                Capacitor.Plugins.AppShell.fileFinish = () => new Promise((resolve, reject) => {
                    window.failSave = () => reject(new Error('storage full'));
                });
                window.pendingExport = downloadRecordsCsv(exportBtn, path);
            }""", path)
            boss.wait_for_function("typeof window.failSave === 'function'")
            self.assertTrue(boss.evaluate('exportBtn.disabled'))
            self.assertEqual(boss.locator('.toast', has_text='10 de 20').count(), 0)
            boss.evaluate('() => { failSave(); return pendingExport; }')
            boss.locator('.toast.error', has_text='storage full').wait_for()
            self.assertFalse(boss.evaluate('exportBtn.disabled'))
            failed = boss.evaluate('__shell.files.f1')
            self.assertTrue(failed['aborted'])
            self.assertEqual(len(failed['parts']), 2)
            self.assertEqual(b''.join(map(base64.b64decode, failed['parts'])), payload)
            boss.evaluate("""path => {
                Capacitor.Plugins.AppShell.fileFinish = async () => ({saved: true, location: 'Download/test.csv'});
                return downloadRecordsCsv(exportBtn, path);
            }""", path)
            boss.locator('.toast', has_text='Download/test.csv').wait_for()
            boss.locator('.toast', has_text='10 de 20').wait_for()

            # An older APK must show only the update instruction, never a success.
            boss.route(url + '/api/admin/export-teams*', lambda route: route.fulfill(body=b'xlsx'))
            boss.evaluate("""async () => {
                await loadPage('reports');
                Capacitor.isPluginAvailable = () => false;
                await exportAllTeamsStats(exportBtn);
            }""")
            boss.locator('.toast.error', has_text='Actualiza la app Android').wait_for()
            self.assertEqual(boss.locator('.toast', has_text='Exportacion completada').count(), 0)
            self.assertFalse(boss.evaluate('exportBtn.disabled'))
            boss.evaluate("Capacitor.isPluginAvailable = n => n === 'AppShell'")

            # Logging out releases the orientation lock.
            boss.evaluate('logout()')
            boss.locator('#login-username').wait_for(state='visible')
            self.assertEqual(calls(boss)[-1], ['orientation', 'auto'])

            # Regular members keep the free orientation and get no toggle.
            worker = login('worker', True)
            self.assertEqual(calls(worker)[-1], ['orientation', 'auto'])
            self.assertFalse(worker.locator('#orientation-btn').is_visible())

            # Plain browser: no orientation toggle, fullscreen still works and Escape exits.
            web = login('boss', False)
            self.assertFalse(web.locator('#orientation-btn').is_visible())
            web.click('#fullscreen-btn')
            self.assertTrue(web.evaluate("document.body.classList.contains('report-fullscreen')"))
            web.keyboard.press('Escape')
            web.locator('.topbar').wait_for(state='visible')
            web.route(url + path, csv)
            with web.expect_download() as download:
                web.evaluate('path => downloadRecordsCsv(null, path)', path)
            self.assertTrue(download.value.suggested_filename.startswith('registros_sms_'))
            self.assertEqual(download.value.path().read_bytes(), payload)
            browser.close()
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
