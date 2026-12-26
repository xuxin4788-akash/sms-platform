"""Use a temporary database and independent manager and employee browsers."""
import shutil
import threading
import unittest

from werkzeug.serving import make_server
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class WatchBrowser(unittest.TestCase):
    def test_shift_and_warning(self):
        import voice_test_util as V
        a = V.setup_db()
        from unittest.mock import patch
        from datetime import datetime, timedelta, timezone
        day = datetime.now(timezone.utc) - timedelta(hours=4)
        clock=patch.object(a.work_watch,'now_ms',return_value=int(day.replace(hour=16).timestamp()*1000))
        clock.start()
        self.addCleanup(clock.stop)
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            ids = {}
            for name, role in [('boss','team_admin'),('worker','team_member'),('observer','data_agent'),('watchadmin','admin')]:
                db.execute('INSERT INTO users(username,password_hash,role,team_creator_id) VALUES (?,?,?,?)',
                           (name,a.hash_password('sample123'),role,ids.get('boss')))
                ids[name] = db.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()['id']
            db.execute("INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",(ids['boss'],ids['boss'],'{"work_watch":true}'))
            a.access_policy.replace(db,ids['boss'],ids['observer'],ids['boss'],
                [[k,str(ids['worker'])] for k in a.access_policy.MEMBER_BUNDLE])
            db.commit()
        server = make_server('127.0.0.1',0,a.app,threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        errors = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            def login(name):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.on('pageerror',lambda e: errors.append(str(e)))
                page.route('https://**/*', lambda route: route.abort())
                page.goto(f'http://127.0.0.1:{server.server_port}/',wait_until='domcontentloaded')
                page.fill('#login-username',name)
                page.fill('#login-password','sample123')
                page.press('#login-password','Enter')
                return page
            manager=login('watchadmin')
            for bypass in (True,False):
                manager.click('#account-switch.btn')
                manager.select_option('#switch-dialog [name=target]',str(ids['worker']))
                manager.locator('#switch-dialog [name=bypass]').set_checked(bypass)
                manager.click('#switch-dialog [type=submit]')
                if bypass:
                    manager.wait_for_selector('.switch-banner')
                    self.assertFalse(manager.locator('#shift-required').count())
                    manager.click('.switch-banner button')
                else:
                    manager.click('#shift-required button:has-text("Volver a Admin")')
                manager.wait_for_selector('#account-switch.btn')
            manager.close()
            worker = login('worker')
            worker.wait_for_selector('#shift-required')
            worker.keyboard.press('Escape')
            self.assertTrue(worker.is_visible('#shift-required'))
            worker.click('#shift-required .btn-primary')
            worker.click('#work-watch')
            worker.locator('.watch-dialog section button').first.wait_for()
            self.assertEqual(worker.locator('.watch-dialog section button').count(),1)
            self.assertTrue(worker.locator('[data-lunch]').is_enabled())
            self.assertFalse(worker.locator('.watch-list').count())
            with a.app.app_context():
                db=a.get_db()
                db.execute('UPDATE work_watch SET last_ms=last_ms-790000,since_ms=since_ms-790000 WHERE uid=?',(ids['worker'],))
                db.commit()
                with patch.object(a.work_watch,'now_ms',return_value=a.work_watch.now_ms()-420000):
                    a.work_watch.scan(db,a._real_infin8linx_rows,a._parse_cdr_datetime)
                a.work_watch.scan(db,a._real_infin8linx_rows,a._parse_cdr_datetime)
            manager=login('watchadmin')
            manager.wait_for_selector('#main-layout',state='visible')
            self.assertFalse(manager.locator('#work-watch').count())
            manager.evaluate('uid=>showPermModal(uid)',ids['boss'])
            manager.locator('#perm-panel nav button').filter(has_text='Turnos').click()
            self.assertTrue(manager.is_checked('#perm-panel [name=work_watch]'))
            observer=login('observer')
            observer.wait_for_selector('#work-watch b')
            observer.click('#work-watch')
            observer.wait_for_selector('.watch-msg.watch-new')
            self.assertEqual(observer.locator('.watch-msg').count(),2)
            for level in ('idle_notice','idle_warning'):
                msg=observer.locator(f'.watch-msg[data-kind="{level}"]')
                self.assertIn('worker',msg.inner_text())
                msg.click()
                observer.wait_for_selector(f'.watch-msg.watch-new[data-kind="{level}"]',state='hidden')
            observer.wait_for_selector('#work-watch b',state='hidden')
            observer.click('.watch-dialog header button')
            observer.click('[data-warning]')
            observer.wait_for_selector('.watch-msg')
            self.assertEqual(observer.locator('.watch-msg').count(),1)
            self.assertEqual(observer.locator('.watch-msg').get_attribute('data-kind'),'idle_warning')
            with worker.expect_response('**/api/work/shift') as saved:
                worker.locator('.watch-dialog section button').first.click()
            self.assertEqual(saved.value.status,200)
            worker.wait_for_selector('#login-username',state='visible')
            worker.fill('#login-username','worker')
            worker.fill('#login-password','sample123')
            worker.press('#login-password','Enter')
            worker.wait_for_selector('#shift-required')
            self.assertIn('70',worker.inner_text('#shift-required'))
            worker.click('#shift-required .btn-primary')
            worker.wait_for_selector('#work-watch')
            # Exercise the actual team editor and both languages, with no unrelated policy fields.
            manager.evaluate("localStorage.setItem('panel.language','zh')")
            manager.reload(wait_until='domcontentloaded')
            manager.wait_for_selector('#main-layout',state='visible')
            manager.evaluate("navigateTo('users')")
            manager.locator(f'button[onclick="showPermModal({ids["boss"]})"]').click()
            manager.locator('#perm-panel nav button').filter(has_text='签到监控').click()
            manager.locator('#perm-panel [name=work_watch]').uncheck()
            with manager.expect_response(lambda r: r.request.method=='PUT' and r.url.endswith('/policy')) as changed:
                manager.locator('#perm-panel button[type=submit]').click()
            self.assertEqual(changed.value.status,200)
            self.assertEqual(changed.value.request.post_data_json['changes'],{'work_watch':False})
            manager.wait_for_selector('#perm-panel',state='hidden')
            manager.evaluate('uid=>showPermModal(uid)',ids['boss'])
            manager.locator('#perm-panel nav button').filter(has_text='签到监控').click()
            self.assertFalse(manager.is_checked('#perm-panel [name=work_watch]'))
            self.assertFalse(errors)
            browser.close()

    def test_tabs_share_successful_pulses_only(self):
        from pathlib import Path
        script=(Path(__file__).resolve().parents[1]/'static/js/work-watch.js').read_text()
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=shutil.which('chromium'))
            ctx=browser.new_context()
            ctx.route('**/*',lambda route:route.fulfill(content_type='text/html',body='<div class="topbar-right"></div>'))
            pages=[ctx.new_page(),ctx.new_page()]
            for page in pages:
                page.goto('https://watch.test/')
                page.evaluate("""() => {
                    window.smsText=(es,zh)=>zh;
                    window.pulses=0;
                    window.api=async () => {pulses++; return {phase:'working'}};
                    window.setTimeout=(fn,ms)=>{if(ms===15000) window.tick=fn};
                }""")
                page.add_script_tag(content=script)
                page.evaluate("WorkWatch.mount({role:'team_member',work_watch:false,id:8})")
                self.assertEqual(page.evaluate('pulses'),0)
                self.assertFalse(page.locator('#work-watch').count())
                page.evaluate("""WorkWatch.mount({role:'team_member',work_watch:true,id:8,
                    impersonation:{bypass_guards:false},work_phase:'working'})""")
                page.click('#work-watch')
                self.assertTrue(page.locator('[data-lunch]').is_visible())
                self.assertEqual(page.evaluate('pulses'),0)
                self.assertFalse(page.evaluate('!!window.tick'))
                page.evaluate("WorkWatch.mount({role:'team_member',work_watch:true,id:8})")
                page.wait_for_function('!!window.tick')
            pages[0].evaluate("localStorage.clear()")
            for page in pages:
                page.evaluate('tick()')
            self.assertEqual(sum(p.evaluate('pulses') for p in pages),3)
            pages[1].evaluate("WorkWatch.mount({role:'team_member',work_watch:true,id:9})")
            self.assertEqual(pages[1].evaluate('pulses'),2)
            page=pages[1]
            page.evaluate('''() => {
                window.setTimeout=(fn,ms)=>{if(ms===60000)window.noon=fn};
                WorkWatch.mount({role:'team_member',work_watch:true,id:9,
                    server_ms:Date.parse('2027-01-15T15:59:00Z'),watch_end:Date.parse('2027-01-15T22:00:00Z')});
            }''')
            page.click('#work-watch')
            lunch=page.locator('[data-lunch]')
            self.assertTrue(lunch.is_disabled())
            self.assertIn('12:00 VE 后开放',lunch.inner_text())
            page.evaluate('noon()')
            self.assertTrue(lunch.is_enabled())
            browser.close()
