"""Real login, anonymous multipart submission and review in isolated Chromium contexts."""
import os
import re
import shutil
import threading
import unittest
from unittest.mock import patch
from werkzeug.serving import make_server, WSGIRequestHandler
from staff_test_storage import Memory, candidate, image
try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright=None


class Quiet(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):
        pass  # Invitation URLs are bearer secrets.


@unittest.skipUnless(sync_playwright and shutil.which('chromium'),'requires local Chromium')
class ReviewBrowser(unittest.TestCase):
    def test_intake(self):
        import voice_test_util as V
        self.enterContext(patch.dict(os.environ,STAFF_DOCUMENT_KEY=os.urandom(32).hex()))
        store=Memory()
        self.enterContext(patch('staff.storage.backend',return_value=store))
        a=V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db=a.get_db()
            for role in ('hr_recruiter','trainer'):
                db.execute('INSERT INTO users(username,password_hash,role) VALUES (?,?,?)',
                           (role,a.hash_password('sample123'),role))
            for owner in ('staff_owner','disabled_owner'):
                db.execute("INSERT INTO users(username,password_hash,role) VALUES (?,?,'team_admin')",
                           (owner,a.hash_password('sample123')))
            team=db.execute("SELECT id FROM users WHERE username='staff_owner'").fetchone()['id']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                       (team,team,'{"staff_onboarding":true}'))
            db.execute("UPDATE users SET team_creator_id=? WHERE role IN ('hr_recruiter','trainer')",(team,))
            db.execute("INSERT INTO users(username,password_hash,role,team_creator_id) VALUES ('practice','x','team_member',?)",(team,))
            db.execute("INSERT INTO users(username,password_hash,role,team_creator_id) VALUES ('coach',?,'trainer',?)",
                       (a.hash_password('sample123'),team))
            db.execute("UPDATE users SET password_hash=? WHERE role='admin'",(a.hash_password('sample123'),))
            root=db.execute("SELECT username FROM users WHERE role='admin'").fetchone()['username']
            db.commit()
        server=make_server('127.0.0.1',0,a.app,threaded=True,request_handler=Quiet)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        host=f'http://127.0.0.1:{server.server_port}'
        errors=[]
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=shutil.which('chromium'))
            def page():
                p=browser.new_page()
                p.route('https://**/*',lambda route:route.abort())
                p.on('pageerror',lambda error:errors.append(str(error)))
                p.add_init_script("""window.activeURLs=new Set();
                    const make=URL.createObjectURL.bind(URL),release=URL.revokeObjectURL.bind(URL);
                    URL.createObjectURL=b=>{const url=make(b);activeURLs.add(url);return url};
                    URL.revokeObjectURL=u=>{activeURLs.delete(u);release(u)};""")
                return p
            def login(role,password='sample123'):
                p=page()
                p.goto(host+'/login#/users')
                p.fill('#login-username',role)
                p.fill('#login-password',password)
                p.press('#login-password','Enter')
                expect(p.locator('.hire h1')).to_have_text('Ingreso de personal')
                expect(p.locator('.sidebar-nav a:visible')).to_have_count(3 if role in ('trainer','coach') else 1)
                expect(p.locator('#quick-sms-fab')).not_to_be_visible()
                p.evaluate("location.hash='#/send'")
                expect(p).to_have_url(re.compile(r'#/staff-onboarding$'),timeout=4000)
                expect(p.locator('.hire h1')).to_be_visible()
                return p
            for owner,enabled in [('disabled_owner',False),('staff_owner',True)]:
                p=page()
                p.goto(host+'/login#/users')
                p.fill('#login-username',owner)
                p.fill('#login-password','sample123')
                p.press('#login-password','Enter')
                expect(p.locator('.sidebar-nav')).to_be_visible()
                p.evaluate("navigateTo('users')")
                expect(p.locator('#user-role-filter')).to_be_visible()
                for role in ('hr_recruiter','trainer'):
                    expect(p.locator(f'#user-role-filter option[value={role}]')).to_have_count(int(enabled))
                self.assertEqual(p.locator('#staff-home').is_visible(),enabled)
                if enabled:
                    permissions = p.locator('tr').filter(has=p.get_by_text('trainer',exact=True)).locator('[onclick^="showPermModal"]')
                    def locked_policy(route):
                        response = route.fetch()
                        policy = response.json()
                        policy['previous']['parent']['manage'] = False
                        route.fulfill(response=response,json=policy)
                    p.route('**/api/users/*/policy',locked_policy,times=1)
                    permissions.click()
                    expect(p.locator('#perm-panel [name=group_lead]')).to_be_disabled()
                    expect(p.locator('#perm-panel [type=submit]')).to_have_count(0)
                    p.click('#perm-panel [onclick="hideModal()"]')
                    expect(p.locator('#perm-panel')).not_to_be_visible()
                    owner_page=p
                    p=page()
                    p.goto(host+'/login#/users')
                    p.fill('#login-username',root)
                    p.fill('#login-password','sample123')
                    p.press('#login-password','Enter')
                    expect(p.locator('.sidebar-nav')).to_be_visible()
                    p.evaluate("navigateTo('users')")
                    def open_permissions(name):
                        p.locator('tr').filter(has=p.get_by_text(name,exact=True)).locator('[onclick^="showPermModal"]').click()
                    open_permissions('trainer')
                    account=p.locator('#perm-panel [name=account]')
                    search=p.locator('#perm-panel [type=search]')
                    search.fill('missing')
                    expect(account).not_to_be_visible()
                    self.assertIsNone(p.locator('#perm-panel form').get_attribute('data-dirty'))
                    search.fill('practice')
                    account.check()
                    p.check('#perm-panel [name=group_lead]')
                    with p.expect_response(lambda r:r.request.method=='PUT' and '/api/access/' in r.url) as saved:
                        p.click('#perm-panel [type=submit]')
                    self.assertEqual(saved.value.status,200)
                    expect(p.locator('#perm-panel')).not_to_be_visible()
                    open_permissions('coach')
                    expect(account).to_be_checked()
                    expect(p.locator('#perm-panel [name=group_lead]')).not_to_be_checked()
                    p.click('#perm-panel [onclick="hideModal()"]')
                    p.click('[data-training-pool]')
                    expect(p.locator('dialog [name=account]')).to_be_checked()
                    p.click('dialog [data-close]')
                    open_permissions('coach')
                    account.uncheck()
                    prompts=[]
                    def confirm(dialog):
                        prompts.append(dialog.message)
                        if len(prompts)==1:
                            dialog.dismiss()
                        else:
                            dialog.accept()
                    p.on('dialog',confirm)
                    p.click('#perm-panel [type=submit]')
                    expect(account).to_be_visible()
                    with p.expect_response(lambda r:r.request.method=='PUT' and '/api/access/' in r.url) as removed:
                        p.click('#perm-panel [type=submit]')
                    self.assertEqual(removed.value.status,200)
                    self.assertEqual(len(prompts),2)
                    self.assertIn('Se desvincularán',prompts[0])
                    expect(p.locator('#perm-panel')).not_to_be_visible()
                    p.click('[data-training-pool]')
                    expect(p.locator('dialog [name=account]')).not_to_be_checked()
                    p.check('dialog [name=account]')
                    with p.expect_response(lambda r:r.request.method=='PUT' and '/api/training-accounts' in r.url) as saved:
                        p.click('dialog [type=submit]')
                    self.assertEqual(saved.value.status,200)
                    expect(p.locator('dialog [name=account]')).to_be_checked()
                    p.click('dialog [data-close]')
                    p.close()
                    p=owner_page
                    permissions.click()
                    expect(p.locator('#perm-panel [name=account]')).to_be_checked()
                    expect(p.locator('#perm-panel [name=group_lead]')).to_be_checked()
                    p.click('#perm-panel [onclick="hideModal()"]')
                p.click('button[onclick="showAddUserModal()"]')
                expect(p.locator('#add-user-role')).to_be_visible()
                for role in ('hr_recruiter','trainer'):
                    expect(p.locator(f'#add-user-role option[value={role}]')).to_have_count(int(enabled))
                    if enabled:
                        p.select_option('#add-user-role',role)
                        expect(p.locator('[name=assign_extension]')).to_be_disabled()
                p.close()
            hr=login('hr_recruiter')
            hr.click('[data-password]')
            hr.fill('[name=current_password]','sample123')
            hr.fill('[name=new_password]','replaced123')
            hr.fill('[name=confirm]','replaced123')
            hr.click('dialog .primary')
            expect(hr.locator('[aria-live=polite]').filter(has_text='Contraseña actualizada')).to_be_visible()
            expect(hr.locator('dialog')).to_have_count(0)
            hr.close()
            hr=login('hr_recruiter','replaced123')
            hr.click('[data-tab=links]')
            expect(hr.locator('[data-tab=blocks]')).to_have_count(0)
            area=hr.locator('[data-area]')
            source=area.locator('select[name=source]')
            label=area.locator('input[name=label]')
            hours=area.locator('[name=hours]')
            expect(source).to_be_visible()
            self.assertEqual(area.locator('[name]').evaluate_all('els=>els.map(e=>e.name)')[:2],['source','label'])
            self.assertFalse(source.evaluate('el=>el.checkValidity()'))
            expect(hours).to_have_value('24')
            expect(hours).to_have_attribute('min','1')
            expect(hours).to_have_attribute('max','48')
            hours.fill('49')
            self.assertFalse(hours.evaluate('el=>el.checkValidity()'))
            hours.fill('48')
            for brand in ('Computrabajo','Facebook'):
                source.select_option('Recomendado')
                expect(label).to_be_enabled()
                expect(label).to_have_attribute('placeholder','Nombre del líder')
                self.assertTrue(label.evaluate('el=>el.required && !el.checkValidity()'))
                label.fill('   ')
                self.assertFalse(label.evaluate('el=>el.checkValidity()'))
                label.fill('Ana')
                source.select_option(brand)
                expect(label).to_be_disabled()
                expect(label).to_have_value('')
                self.assertFalse(label.evaluate('el=>el.required'))
            source.select_option('Recomendado')
            label.fill('Ana')
            with hr.expect_request('**/api/staff/links') as submitted:
                hr.click('[data-area] .primary')
            self.assertEqual(submitted.value.post_data_json,
                             dict(source='Recomendado',label='Ana',max_uses=1,ttl_minutes=2880))
            url=hr.locator('[data-link] input').input_value()
            hr.click('[data-tab=links]')
            expect(area.locator('p').filter(has_text='Ana')).to_contain_text('Recomendado · Ana')
            public=page()
            public.set_viewport_size(dict(width=390,height=800))
            response=public.goto(url)
            self.assertEqual(response.headers['referrer-policy'],'no-referrer')
            expect(public.locator('h1')).to_have_text('Postulación Gestión de Cobranza Remoto')
            expect(public.locator('[name=residence_state] option')).to_have_count(25)
            self.assertTrue(public.evaluate('document.documentElement.scrollWidth<=innerWidth'))
            public.select_option('.language-picker','zh')
            expect(public.locator('h1')).to_have_text('远程催收岗位申请')
            public.select_option('.language-picker','es')
            for k,v in candidate().items():
                if k=='residence_state':
                    public.select_option('[name='+k+']',v)
                elif k=='power_backup':
                    public.check('[value=Ninguno]')
                    public.check('[value="Mini UPS"]')
                    expect(public.locator('[value=Ninguno]')).not_to_be_checked()
                elif v in (0,1):
                    public.check(f'[name={k}][value="{v}"]')
                else:
                    public.fill('[name='+k+']',str(v))
            for field in ('front','portrait'):
                public.set_input_files('[name='+field+']',dict(name='test.jpg',mimeType='image/jpeg',buffer=image()))
            public.set_input_files('[name=resume]',dict(name='cv.pdf',mimeType='application/pdf',buffer=b'x'*2097153))
            public.click('[type=submit]')
            expect(public.locator('[role=alert]')).to_contain_text('tamaño')
            public.set_input_files('[name=resume]',dict(name='cv.pdf',mimeType='application/pdf',buffer=b'%PDF-1.4\n%%EOF'))
            public.click('[type=submit]')
            expect(public.locator('[role=status]')).to_contain_text('recibida')
            self.assertEqual(len(store.objects),3)
            hr.click('[data-tab=queue]')
            expect(hr.locator('.flag')).to_have_count(1)
            expect(hr.locator('.hire-list [data-channel]')).to_have_text('Recomendado · Ana')
            hr.click('[data-person]')
            expect(hr.locator('dialog [data-channel]')).to_have_text('Recomendado · Ana')
            expect(hr.locator('dialog .split')).to_be_visible()
            self.assertEqual(hr.evaluate('activeURLs.size'),0)
            hr.click('[data-preview=resume]')
            expect(hr.locator('dialog iframe')).to_have_attribute('src',re.compile('blob:.*'))
            expect(hr.locator('a[download]')).to_be_visible()
            hr.click('[data-preview=portrait]')
            hr.wait_for_function("document.querySelector('.viewer img')?.naturalWidth>0")
            hr.click('[data-scale="150"]')
            hr.click('[data-turn="90"]')
            self.assertIn('rotate(90deg)',hr.locator('.viewer img').get_attribute('style'))
            self.assertEqual(hr.evaluate('activeURLs.size'),1)
            hr.click('[data-preview=compare]')
            expect(hr.locator('.compare img')).to_have_count(2)
            expect(hr.locator('[data-media]')).to_contain_text(candidate()['identity'])
            self.assertEqual(hr.evaluate('activeURLs.size'),2)
            for lang,heading in [('zh','审批流水'),('es','Historial de revisión')]:
                hr.select_option('[data-review-lang]',lang)
                expect(hr.locator('dialog [data-channel]')).to_have_text('推荐 · Ana' if lang=='zh' else 'Recomendado · Ana')
                expect(hr.locator('dialog h3').filter(has_text=heading)).to_be_visible()
                self.assertEqual(hr.evaluate('activeURLs.size'),2)
            hr.click('[data-close]')
            hr.wait_for_function('activeURLs.size===0')
            for lang,title in [('zh','员工入职'),('es','Ingreso de personal')]:
                hr.select_option('.topbar .language-picker',lang)
                expect(hr.locator('.hire h1')).to_have_text(title)
            hr.click('[data-person]')
            hr.click('[value=hr_approve]')
            expect(hr.locator('dialog.hire')).to_have_count(0)
            trainer=login('trainer')
            trainer.click('[data-person]')
            expect(trainer.locator('dialog [data-channel]')).to_have_text('Recomendado · Ana')
            trainer.click('[data-preview=front]')
            expect(trainer.locator('.viewer img')).to_be_visible()
            trainer.click('[value=training_confirm]')
            expect(trainer.locator('[role=status]')).to_contain_text('TR-')
            trainer.click('[data-tab=history]')
            expect(trainer.locator('[data-area]')).to_contain_text('Asignar código')
            trainer.on('dialog',lambda d:d.accept())
            trainer.select_option('.topbar .language-picker','zh')
            expect(trainer.locator('[data-tab=directory]')).to_have_text('培训绑号')
            trainer.select_option('.topbar .language-picker','es')
            trainer.click('[data-tab=directory]')
            expect(trainer.locator('dialog tbody')).to_contain_text('TR-0001')
            def full_slots(route):
                response = route.fetch()
                roster = response.json()
                roster['profiles'][0]['slot_count'] = 2
                route.fulfill(response=response,json=roster)
            trainer.route('**/api/staff?team=*',full_slots,times=1)
            trainer.click('dialog [data-refresh]')
            expect(trainer.locator('dialog tbody')).to_contain_text('2 / 2')
            expect(trainer.locator('dialog [data-action=bind]')).to_have_count(0)
            trainer.click('dialog [data-refresh]')
            trainer.select_option('dialog tbody select',label='practice')
            trainer.click('dialog [data-action=bind]')
            expect(trainer.locator('dialog [data-action=release]')).to_be_visible()
            with a.app.app_context():
                db=a.get_db()
                db.execute("INSERT INTO access_grants SELECT id,?,'group_lead','' FROM users WHERE username='coach'",(team,))
                db.commit()
            coach=login('coach')
            coach.on('dialog',lambda d:d.accept())
            coach.click('[data-tab=directory]')
            expect(coach.locator('dialog tbody')).to_contain_text('trainer')
            coach.click('dialog [data-action=release]')
            expect(coach.locator('dialog [data-action=bind]')).to_be_visible()
            coach.click('dialog [data-close]')
            coach.click('[data-page=agent-report]')
            expect(coach.locator('.agent-overview section')).to_contain_text('practice')
            coach.click('[data-training-passwords]')
            coach.check('dialog[open] [name=account]')
            coach.click('dialog[open] [type=submit]')
            expect(coach.locator('dialog[open] textarea')).to_have_value(re.compile('practice'))
            coach.click('dialog[open] [data-close]')
            expect(coach.locator('dialog.hire textarea')).to_have_count(0)
            coach.close()
            trainer.click('dialog [data-close]')
            modules = []
            trainer.on('request', lambda req: modules.append(req.url) if '/pages/voice.js' in req.url else None)
            day = '2026-12-20'
            trainer.route('**/api/agent/report?**', lambda route: route.fulfill(json=dict(
                start=day,end=day,coverage=[],windows=dict(mx=dict(start=day,end=day)),
                rows=[dict(id=42,name='QA',country='mx',calls=1,routes=['mx'])])))
            trainer.route('**/api/agent/voice/cdr?**', lambda route: route.fulfill(json=dict(
                total=1,records=[dict(grabacion='qa')])))
            trainer.route('**/api/agent/voice/cdr-recording?**', lambda route: route.fulfill(status=403,json={}))
            trainer.click('[data-page=agent-report]')
            trainer.click('[data-field=calls]')
            trainer.wait_for_selector('[data-play]')
            self.assertFalse(modules)
            trainer.click('[data-play]')
            expect(trainer.locator('#cdr-player[open] audio')).to_be_visible()
            self.assertTrue(modules)
            expect(trainer.locator('#cdr-player [role=status]')).to_contain_text(re.compile('No se pudo cargar|录音加载失败'))
            trainer.click('#cdr-player header button')
            trainer.click('.agent-overview dialog form button')
            expect(trainer.locator('[data-staff]')).to_be_visible()
            trainer.reload()
            expect(trainer.locator('[data-staff]')).to_be_visible()
            expect(trainer).to_have_url(re.compile(r'#/agent-report$'))
            trainer.click('[data-page=voice-cdr]')
            trainer.reload()
            expect(trainer.locator('[data-page=voice-cdr].active')).to_be_visible()
            expect(trainer).to_have_url(re.compile(r'#/voice-cdr$'))
            # A closed team remains selectable only on its own existing staff accounts.
            with a.app.app_context():
                db=a.get_db()
                db.execute("UPDATE business_access SET settings='{}' WHERE uid=?",(team,))
                db.commit()
            p=page()
            p.goto(host+'/login#/users')
            p.fill('#login-username',root)
            p.fill('#login-password','sample123')
            p.press('#login-password','Enter')
            expect(p.locator('.sidebar-nav')).to_be_visible()
            p.evaluate("navigateTo('users')")
            p.locator('tr').filter(has=p.get_by_text('trainer',exact=True)).locator('[onclick^="showPermModal"]').click()
            expect(p.locator('#perm-panel [name=account]')).to_be_disabled()
            p.click('#perm-panel [onclick="hideModal()"]')
            for name in ('hr_recruiter','trainer'):
                if name=='trainer':
                    with a.app.app_context():
                        db=a.get_db()
                        db.execute("UPDATE users SET is_active=0 WHERE id=?",(team,))
                        db.commit()
                p.locator('tr').filter(has=p.get_by_text(name,exact=True)).locator('[onclick^="showEditUserModal"]').click()
                team_select=p.locator('#user-equipo-select')
                expect(team_select).to_have_value(str(team))
                expect(team_select.locator('option:checked')).to_have_text('staff_owner')
                form=p.locator('form[onsubmit^="handleEditUser"]')
                form.locator('[name=is_active]').select_option('0')
                with p.expect_response(lambda r:r.request.method=='PUT' and '/api/users/' in r.url) as saved:
                    form.locator('button[type=submit]').click()
                self.assertEqual(saved.value.status,200)
                expect(form).not_to_be_visible()
            self.assertFalse(errors,errors)
            browser.close()
