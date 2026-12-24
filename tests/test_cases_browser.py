"""Exercise the lazy import workspace on a disposable local database."""

import shutil
import threading
import unittest

from werkzeug.serving import make_server
from cases import schema

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires local Chromium')
class CasesBrowser(unittest.TestCase):
    def test_import(self):
        import voice_test_util as V

        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            schema.init(db)
            pw = a.hash_password('sample123')
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (pw,))
            db.execute(
                "INSERT INTO users(username,role,password_hash) VALUES ('owner','team_admin',?)", (pw,)
            )
            db.execute(
                """INSERT INTO staff_profiles(id,number,full_name,team_id,enabled,created_by,created_at)
                SELECT 'p','N123','Example',id,1,id,'2024-01-01' FROM users WHERE username='owner'"""
            )
            db.execute(
                """INSERT INTO users(username,role,password_hash,team_creator_id)
                SELECT 'agent','team_member',?,id FROM users WHERE username='owner'""",
                (pw,),
            )
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=shutil.which('chromium'))

            def login(name):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.route('https://**/*', lambda route: route.abort())
                page.goto(f'http://127.0.0.1:{server.server_port}/login')
                page.fill('#login-username', name)
                page.fill('#login-password', 'sample123')
                page.press('#login-password', 'Enter')
                page.wait_for_selector('.topbar')
                return page

            closed = login('owner')
            expect(closed.locator('#cases-home')).to_be_hidden()
            expect(closed.locator('#account-stages-home')).to_be_hidden()
            closed.close()
            p = login('admin')
            expect(p.locator('#account-stages-home')).to_have_count(0)
            p.click('#cases-home')
            p.select_option('.topbar .language-picker', 'zh')
            expect(p.locator('.case-panel h1')).to_have_text('导入与规则')
            p.select_option('.topbar .language-picker', 'es')
            for key, value in dict(name='Demo', country='MX', currency='MXN', code='T1').items():
                p.fill('.case-panel [name=' + key + ']', value)
            p.click('[data-action=add]')
            p.fill('[data-code]', 'S1')
            expect(p.locator('[data-name],[data-order]')).to_have_count(0)
            p.click('.case-panel form button.selected')
            p.click('[data-action=manage]')
            dlg = p.locator('.stage-manager')
            dlg.locator('[data-disable]').click()
            expect(dlg.locator('[data-sid]')).to_have_count(0)
            dlg.locator('[data-removed]').check()
            dlg.locator('[data-sid] button').click()
            expect(dlg.locator('[data-disable]')).to_be_visible()
            dlg.locator('[data-close]').click()
            p.click('[data-action=importClients]')
            from io import BytesIO
            from openpyxl import Workbook, load_workbook

            book = Workbook()
            book.active.append(['Código cliente *', 'Nombre cliente *', 'País *', 'Moneda *', 'Etapas'])
            book.active.append(['T1', 'Demo', 'MX', 'MXN', 'M1:Late, M2'])

            def upload(book):
                buf = BytesIO()
                book.save(buf)
                sheet = p.locator('.sheet-import')
                sheet.locator('[type=file]').set_input_files(
                    dict(name='sheet.xlsx', mimeType='application/octet-stream', buffer=buf.getvalue())
                )
                sheet.locator('[type=submit]').click()
                expect(sheet.locator('[role=status]')).not_to_be_empty()
                sheet.locator('[data-close]').click()

            upload(book)
            expect(p.locator('.case-panel tbody')).to_contain_text('M1')
            p.evaluate("location.hash='#/account-stages'")
            p.wait_for_selector('#user-search')
            self.assertTrue(p.url.endswith('#/users'))
            p.click('button[onclick="showAddUserModal()"]')
            modal = p.locator('#modal-body')
            modal.locator('[name=username]').fill('newagent')
            modal.locator('[name=password]').fill('sample123')
            modal.locator('[name=role]').select_option('team_member')
            modal.locator('[name=team_creator_id]').select_option(index=1)
            modal.locator('[name=stage_client_id]').select_option(index=1)
            modal.locator('[name=stage_id]').select_option(label='S1')
            modal.locator('[type=submit]').click()
            row = p.locator('tbody tr').filter(has_text='newagent')
            expect(row).to_contain_text('T1 · S1')
            row.locator('[onclick^="showEditUserModal"]').click()
            modal.locator('[name=stage_id]').select_option(label='M1')
            modal.locator('[type=submit]').click()
            expect(row).to_contain_text('T1 · M1')
            p.click('button[onclick="showBulkCreateModal()"]')
            modal.locator('[name=team_creator_id]').select_option(index=1)
            modal.locator('[name=stage_client_id]').select_option(index=1)
            modal.locator('[name=stage_id]').select_option(label='S1')
            selected = modal.locator('[name=team_creator_id]').input_value()
            expect(modal.locator('a[download]')).to_have_attribute(
                'href', f'/api/users/template?team_id={selected}'
            )
            p.evaluate('hideModal()')
            p.select_option('[data-stage-team]', index=1)
            with p.expect_download() as download:
                p.click('[data-stage-tools] [data-export]')
            book = load_workbook(BytesIO(download.value.path().read_bytes()))
            for cells in list(book.active.rows)[1:]:
                cells[4].value = 'T1'
                cells[5].value = 'S1'
            p.click('[data-stage-tools] [data-import]')
            upload(book)
            expect(row).to_contain_text('T1 · S1')
            row.locator('[data-history]').click()
            expect(modal.locator('tbody tr')).to_have_count(3)
            p.evaluate('hideModal()')
            p.click('#cases-home')
            p.click('[data-id=upload]')
            p.set_input_files(
                '.case-panel input[type=file]',
                dict(name='test.csv', mimeType='text/csv', buffer=b'caso,principal,agente\nA,42,missing'),
            )
            p.click('.case-panel form button')
            p.click('[data-action=draft]')
            expect(p.locator('.case-panel output')).to_have_text('Regla válida')
            p.fill('.case-panel input[name=name]', 'Mapping')
            p.click('.case-panel form button.selected')
            p.click('[data-action=activate]')
            expect(p.locator('.case-panel .case-scroll tbody')).to_contain_text('Activo')
            p.click('[data-id=upload]')
            p.set_input_files(
                '.case-panel input[type=file]',
                dict(name='test.csv', mimeType='text/csv', buffer=b'caso,principal,agente\nA,42,missing'),
            )
            p.click('.case-panel form button')
            p.click('[data-action=commit]')
            p.click('[data-action=detail]')
            p.once('dialog', lambda d: d.accept('N123'))
            p.click('[data-action=resolve]')
            expect(p.locator('.case-panel section')).to_contain_text('Resuelto')
            panel = p.locator('.case-panel')
            expect(panel.locator('[data-id=priority]')).to_have_count(0)
            p.select_option('.topbar .language-picker', 'zh')
            p.click('[data-id=performance]')
            expect(panel.locator('section')).to_contain_text('未启用奖金规则')
            expect(panel.locator('tbody')).to_contain_text('N123')
            expect(panel.locator('[data-id=performance]')).to_have_text('业绩与奖金试算')
            expect(panel.locator('tbody')).to_contain_text('未配置阶段')
            expect(panel.locator('[name=stage_source]')).to_have_value('account_stage')
            panel.locator('[name=stage_source]').select_option('case_bucket')
            panel.locator('form button').click()
            expect(panel.locator('thead')).to_contain_text('账龄')
            with p.expect_download() as download:
                panel.locator('a[download]').click()
            self.assertIn('N123', download.value.path().read_text(encoding='utf-8-sig'))
            panel.locator('[name=group_by]').select_option('lead')
            panel.locator('form button').click()
            expect(panel.locator('section')).to_contain_text('未匹配金额')
            p.select_option('.topbar .language-picker', 'es')
            expect(panel.locator('thead')).to_contain_text('Bono estimado')
            p.click('[data-id=rules]')
            panel.locator('[name=client_id]').select_option(index=1)
            expect(panel.locator('[name=kind]')).to_have_value('bonus_tiers')
            expect(panel.locator('[name=spec]')).to_be_hidden()
            expect(panel.locator('[data-mode]')).to_have_count(0)
            expect(panel.locator('.bonus-grid th')).to_have_count(3)
            panel.locator('[data-blocks] [data-key=bucket]').fill('SIN_ETAPA')
            panel.locator('[data-blocks] [data-key=country]').select_option('ve')
            expect(panel.locator('[data-key=tl_mode],[data-key=tl_rate]')).to_have_count(0)
            panel.locator('[data-key=bonus]').fill('-1.000001')
            expect(panel.locator('output')).to_contain_text('-1.000001 USDT')
            panel.locator('[data-key=tl_bonus]').fill('-0.1')
            panel.locator('[data-key=bonus]').fill('1.000001')
            expect(panel.locator('[data-key=tl_bonus]')).to_have_class('fine')
            expect(panel.locator('output')).to_contain_text('1.000001 USDT')
            panel.locator('[name=name]').fill('Interval')
            panel.locator('form button.selected').click()
            panel.locator('tr').filter(has_text='Interval').locator('[data-action=activate]').click()
            expect(panel.locator('tr').filter(has_text='Interval')).to_contain_text('Activo')
            panel.locator('[data-action=copy]').click()
            expect(panel.locator('[name=name]')).to_have_value('Interval - copia')
            expect(panel.locator('[data-key=tl_bonus]')).to_have_value('-0.1')
            expect(panel.locator('output')).to_contain_text('No se permiten')
            panel.locator('form button.selected').click()
            expect(p.locator('.case-panel [role=alert]')).to_contain_text('No se permiten')
            panel.locator('[data-blocks] [data-key=bucket]').fill('S2')
            panel.locator('[data-edit=duplicate]').click()
            expect(panel.locator('output')).to_contain_text('No se permiten')
            second = panel.locator('[data-blocks] fieldset').nth(1)
            expect(second.locator('[data-key=bonus]')).to_have_value('1.000001')
            second.locator('[data-key=country]').select_option('bo')
            expect(second.locator('[data-key=tl_bonus]')).to_be_hidden()
            expect(second.locator('[data-percent]')).to_contain_text('10%')
            panel.locator('form button.selected').click()
            expect(panel.locator('.case-scroll tbody')).to_contain_text('Interval - copia')
            block = panel.locator('[data-blocks] fieldset').first
            block.locator('[data-key=bucket]').fill('S3')
            block.locator('[data-key=metric]').select_option('amount_recovery_rate')
            block.locator('[data-edit=paste]').click()
            block.locator('dialog textarea').fill('0%\t-2\t-0.1\n15%\t3.000001\t1')
            p.once('dialog', lambda d: d.accept())
            block.locator('dialog button.selected').click()
            expect(block.locator('small')).to_have_text(['[0, 15)', '[15, +∞)'])
            expect(block.locator('[data-key=bonus]').first).to_have_class('fine')
            panel.locator('[data-trial] input').fill('15')
            expect(panel.locator('output')).to_contain_text('3.000001 USDT')
            block.locator('[data-edit=bounds]').click()
            expect(block.locator('[data-key=max]').first).to_have_value('15')
            block.locator('[data-key=max_op]').first.select_option(label='<=')
            block.locator('[data-edit=bounds]').click()
            expect(block.locator('[data-key=max]').first).to_be_visible()
            block.locator('[data-key=min_op]').last.select_option(label='>')
            panel.locator('[name=name]').fill('Custom bounds')
            panel.locator('form > button.selected').click()
            panel.locator('.case-scroll tr').filter(has_text='Custom bounds').locator('[data-action=view]').click()
            expect(block.locator('[data-key=max_op]').first).to_have_value('<=')
            expect(block.locator('[data-key=min_op]').last).to_have_value('>')
            expect(block.locator('[data-key=bonus]').first).to_have_value('-2')
            expect(block.locator('[data-key=tl_bonus]').first).to_have_value('-0.1')
            p.click('[data-id=performance]')
            panel.locator('[name=country]').select_option('ve')
            panel.locator('form button').click()
            expect(panel.locator('thead')).to_contain_text('Recup. cant.')
            expect(panel.locator('tbody')).to_contain_text('1.000001 USDT')
            p.click('[data-id=history]')
            p.once('dialog', lambda d: d.accept('test'))
            p.click('[data-action=void]')
            expect(p.locator('.case-panel article')).to_contain_text('Anulado')
            p.click('#payroll-home')
            p.click('[data-op=bonus-rules]')
            expect(p.locator('[data-id=rules]')).to_have_class('selected')
            expect(p.locator('.bonus-grid')).to_be_visible()
            self.assertTrue(p.url.endswith('#/case-imports'))
            browser.close()
