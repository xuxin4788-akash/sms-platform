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
        from unittest.mock import patch
        a = V.setup_db()
        refresh = patch.object(a.report_refresh, 'request_update', return_value=('complete', 1760000000))
        refresh.start()
        self.addCleanup(refresh.stop)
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
                ('{"cross":false,"sms_countries":["mx","pe"],"sms_cap_pe":100,"sms_cap_mx":500,"manage":false,"create":false,"create_data":true,"export":false,"voice":false}',))
            db.execute('''INSERT INTO email_records(created_by,recipient_email,subject,body,status)
                SELECT id,'worker@example.com','Example','<b>body</b>','sent' FROM users WHERE username='worker' ''')
            db.execute('''INSERT INTO access_grants(subject_id,team_id,capability,resource)
                SELECT d.id,d.team_creator_id,'read_sms',CAST(m.id AS TEXT)
                FROM users d,users m WHERE d.username='observer' AND m.username='worker' ''')
            db.execute("""INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                SELECT 'bound','QA-007','Private',id,1,id,CURRENT_TIMESTAMP FROM users WHERE username='leader'""")
            db.execute("""INSERT INTO staff_bindings(id,profile_id,account_id,slot,bound_by,started_at)
                SELECT 'qa','bound',id,1,team_creator_id,CURRENT_TIMESTAMP FROM users WHERE username='worker'""")
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            for username in ('admin', 'leader'):
                page = browser.new_page()
                page.route('https://**/*', lambda route: route.abort())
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
                expect(page.locator('#page-content thead')).to_contain_text('Empleado / Líder')
                search.fill('QA-007')
                expect(names).to_have_text(['worker'])
                expect(page.locator('#page-content tbody')).to_contain_text('QA-007')
                search.fill('')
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
                if username == 'leader':
                    expect(page.locator('[onclick="exportUsers()"]')).not_to_be_visible()
                    self.assertEqual(page.request.get(f'http://127.0.0.1:{server.server_port}/api/users/export?role=team_member').status, 403)
                elif a.OPENPYXL_AVAILABLE:
                    import openpyxl
                    with page.expect_download() as event:
                        page.locator('[onclick="exportUsers()"]').click()
                    with event.value.path().open('rb') as stream:
                        sheet = openpyxl.load_workbook(stream).active
                        self.assertEqual([r[1] for r in list(sheet.values)[1:]], ['worker'])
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
                    # Enter with an already translated sidebar, then reload in Chinese.
                    language = page.locator('.topbar .language-picker')
                    language.select_option('zh')
                    page.click('[data-page="role-permissions"]')
                    expect(page.locator('.role-grid input:enabled')).to_have_count(31)
                    page.reload(wait_until='domcontentloaded')
                    expect(page.locator('.role-grid input:enabled')).to_have_count(31)
                    # Simulate a previous page resolving after leaving it.
                    page.evaluate("""() => {
                        navigateTo('settlement');
                        window.previousView = document.querySelector('#page-content');
                        navigateTo('role-permissions');
                    }""")
                    expect(page.locator('.role-grid input:enabled')).to_have_count(31)
                    page.evaluate("previousView.innerHTML = 'late response'")
                    page.locator('.role-switch button').nth(1).click()
                    page.locator('.role-grid input').first.click()
                    expect(page.locator('#role-save')).to_be_enabled()
                    boxes = page.locator('.role-grid input')
                    draft = boxes.evaluate_all('xs => xs.map(x => [x.value, x.checked])')
                    for lang, home, restriction in [('es', 'Panel Principal', 'Requiere permiso'),
                                                    ('zh', '首页', '需要授权'),
                                                    ('es', 'Panel Principal', 'Requiere permiso')]:
                        language.select_option(lang)
                        expect(page.locator('.role-grid span').first).to_have_text(home)
                        expect(page.locator('.role-grid input[value=settlement] ~ small')).to_have_text(restriction)
                        self.assertEqual(boxes.evaluate_all('xs => xs.map(x => [x.value, x.checked])'), draft)
                        self.assertEqual(boxes.evaluate_all('''xs => xs.filter(x =>
                            x.nextElementSibling.textContent !== document.querySelector(
                                '.sidebar-nav [data-page="' + x.value + '"] span').textContent
                        ).map(x => x.value)'''), [])
                    expect(page.locator('#role-save')).to_be_enabled()
                    page.locator('#role-reset').click()
                    expect(page.locator('.role-grid input:enabled')).to_have_count(31)
                    page.click('[data-page="settlement"]')
                    detail = page.locator('[data-estimate-lines]')
                    expect(detail).to_be_visible()
                    detail.locator('select').first.select_option('MX')
                    detail.locator('select').nth(1).select_option(label=next(
                        t for t in detail.locator('select').nth(1).locator('option').all_text_contents()
                        if t.startswith('leader (')))
                    expect(detail.locator('tbody tr')).to_have_count(1)
                    detail.locator('select').last.select_option(index=1)
                    with page.expect_download() as result:
                        detail.get_by_text('Exportar CSV').click()
                    import csv
                    with result.value.path().open(encoding='utf-8-sig') as file:
                        table = list(csv.reader(file))
                    self.assertEqual(len(table),3)
                    self.assertEqual(table[1][3],'MX')
                    self.assertIn('leader',table[1][5])
                    self.assertEqual(table[1][-1],table[2][-1])
                    detail.get_by_text('Limpiar filtros').click()
                    expect(detail.locator('tbody tr')).to_have_count(6)
                    page.click('[data-page="users"]')
                    page.locator('#page-content tr').filter(has=page.locator('td:nth-child(2) strong',has_text='leader')).get_by_text('Permisos').click()
                    panel = page.locator('#perm-panel')
                    expect(panel.locator('[data-cap=pe]')).to_have_text('100')
                    expect(panel.locator('[data-cap=mx]')).to_have_text('500')
                    expect(panel.locator('[name=cross]')).to_have_count(0)
                    panel.locator('[name=sms_cap]').fill('150')
                    expect(panel.locator('[data-cap=mx]')).to_have_text('150')
                    expect(panel.locator('[data-cap=pe]')).to_have_text('100')
                    panel.locator('[name=sms_pe]').uncheck()
                    expect(panel.locator('[data-cap=pe]')).to_have_text('—')
                    panel.locator('[name=sms_pe]').check()
                    page.once('dialog',lambda dialog: dialog.accept())
                    with page.expect_response(lambda r: r.url.endswith('/policy') and r.request.method=='PUT') as saved:
                        panel.get_by_text('Guardar Servicios').click()
                    self.assertEqual(saved.value.status,200)
                    self.assertNotIn('cross',saved.value.request.post_data_json['changes'])
                    expect(panel).not_to_be_visible()
                    page.locator('#page-content tr').filter(has=page.locator('td:nth-child(2) strong',has_text='leader')).get_by_text('Permisos').click()
                    expect(panel.locator('[data-cap=pe]')).to_have_text('100')
                    expect(panel.locator('[data-cap=mx]')).to_have_text('150')
                    panel.get_by_text('Gestión',exact=True).click()
                    box = panel.locator('[name=settlement]')
                    expect(box).not_to_be_checked()
                    panel.locator('[name=cost]').uncheck()
                    expect(box).to_be_disabled()
                    panel.locator('[name=cost]').check()
                    box.check()
                    panel.get_by_text('Guardar Gestión').click()
                    expect(panel).not_to_be_visible()
                    with a.app.app_context():
                        a._setting_set('sidebar.role.team_admin','["users"]')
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
                    box = panel.locator('[name=member]')
                    expect(box).to_have_count(1)
                    expect(panel).not_to_contain_text('Contactos nuevos')
                    expect(panel).to_contain_text('Exportación bloqueada')
                    panel.get_by_placeholder('Buscar agente').fill('unknown')
                    panel.get_by_text('Seleccionar visibles',exact=True).click()
                    self.assertTrue(box.evaluate('el => el.indeterminate'))
                    panel.get_by_text('Guardar Datos').click()
                    expect(panel).not_to_be_visible()
                    page.locator('tr').filter(has_text='observer').get_by_text('Permisos').click()
                    expect(panel.get_by_text('Acceso parcial anterior')).to_be_visible()
                    self.assertTrue(box.evaluate('el => el.indeterminate'))
                    panel.get_by_placeholder('Buscar agente').fill('worker')
                    box.check()
                    panel.get_by_text('Guardar Datos').click()
                    expect(panel).not_to_be_visible()
                    page.click('[data-page="settlement"]')
                    detail = page.locator('[data-estimate-lines]')
                    expect(detail).to_be_visible()
                    expect(detail.locator('tbody tr')).to_have_count(2)
                    expect(detail).to_contain_text('worker')
                    expect(detail).not_to_contain_text('outside')
                    expect(page.get_by_text('Exportar CSV')).to_have_count(0)
                    expect(page.locator('#page-content')).not_to_contain_text('plataforma')
                    def set_grants(settings):
                        with a.app.app_context():
                            db = a.get_db()
                            db.execute("UPDATE business_access SET settings=? WHERE uid=(SELECT id FROM users WHERE username='leader')",
                                       (settings,))
                            db.commit()
                    set_grants('{"settlement":true,"export":true}')
                    page.evaluate('refreshManagerMenu()')
                    export = detail.get_by_text('Exportar CSV')
                    expect(export).to_be_visible()
                    picker = detail.locator('select').last
                    picker.select_option(label=next(x for x in picker.locator('option').all_text_contents()
                                                    if x.startswith('worker (#')))
                    with page.expect_download() as result:
                        export.click()
                    with result.value.path().open(encoding='utf-8-sig') as file:
                        table = list(csv.reader(file))
                    self.assertEqual(len(table),3)
                    self.assertIn('Total liquidado USD',table[0])
                    self.assertIn('Total simulado USD',table[0])
                    self.assertIn('leader',table[1][4])
                    self.assertIn('worker',table[1][5])
                    self.assertNotIn('outside',str(table))
                    self.assertEqual(table[1][7:],table[2][7:])
                    set_grants('{"settlement":false,"export":true}')
                    with page.expect_response('**/api/team/settlement/export-check') as check:
                        export.click()
                    self.assertEqual(check.value.status,403)
                    page.evaluate('refreshManagerMenu()')
                    expect(page.locator('[data-page="settlement"]')).not_to_be_visible()
                    expect(detail).to_have_count(0)
                    set_grants('{"manage":false,"create":false,"create_data":true,"export":false,"voice":false,"settlement":true}')
                page.close()
            page = browser.new_page()
            page.route('https://**/*', lambda route: route.abort())
            page.set_default_timeout(5000)
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.fill('#login-username', 'observer')
            picker = page.locator('.login-screen .language-picker')
            picker.select_option('zh')
            expect(page.locator('#login-form button')).to_have_text('登录')
            expect(page.locator('#login-username')).to_have_value('observer')
            page.reload(wait_until='domcontentloaded')
            expect(picker).to_have_value('zh')
            page.fill('#login-username', 'observer')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            expect(page.locator('#page-content tbody tr')).to_have_count(1)
            expect(page.locator('#page-content tbody')).to_contain_text('worker')
            expect(page.locator('.sidebar-nav a:visible')).to_have_count(2)
            expect(page.locator('#agent-home')).to_be_visible()
            expect(page.locator('[data-export]')).to_be_disabled()
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            switch = page.locator('.topbar .language-picker')
            expect(page.locator('.agent-overview h1')).to_have_text('员工综合报表')
            page.locator('input[name=query]').fill('work')
            page.set_viewport_size(dict(width=375,height=740))
            expect(switch).to_be_in_viewport()
            expect(page.locator('#page-content [data-sort=name]')).to_contain_text('账户')
            page.set_viewport_size(dict(width=1280,height=720))
            switch.select_option('es')
            expect(page.locator('input[name=query]')).to_have_value('work')
            expect(page.locator('.agent-overview h1')).to_have_text('Resumen de agentes')
            page.click('[data-field="mail"]')
            expect(page.locator('dialog tbody')).to_contain_text('worker@example.com')
            expect(page.locator('dialog tbody')).to_contain_text('<b>body</b>')
            expect(page.locator('dialog tbody b')).to_have_count(0)
            page.locator('dialog button').first.click()
            with a.app.app_context():
                db = a.get_db()
                db.execute("INSERT INTO voice_configs(name,country) VALUES('test','mx') ON CONFLICT(country) DO NOTHING")
                db.execute('''UPDATE voice_configs SET provider='infin8linx',api_domain='test.invalid',
                    voice_appid='demo',voice_accesskey='demo',is_active=1 WHERE country='mx' ''')
                src = a.infinity_archive.source(a.get_voice_config('mx'))
                day = a.infinity_archive.utcnow() - a.timedelta(hours=4)
                lo,hi = a.ve_day_utc_bounds(day.date().isoformat(),day.date().isoformat())
                db.execute("INSERT INTO infinity_progress VALUES (?,'mx',?,?)",(src,lo,hi))
                db.execute('''INSERT INTO infinity_cdr
                    SELECT ?,'test','mx',?,'700',0,0,'{"extnumber":"700"}','matched',
                           id,username,team_creator_id,'leader' FROM users WHERE username='worker' ''',
                    (src,a.infinity_archive.stamp(a.infinity_archive.utcnow())))
                db.commit()
            page.get_by_text('Consultar',exact=True).click()
            page.click('[data-field="calls"]')
            expect(page.locator('dialog tbody')).to_contain_text('700')
            page.locator('dialog button').first.click()
            page.click('[data-page="voice-cdr"]')
            expect(page.locator('#page-content tbody')).to_contain_text('worker')
            expect(page.locator('#page-content tbody')).to_contain_text('700')
            expect(page.locator('#page-content')).not_to_contain_text('手拨')
            expect(page.locator('#page-content')).to_contain_text('Todas las cuentas')
            expect(page.locator('#voice-cdr-export-btn')).to_have_count(0)
            expect(page.locator('#page-content h1')).to_have_text('Registro de llamadas')
            switch.select_option('zh')
            expect(page.locator('#page-content h1')).to_have_text('呼叫记录')
            expect(page.locator('#page-content tbody')).to_contain_text('worker')
            page.click('#agent-home')
            expect(page.locator('.agent-totals')).to_be_visible()
            browser.close()


if __name__ == '__main__':
    unittest.main()
