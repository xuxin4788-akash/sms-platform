"""Exercise the overview UI with synthetic rows and a disposable local Flask server."""
import io
import json
import shutil
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook
from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class OverviewSort(unittest.TestCase):
    def test_lead_downloads_without_voice_page(self):
        import voice_test_util as V
        from account_grants import MEMBER_BUNDLE

        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            def add(name, role, team=None):
                return db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id,country)
                    VALUES (?,?,?,?,'mx')""", (name, a.hash_password('sample123'), role, team)).lastrowid

            team = add('boss', 'team_admin')
            lead = add('lead', 'data_agent', team)
            member = add('worker', 'team_member', team)
            settings = dict(data=True, manage=True, export=True, staff_onboarding=True)
            db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)',
                       (team, team, json.dumps(settings)))
            db.execute("INSERT INTO access_grants VALUES (?,?,'group_lead','')", (lead, team))
            for cap in (*MEMBER_BUNDLE, 'read_export'):
                db.execute('INSERT INTO access_grants VALUES (?,?,?,?)', (lead, team, cap, str(member)))
            db.execute("""INSERT INTO sms_records(created_by,phone,content,status,created_at,retry_history)
                VALUES (?,'1234567890','export sample','sent',CURRENT_TIMESTAMP,'[]')""", (member,))
            db.commit()

        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(8000)
            errors, voice = [], []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.on('request', lambda r: voice.append(r.url) if '/pages/voice.js' in r.url else None)
            page.route('https://**/*', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/panel', wait_until='domcontentloaded')
            self.assertEqual(page.evaluate('typeof window.downloadCsvExport'), 'function')
            page.fill('#login-username', 'lead')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')

            def export(selector, kind, filename):
                with page.expect_download() as file, page.expect_response(
                        lambda r: urlsplit(r.url).path == '/api/agent/report'
                        and parse_qs(urlsplit(r.url).query).get('export') == ['1']) as response:
                    page.click(selector)
                self.assertEqual(response.value.status, 200)
                params = parse_qs(urlsplit(response.value.url).query)
                self.assertEqual(params['kind'], [kind])
                self.assertEqual(params['member'], [str(member)])
                self.assertRegex(file.value.suggested_filename, filename)
                self.assertIsNone(file.value.failure())
                self.assertNotIn('ReferenceError', page.locator('#toast-container').inner_text())
                self.assertNotIn('is not defined', page.locator('#toast-container').inner_text())
                return file.value.path().read_bytes()

            for selector, kind, prefix in [('[data-export-promises]', 'promises', 'promesas'),
                                           ('[data-export]', 'overview', 'resumen')]:
                data = export(selector, kind, rf'^{prefix}-.+\.xlsx$')
                book = load_workbook(io.BytesIO(data))
                if kind == 'promises':
                    self.assertEqual(book.sheetnames, ['Promesas'])
                    self.assertEqual(list(book.active.values)[1], ('worker', None, 0, None))
                self.assertIn('worker', [cell.value for row in book.active for cell in row])
            page.click('[data-field=sms]')
            data = export('dialog[open] button:text-is("CSV")', 'read_sms', rf'^read_sms-{member}\.csv$')
            self.assertIn('sent,1,0,', data.decode('utf-8-sig'))
            self.assertNotIn('export sample', data.decode('utf-8-sig'))
            self.assertFalse(voice)
            self.assertFalse(errors)
            browser.close()

    def test_sort_and_export(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.clock.install(time='2026-12-15T12:00:00Z')
            page.clock.pause_at('2026-12-15T12:01:00Z')
            page.set_content('<main></main>')
            page.add_script_tag(path=str(Path(__file__).resolve().parents[1]/'static/js/access.js'))
            page.evaluate("""async () => {
                window.smsText=(es,zh)=>es; window.state={user:{role:'admin'}};
                window.todayLocalStr=()=> '2026-12-15';
                window.escapeHtml=window.voiceCdrClock=String;
                window.downloadCsvExport=url=>window.ids=new URL(url,'https://example.test').searchParams.getAll('member');
                window.modes=[];
                window.api=async(url, options)=>{
                    modes.push(options.headers['X-Report-Refresh']);
                    return {start:todayLocalStr(),end:todayLocalStr(),coverage:[],
                            syncState:modes.length===2?'running':'complete',rows:[
                    {id:1,name:'A10',promises:2,staff_number:'F12',lead_name:'Ana',calls:2,idle_notices:2,idle_warnings:2,idle_intervals:2,idle_seconds:360,team:'T',export:true},
                    {id:2,name:'A2',promises:10,staff_number:'F2',lead_name:'Zed',calls:10,idle_notices:10,idle_warnings:10,idle_intervals:10,idle_seconds:1800,team:'T',export:true},
                    {id:3,name:'B',lead_name:'Ana',team:'X',export:true},
                    {id:4,name:'A1',promises:0,calls:0,idle_notices:0,idle_warnings:0,idle_intervals:0,idle_seconds:0,team:'T',export:true}
                ]}};
                await renderAgentReport(document.querySelector('main'));
            }""")
            names = page.locator('tbody td:first-child')
            self.assertEqual(page.locator('th [data-sort]').count(), 34)
            card = page.locator('.agent-totals .card', has_text='Promesas').locator('strong')
            self.assertEqual(card.inner_text(), '12')
            index = page.locator('[data-sort=promises]').evaluate('b => b.closest("th").cellIndex')
            self.assertEqual(page.locator(f'tbody td:nth-child({index+1})').all_text_contents()[:3], ['0','10','2'])
            self.assertEqual(names.all_text_contents(), ['A1','A2','A10','B'])
            self.assertFalse(page.locator('[data-sort=team]').count())
            page.click('[data-sort=staff_number]')
            self.assertEqual(names.all_text_contents()[:2], ['A2','A10'])
            page.fill('[name=query]', 'f12')
            self.assertEqual(names.all_text_contents(), ['A10'])
            page.fill('[name=query]', '')
            for key in ('promises','idle_notices','idle_warnings','idle_intervals','idle_seconds'):
                for order in (['2','1','4','3'],['4','1','2','3']):
                    page.click(f'[data-sort={key}]')
                    page.click('[data-export]')
                    self.assertEqual(page.evaluate('ids'),order)
            page.click('[data-sort=lead_name]')
            self.assertEqual(names.all_text_contents(), ['A10','B','A2','A1'])
            page.select_option('[name=lead]', '@Ana')
            self.assertEqual(names.all_text_contents(), ['A10','B'])
            page.click('[data-export]')
            self.assertEqual(page.evaluate('ids'), ['1','3'])
            page.select_option('[name=lead]', '-')
            self.assertEqual(names.all_text_contents(), ['A1'])
            page.select_option('[name=lead]', '')
            calls = page.locator('[data-sort=calls]')
            calls.click()
            self.assertEqual(names.all_text_contents(), ['A2','A10','A1','B'])
            calls.press('Enter')
            self.assertEqual(names.all_text_contents(), ['A1','A10','A2','B'])
            page.select_option('[name=team]', 'T')
            page.click('[data-columns] summary')
            page.locator('[data-columns] label').filter(has_text='SMS enviados').locator('input').uncheck()
            page.click('[data-columns] summary')
            interval = page.locator('[data-report-updates] select')
            page.clock.fast_forward(310000)
            self.assertEqual(page.evaluate('modes'), ['start'])
            interval.select_option('1')
            page.clock.fast_forward(60000)
            self.assertEqual(page.evaluate('modes'), ['start','start'])
            page.clock.fast_forward(5000)
            self.assertEqual(page.evaluate('modes'), ['start','start','check'])
            self.assertEqual(names.all_text_contents(), ['A1','A10','A2'])
            self.assertEqual(page.locator('[data-sort=sms_ok]').count(), 0)
            interval.select_option('5')
            page.clock.fast_forward(290000)
            self.assertEqual(len(page.evaluate('modes')), 3)
            page.clock.fast_forward(10000)
            self.assertEqual(len(page.evaluate('modes')), 4)
            page.click('[data-export]')
            self.assertEqual(page.evaluate('ids'), ['4','1','2'])
            page.click('[data-reset]')
            self.assertEqual(names.all_text_contents(), ['A1','A2','A10','B'])
            page.evaluate('document.querySelector("main").replaceChildren()')
            page.clock.fast_forward(310000)
            self.assertEqual(len(page.evaluate('modes')), 5)
            browser.close()

    def test_column_preferences(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            page.set_default_timeout(4000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.route('https://example.test/**', lambda route: route.fulfill(
                content_type='text/html', body='<main></main>'))
            page.goto('https://example.test/')
            storage = 'agent-overview-hidden-cols:v2:7'

            def load():
                page.add_script_tag(path=str(Path(__file__).resolve().parents[1]/'static/js/access.js'))
                page.evaluate("""() => {
                    window.smsText=(es,zh)=>es;
                    window.todayLocalStr=()=> '2026-12-15';
                    window.escapeHtml=window.voiceCdrClock=String;
                    window.api=async()=>({start:todayLocalStr(),end:todayLocalStr(),coverage:[],
                        rows:[{id:1,name:'A',calls:1},{id:2,name:'B',calls:3}]});
                    window.render=id=>{
                        window.state={user:{id,role:id===7?'admin':'data_agent'}};
                        return renderAgentReport(document.querySelector('main'));
                    };
                }""")
                page.evaluate('render(7)')

            load()
            headers = page.locator('th [data-sort]')
            columns = headers.evaluate_all('buttons => buttons.map(b=>b.dataset.sort)')
            columns.insert(2, 'team')
            checks = page.locator('[data-columns] input')

            def verify(*hidden):
                self.assertEqual(headers.evaluate_all('buttons => buttons.map(b=>b.dataset.sort)'),
                                 [key for key in columns if key not in hidden])
                self.assertEqual(checks.evaluate_all('items => items.map(i=>i.checked)'),
                                 [key not in hidden for key in columns if key != 'name'])

            def hide(key):
                checks.nth(columns.index(key)-1).uncheck()

            page.click('[data-sort=calls]')
            page.click('[data-columns] summary')
            hide('calls')
            hide('team')
            verify('calls', 'team')
            self.assertEqual(page.locator('th[aria-sort=ascending] button').get_attribute('data-sort'), 'name')
            self.assertEqual(page.evaluate('k=>JSON.parse(localStorage.getItem(k))', storage), ['team','calls'])
            page.reload()
            load()
            verify('calls', 'team')
            page.click('[data-reset]')
            verify('calls', 'team')
            page.evaluate('render(8)')
            verify('team')
            page.click('[data-columns] summary')
            hide('sms')
            page.evaluate('render(7)')
            verify('calls', 'team')
            page.click('[data-columns] summary')
            page.click('[data-show-all]')
            verify()
            self.assertEqual(page.evaluate('k=>localStorage.getItem(k)', storage), '[]')
            page.reload()
            load()
            verify()
            page.evaluate('render(8)')
            verify('team','sms')
            for value, expected in (('{', ['team']), ('{"team":true}', ['team']),
                                    ('["name","obsolete",null,"sms"]', ['sms'])):
                page.evaluate('([k,v])=>localStorage.setItem(k,v)', [storage,value])
                page.evaluate('render(7)')
                verify(*expected)
            page.evaluate("""() => {
                Object.defineProperty(window,'localStorage',{get(){throw new Error('blocked')}});
            }""")
            page.evaluate('render(7)')
            verify('team')
            page.click('[data-columns] summary')
            hide('team')
            verify('team')
            page.click('[data-show-all]')
            verify()
            self.assertEqual(errors, [])
            browser.close()
