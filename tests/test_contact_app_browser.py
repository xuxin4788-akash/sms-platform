"""Real employee session, disposable contacts and APP mappings."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Chromium and Playwright')
class ContactAppBrowser(unittest.TestCase):
    def test_employee_search(self):
        import voice_test_util as fixture
        a = fixture.setup_db()
        self.addCleanup(fixture.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            for name in ('one','two'):
                db.execute("INSERT INTO users(username,password_hash,role,country) VALUES (?,?,'team_admin','mx')",
                           (name,'unused'))
            db.execute("""INSERT INTO users(username,password_hash,role,country,team_creator_id)
                SELECT 'worker',?,'team_member','mx',id FROM users WHERE username='one'""",
                       (a.hash_password('sample123'),))
            apps = [('Crédito "Uno"','one'),('Crédito Extra','two'),('Crédito VIP',None)]
            for name, team in apps + [('Demo %03d' % i,'one') for i in range(120)]:
                db.execute("""INSERT INTO email_app_senders(app_name,team_creator_id)
                            VALUES (?,(SELECT id FROM users WHERE username=?))""",(name,team))
            db.commit()
        server = make_server('127.0.0.1',0,a.app,threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page(has_touch=True)
            page.set_default_timeout(5000)
            modules = []
            page.on('request', lambda req: modules.append(req.url) if '/static/js/' in req.url else None)
            page.route('https://**/*',lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/',wait_until='domcontentloaded')
            page.fill('#login-username','worker')
            page.fill('#login-password','sample123')
            page.press('#login-password','Enter')
            page.wait_for_selector('[data-page="groups"]')
            self.assertFalse(any('/pages/' in url for url in modules))
            page.click('[data-page="groups"]')
            page.click('[onclick="showAddGroupModal()"]')
            group = page.locator('#modal-body form')
            group.locator('input[name=name]').fill('Fixture')
            with page.expect_request(lambda r: r.method=='POST' and r.url.endswith('/api/groups')) as saved:
                group.locator('[type=submit]').click()
            self.assertEqual(saved.value.headers['x-work-user'], str(page.evaluate('state.user.id')))
            page.locator('#page-content tbody',has_text='Fixture').wait_for()
            self.assertFalse(any('/pages/contacts.js' in url for url in modules))
            page.click('[data-page="contacts"]')
            page.wait_for_selector('#open-quick-entry')
            page.click('[data-page="groups"]')
            page.locator('#page-content tbody',has_text='Fixture').wait_for()
            page.click('[data-page="contacts"]')
            page.wait_for_selector('#open-quick-entry')
            version = page.locator('html').get_attribute('data-asset-version')
            self.assertRegex(version, r'^[a-f0-9]{16}$')
            for resource in ('pages/contacts.js','pages/groups.js','core/state.js','core/api.js'):
                self.assertEqual(sum('/'+resource+'?' in url for url in modules),1,resource)
            self.assertTrue(all(url.endswith('?v='+version) for url in modules),modules)
            self.check_entry(page,a)
            page.click('[onclick="showAddContactModal()"]')
            form = page.locator('#modal-body form')
            search = form.locator('#contact-app-search')
            options = form.locator('[role=option]')
            search.click()
            expect(options).to_have_count(123)
            search.fill('DiTO')
            expect(options).to_have_text(['Crédito "Uno"','Crédito VIP'])
            search.fill('Extra')
            expect(form.locator('[role=status]')).to_contain_text('Sin coincidencias')
            self.assertFalse(search.evaluate('el=>el.validity.valid'))
            search.fill('creDito')
            search.press('ArrowDown')
            search.press('Enter')
            expect(search).to_have_value('Crédito VIP')
            form.locator('[name=name]').fill('Sample')
            form.locator('[name=phone]').fill('+525512345678')
            with page.expect_response(lambda r:r.request.method=='POST' and r.url.endswith('/api/contacts')) as result:
                form.locator('[type=submit]').click()
            self.assertTrue(result.value.ok,result.value.text())
            with a.app.app_context():
                row = a.get_db().execute("SELECT id,app_name FROM contacts WHERE name='Sample'").fetchone()
                self.assertEqual(row['app_name'],'Crédito VIP')
            page.locator('.topbar .language-picker').select_option('zh')
            page.evaluate('id=>showEditContactModal(id)',row['id'])
            expect(search).to_have_value('Crédito VIP')
            search.fill('unknown')
            expect(form.locator('[role=status]')).to_contain_text('未找到')
            search.press('Escape')
            expect(search).to_have_value('Crédito VIP')
            search.fill('uno')
            options.first.tap()
            expect(search).to_have_value('Crédito "Uno"')
            expect(form.locator('[name=app_name]')).to_have_value('Crédito "Uno"')
            search.fill('')
            expect(form.locator('[name=app_name]')).to_have_value('')
            # The old APP is no longer selectable after its scope changes.
            page.evaluate('hideModal()')
            with a.app.app_context():
                db = a.get_db()
                db.execute("""UPDATE email_app_senders SET team_creator_id=(SELECT id FROM users WHERE username='two')
                              WHERE app_name='Crédito VIP'""")
                db.commit()
            page.evaluate('id=>showEditContactModal(id)',row['id'])
            expect(search).to_have_value('Crédito VIP')
            search.fill('VIP')
            expect(options).to_have_count(0)
            search.press('Escape')
            with page.expect_response(lambda r:r.request.method=='PUT' and '/api/contacts/' in r.url) as edited:
                form.locator('[type=submit]').click()
            self.assertTrue(edited.value.ok,edited.value.text())
            with a.app.app_context():
                saved = a.get_db().execute('SELECT app_name FROM contacts WHERE id=?',(row['id'],)).fetchone()
                self.assertEqual(saved['app_name'],'Crédito VIP')
            self.check_embed(page,server.server_port)
            browser.close()

    def check_embed(self,page,port):
        page.set_viewport_size(dict(width=300,height=680))
        page.goto(f'http://127.0.0.1:{port}/panel#/quick-contact-embed')
        expect(page.locator('#qe-check')).to_be_enabled()
        expect(page.locator('#main-layout')).to_have_count(0)
        page.select_option('#qe-group',label='Fixture')
        page.fill('#qe-app','Demo 001')
        page.fill('#qe-text','<b>Ana</b>\t5512345699')
        with page.expect_request('**/api/contacts/quick') as preview:
            page.click('#qe-check')
        self.assertFalse(preview.value.post_data_json['confirm'])
        expect(page.locator('#qe-save')).to_be_visible()
        self.assertTrue(page.evaluate('document.body.scrollWidth <= innerWidth'))
        with page.expect_request('**/api/contacts/quick') as saved:
            page.click('#qe-save')
        self.assertTrue(saved.value.post_data_json['confirm'])
        self.assertTrue(saved.value.post_data_json['group_id'])
        expect(page.locator('#qe-recent li')).to_have_count(1)
        expect(page.locator('#qe-recent b')).to_have_count(0)
        expect(page.locator('#qe-text')).to_have_value('')
        expect(page.locator('#qe-recent button')).to_have_count(0)
        # Verify shortcut visibility and phone prefill without contacting a provider.
        page.evaluate("""() => {
            state.user.permissions.push('send');
            state.user.blocked_pages=[];
            state.user.can_call=true;
        }""")
        page.set_viewport_size(dict(width=400,height=680))
        page.select_option('#qe-mode','single')
        page.fill('#qe-single [name=name]','Bo')
        phone=page.locator('#qe-single [name=phone]')
        phone.fill('5512345699')
        page.click('#qe-check')
        expect(page.locator('#qe-grid .qe-error')).to_be_visible()
        expect(page.locator('#qe-save')).to_be_hidden()
        page.click('#qe-back')
        phone.fill('5512345698')
        page.click('#qe-check')
        page.click('#qe-save')
        expect(page.locator('#qe-recent li')).to_have_count(2)
        expect(phone).to_have_value('')
        actions=page.locator('#qe-recent li').first.locator('button')
        expect(actions).to_have_count(2)
        actions.first.click()
        expect(page.locator('#quick-phone-input')).to_have_value('+525512345698')
        page.click('.embed-head button.btn-secondary')
        expect(page.locator('#qe-recent li')).to_have_count(2)
        page.reload()
        expect(page.locator('#qe-app')).to_have_value('Demo 001')
        expect(page.locator('#qe-group option:checked')).to_have_text('Fixture')
        expect(page.locator('#qe-recent li')).to_have_count(0)
        page.context.clear_cookies()
        page.evaluate("api('/api/auth/me').catch(()=>{})")
        page.fill('#embed-user','worker')
        page.fill('#embed-pass','sample123')
        page.press('#embed-pass','Enter')
        expect(page.locator('#qe-check')).to_be_enabled()
        self.assertTrue(page.url.endswith('#/quick-contact-embed'))

    def check_entry(self,page,a):
        page.click('#open-quick-entry')
        parsed = page.evaluate(r'''() => contactEntry.parse('Ana\t5512345612\t\t55.60\t\tana@example.org','plain')''')
        self.assertEqual(parsed['rows'][0]['email'],'ana@example.org')
        self.assertEqual(parsed['rows'][0]['app_name'],'')
        parsed = page.evaluate(r'''() => contactEntry.parse('姓名：\n客户甲\n手机：5512345612\n邮箱：\n其他：跳过\n付款链接：https://example.org','detail')''')
        self.assertEqual(parsed['rows'][0]['name'],'客户甲')
        self.assertNotIn('email',parsed['rows'][0])
        self.assertEqual(parsed['ignored'],1)
        page.fill('#qe-text','Nombre completo: Ana\nTeléfono: 5512345612\nAPP: crédito vip\nMonto: 10,50')
        expect(page.locator('#qe-check')).to_be_enabled()
        page.press('#qe-text','Control+Enter')
        expect(page.locator('#qe-grid [data-field=phone]')).to_have_value('+525512345612')
        expect(page.locator('#qe-grid [data-field=app_name]')).to_have_value('Crédito VIP')
        with a.app.app_context():
            self.assertFalse(a.get_db().execute("SELECT id FROM contacts WHERE name='Ana'").fetchone())
        page.click('#qe-next')
        expect(page.locator('#qe-text')).to_have_value('')
        expect(page.locator('#qe-mode')).to_have_value('auto')
        page.fill('#qe-text','姓名\t手机\tAPP\t邮箱\t金额\nAna\t5512345612\tCrédito VIP\t\t15\nB\t123\t\t\t7')
        page.click('#qe-check')
        expect(page.locator('#qe-save')).to_be_hidden()
        expect(page.locator('#qe-grid .qe-error')).to_have_count(2)
        page.locator('#qe-grid button').first.click()
        page.fill('#qe-grid [data-field=phone]','5512345613')
        page.click('#qe-check')
        page.click('#qe-save')
        expect(page.locator('#quick-entry')).to_have_count(0)
        with a.app.app_context():
            r=a.get_db().execute("SELECT amount FROM contacts WHERE name='B'").fetchone()
            self.assertEqual(float(r['amount']),7)
        picker = page.locator('.topbar .language-picker')
        picker.select_option('zh')
        page.click('#open-quick-entry')
        expect(page.locator('#qe-check')).to_have_text('预览并检查')
        page.fill('#qe-text','姓名：小明\n手机：5512345616')
        page.click('#qe-check')
        expect(page.locator('#qe-save')).to_be_visible()
        expect(page.locator('#qe-save')).to_have_text('确认保存')
        page.evaluate('hideModal()')
        picker.select_option('es')
