"""Users filter regression. Uses a disposable SQLite database and local Chromium."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class UserFilters(unittest.TestCase):
    def test_role_and_search(self):
        import voice_test_util as V
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            password = a.hash_password('sample123')
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (password,))
            for name in ('leader', 'other'):
                db.execute("INSERT INTO users(username,password_hash,role,country) VALUES (?,?,'team_admin','mx')",
                           (name, password))
            for name, role, team in [('worker', 'team_member', 'leader'), ('observer', 'data_agent', 'leader'),
                                     ('outside', 'data_agent', 'other')]:
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id)
                              SELECT ?,?,?,id FROM users WHERE username=?""", (name, password, role, team))
            db.execute('''INSERT INTO business_access(uid,team_id,settings)
                SELECT id,id,? FROM users WHERE username='leader' ''',
                ('{"manage":false,"create":false,"create_data":true,"export":false,"voice":false}',))
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            for username in ('admin', 'leader'):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
                page.fill('#login-username', username)
                page.fill('#login-password', 'sample123')
                page.press('#login-password', 'Enter')
                page.click('[data-page="users"]')
                role = page.locator('#user-role-filter')
                names = page.locator('#page-content tbody strong')
                search = page.locator('#user-search')
                initial = 5 if username == 'admin' else 2
                expect(names).to_have_count(initial)
                role.select_option('data_agent')
                expect(names).to_have_count(2 if username == 'admin' else 1)
                expect(role).to_have_value('data_agent')
                search.fill('worker')
                expect(page.locator('#page-content tbody')).to_have_text('Sin usuarios')
                expect(search).to_be_focused()
                role.select_option('team_member')
                expect(names).to_have_text(['worker'])
                expect(search).to_have_value('worker')
                search.fill('')
                role.select_option('')
                expect(names).to_have_count(initial)
                if username == 'admin':
                    role.select_option('team_admin')
                    expect(names).to_have_count(2)
                    page.get_by_text('Control operativo',exact=True).click()
                    expect(page.locator('#page-content tbody')).to_contain_text('worker')
                    page.locator('select[name=view]').select_option('channels')
                    expect(page.locator('#page-content tbody')).to_contain_text('Infinity')
                    page.locator('select[name=view]').select_option('audit')
                    expect(page.locator('#page-content section')).to_contain_text('Página 1')
                    page.locator('#ops-back').click()
                    expect(names).to_have_count(initial)
                else:
                    expect(page.get_by_text('Control operativo',exact=True)).to_have_count(0)
                    expect(page.get_by_text('Creacion Masiva', exact=True)).not_to_be_visible()
                    expect(page.locator('button[onclick="exportUsers()"]')).not_to_be_visible()
                    expect(page.locator('.user-row-check')).to_have_count(0)
                    page.locator('button[onclick="showAddUserModal()"]').click()
                    expect(page.locator('#add-user-role option')).to_have_text(['Data Agent'])
                    expect(page.locator('input[name="assign_extension"]')).to_be_disabled()
                    page.evaluate('hideModal()')
                    page.locator('tr').filter(has_text='observer').get_by_text('Permisos').click()
                    panel = page.locator('#perm-panel')
                    csv = panel.locator('input[name^="read_export:"]')
                    audio = panel.locator('input[name^="read_audio:"]')
                    voice = panel.locator('input[name^="read_voice:"]')
                    expect(csv).to_be_disabled()
                    expect(audio).to_be_disabled()
                    voice.check()
                    audio.check()
                    expect(csv).to_be_disabled()
                    voice.uncheck()
                    expect(audio).not_to_be_checked()
                    expect(csv).not_to_be_checked()
                    panel.locator('input[name^="read_sms:"]').check()
                    panel.get_by_text('Guardar Datos').click()
                    expect(panel).not_to_be_visible()
                page.close()
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.fill('#login-username', 'observer')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            expect(page.locator('#page-content tbody tr')).to_have_count(1)
            expect(page.locator('#page-content tbody')).to_contain_text('worker')
            page.get_by_text('Ver detalle').click()
            expect(page.locator('#page-content section')).to_contain_text('Página 1')
            expect(page.get_by_text('Exportar día')).to_have_count(0)
            browser.close()


if __name__ == '__main__':
    unittest.main()
