"""Exercise the overview UI with synthetic rows and no database or network."""
import shutil
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class OverviewSort(unittest.TestCase):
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
                    {id:1,name:'A10',staff_number:'F12',lead_name:'Ana',calls:2,idle_notices:2,idle_warnings:2,idle_intervals:2,idle_seconds:360,team:'T',export:true},
                    {id:2,name:'A2',staff_number:'F2',lead_name:'Zed',calls:10,idle_notices:10,idle_warnings:10,idle_intervals:10,idle_seconds:1800,team:'T',export:true},
                    {id:3,name:'B',lead_name:'Ana',team:'X',export:true},
                    {id:4,name:'A1',calls:0,idle_notices:0,idle_warnings:0,idle_intervals:0,idle_seconds:0,team:'T',export:true}
                ]}};
                await renderAgentReport(document.querySelector('main'));
            }""")
            names = page.locator('tbody td:first-child')
            self.assertEqual(page.locator('th [data-sort]').count(), 33)
            self.assertEqual(names.all_text_contents(), ['A1','A2','A10','B'])
            self.assertFalse(page.locator('[data-sort=team]').count())
            page.click('[data-sort=staff_number]')
            self.assertEqual(names.all_text_contents()[:2], ['A2','A10'])
            page.fill('[name=query]', 'f12')
            self.assertEqual(names.all_text_contents(), ['A10'])
            page.fill('[name=query]', '')
            for key in ('idle_notices','idle_warnings','idle_intervals','idle_seconds'):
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
