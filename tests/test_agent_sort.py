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
            page.clock.install()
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
                    {id:1,name:'A10',lead_name:'Ana',calls:2,idle_notices:2,idle_warnings:2,idle_intervals:2,idle_seconds:360,team:'T',export:true},
                    {id:2,name:'A2',lead_name:'Zed',calls:10,idle_notices:10,idle_warnings:10,idle_intervals:10,idle_seconds:1800,team:'T',export:true},
                    {id:3,name:'B',lead_name:'Ana',team:'X',export:true},
                    {id:4,name:'A1',calls:0,idle_notices:0,idle_warnings:0,idle_intervals:0,idle_seconds:0,team:'T',export:true}
                ]}};
                await renderAgentReport(document.querySelector('main'));
            }""")
            names = page.locator('tbody td:first-child')
            self.assertEqual(page.locator('th [data-sort]').count(), 33)
            self.assertEqual(names.all_text_contents(), ['A1','A2','A10','B'])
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
            interval = page.locator('[data-report-updates] select')
            page.clock.fast_forward(310000)
            self.assertEqual(page.evaluate('modes'), ['start'])
            interval.select_option('1')
            page.clock.fast_forward(60000)
            self.assertEqual(page.evaluate('modes'), ['start','start'])
            page.clock.fast_forward(5000)
            self.assertEqual(page.evaluate('modes'), ['start','start','check'])
            self.assertEqual(names.all_text_contents(), ['A1','A10','A2'])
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
