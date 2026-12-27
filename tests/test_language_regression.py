"""Bilingual UI regression. Uses a disposable SQLite database and local Chromium."""
import csv
import shutil
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from werkzeug.serving import make_server

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright and shutil.which('chromium'), 'requires Playwright and Chromium')
class LanguageRegression(unittest.TestCase):
    def test_language_round_trip(self):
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
            for title in ('needle-demo', 'unrelated-demo'):
                db.execute("INSERT INTO templates(name,content) VALUES (?,?)", (title,title))
            for name in ('leader', 'other'):
                db.execute("INSERT INTO users(username,password_hash,role,country) VALUES (?,?,'team_admin','mx')",
                           (name, password))
            for name, role, team in [('worker', 'team_member', 'leader'), ('observer', 'data_agent', 'leader'),
                                     ('outside', 'data_agent', 'other')]:
                db.execute("""INSERT INTO users(username,password_hash,role,team_creator_id)
                              SELECT ?,?,?,id FROM users WHERE username=?""", (name, password, role, team))
            db.execute('''INSERT INTO email_records(created_by,recipient_email,subject,body,status)
                SELECT id,'worker@example.com','Example','<b>body</b>','sent' FROM users WHERE username='worker' ''')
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
            leader_id = db.execute("SELECT id FROM users WHERE username='leader'").fetchone()['id']
            db.execute('INSERT INTO business_access(uid,team_id,settings) VALUES(?,?,?)',
                       (leader_id,leader_id,'{"sms_countries":["mx"],"sms_cap_mx":100}'))
            db.commit()
        server = make_server('127.0.0.1', 0, a.app, threaded=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
            page = browser.new_page()
            errors, writes = [], []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.route('https://**/*', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.fill('#login-username', 'admin')
            page.fill('#login-password', 'sample123')
            page.press('#login-password', 'Enter')
            page.click('[data-page="users"]')
            picker = page.locator('.topbar .language-picker')

            reads = []
            def intercept(route):
                reads.append(urlsplit(route.request.url).path)
                if route.request.method != 'GET':
                    writes.append(route.request.url)
                    route.abort()
                elif route.request.url.endswith('/api/config/auto-clear'):
                    route.fulfill(json=dict(enabled=False, last_run_at=None))
                elif route.request.url.endswith('/api/config/email'):
                    route.fulfill(json=dict(is_active=False, configured=True, provider='ses'))
                elif '/api/agent/report?kind=overview' in route.request.url:
                    response = route.fetch()
                    report = response.json()
                    row = report['rows'][0]
                    states = ('online', 'off', 'break', 'stale', 'lost', 'logout')
                    report['rows'] = [dict(row, id=100+i, name='worker' if not i else f'user{i}',
                                           presence=status, warnings=1, idle_intervals=2, lead_name='En línea', staff_number='OFF-01')
                                      for i, status in enumerate(states)]
                    route.fulfill(response=response, json=report)
                elif '/api/email/statistics' in route.request.url:
                    route.fulfill(json={**route.fetch().json(), 'paused': True, 'configured': True})
                else:
                    route.continue_()

            page.route('**/api/**', intercept)
            page.evaluate('id => showPermModal(id)',leader_id)
            cap = page.locator('[data-cap=mx]')
            expect(cap).to_have_text('100')
            page.fill('[name=sms_cap]', '50')
            expect(cap).to_have_text('50')
            page.fill('[name=sms_cap_mx]', '0')
            expect(cap).to_have_text('50')
            page.fill('[name=sms_cap]', '0')
            expect(cap).to_have_text('Sin límite diario')
            picker.select_option('zh')
            expect(cap).to_have_text('不限量')
            page.evaluate('window.oldConfirm=window.confirm; window.prompts=[]; window.confirm=m=>window.prompts.push(m)===1; void 0')
            page.click('#perm-panel [type=submit]')
            self.assertIn('取消',page.evaluate('window.prompts[1]'))
            expect(cap).to_be_visible()
            page.evaluate('window.confirm=window.oldConfirm; hideModal()')
            picker.select_option('es')

            def download(button):
                with page.expect_download(timeout=5000) as event:
                    button.click()
                with event.value.path().open(encoding='utf-8-sig', newline='') as stream:
                    return list(csv.DictReader(stream))

            controls = page.locator('#page-content input, #page-content select, #page-content textarea')

            def state():
                return controls.evaluate_all("""xs => xs.map(x => [x.id, x.name, x.value,
                    x.checked, x.disabled, x.options ? [...x.options].map(o => o.value) : null])""")

            cases = [
                ('agent-report', 'Todos los equipos activos', '全部启用团队'),
                ('dashboard', 'Envios por hora', '每小时发送量'),
                ('send', 'Escriba su mensaje aqui...', '请输入消息…'),
                ('voice-cdr', '10 / pág', '每页 10 条'),
                ('voice-cdr-stats', 'Extensión 700 · 1 llamadas', '分机 700：1 次，接通 0 次'),
                ('extension-stats', 'Fecha:', '统计日期：'),
                ('voice-monitor', 'Llamadas pendientes sin registro final', '挂起呼叫（超过'),
                ('email', 'Pausado. Los correos pendientes', '已暂停。恢复服务后'),
                ('my-account', 'SMS Pendientes', '待处理短信'),
                ('my-team', 'Sin actividad', '无活动'),
                ('all-teams', 'SMS sin cuenta asignada', '未分配账户的短信'),
                ('settlement', 'minuto iniciado por llamada', '每通按分钟向上取整'),
                ('work-quality', 'dias. Verde', '天。绿色表示'),
                ('activity', 'Sin respuesta', '无回复'),
                ('api-config', 'Pausado. Al reactivar SMTP', '已暂停。重新启用 SMTP'),
                ('email-senders', 'Cada APP se configura', '为每个应用配置发件地址'),
                ('extensions', 'No hay extensiones.', '暂无分机'),
                ('email-pricing', 'El precio se guarda', '实际发送每封邮件时保存单价'),
                ('retention', 'Sin ejecuciones', '尚未执行'),
                ('ai-assist', 'Pega codigo', '粘贴代码'),
            ]
            for route, es, zh in cases:
                reads.clear()
                with self.subTest(route=route):
                    page.evaluate('r => location.hash = "#/" + r', route)
                    for i, (lang, label) in enumerate([('es', es), ('zh', zh), ('es', es)]):
                        picker.select_option(lang)
                        page.wait_for_function("""label => {
                            const root = document.querySelector('#page-content');
                            return root.textContent.includes(label) ||
                                [...root.querySelectorAll('[title],[placeholder],[aria-label]')].some(
                                    x => [x.title,x.placeholder,x.getAttribute('aria-label')]
                                        .some(v => v?.includes(label)));
                        }""", arg=label, timeout=4000)
                        if route in ('agent-report','voice-cdr','voice-cdr-stats','extension-stats'):
                            bar = page.locator('#page-content [data-report-updates]')
                            expect(bar).to_contain_text('自动刷新' if lang == 'zh' else 'Actualización automática')
                            expect(bar.locator('time')).to_have_count(2)
                            expect(bar.locator('select')).to_have_value('0')
                        if route == 'work-quality':
                            expect(page.locator('#page-content')).to_contain_text(
                                '待同步确认' if lang == 'zh' else 'Pendiente de sincronización')
                        if route == 'agent-report':
                            expect(page.locator('.agent-grid tbody')).to_contain_text('worker')
                            expect(page.locator('.agent-grid tbody button')).to_have_count(0)
                            expect(page.locator('select[name=team] option')).to_have_count(2)
                            self.assertEqual(reads.count('/api/agent/report'), 1)
                            chinese = lang == 'zh'
                            full = '3分钟无行为区间数' if chinese else 'Intervalos de 3 min'
                            header = page.locator('[data-sort=idle_intervals]')
                            expect(header).to_have_text('3分钟区间' if chinese else 'Tramos 3m')
                            expect(header).to_have_attribute('title', full)
                            expect(page.locator('[data-columns]')).to_contain_text(full)
                            expect(page.locator('[data-show-all]')).to_have_text(
                                '全部显示' if chinese else 'Mostrar todas')
                            expect(page.locator('.agent-totals')).to_contain_text(
                                '无行为警告' if chinese else 'Alertas de inactividad')
                            expect(page.locator('.agent-overview section')).to_contain_text(
                                '仅统计已核实的完整区间' if chinese else 'Solo intervalos completos verificados')
                            expect(page.locator('.agent-grid td[data-ui]')).to_have_text(
                                ['未上班','午休中','连接异常','掉线','已退出','在线'] if chinese else
                                ['Fuera de turno','Almuerzo','Sin señal','Desconectado','Sesión cerrada','En línea'])
                            expect(page.locator('[data-sort=staff_number] span')).to_have_text(
                                '绑定员工' if chinese else 'Empleado vinculado')
                            expect(page.locator('[data-sort=team]')).to_have_count(0)
                            for key,value in [('staff_number','OFF-01'),('lead_name','En línea')]:
                                n = page.locator(f'[data-sort={key}]').evaluate("el=>el.closest('th').cellIndex+1")
                                expect(page.locator(f'.agent-grid td:nth-child({n})[translate=no]')).to_have_text([value]*6)
                            sizes = page.locator('th [data-sort] span').evaluate_all('''items => items.map(el => ({
                                key: el.parentElement.dataset.sort,
                                lines: Math.round(el.offsetHeight / parseFloat(getComputedStyle(el).lineHeight)),
                                width: el.closest('th').offsetWidth,
                                overflow: el.scrollWidth > el.clientWidth + 1 ||
                                    el.parentElement.scrollWidth > el.parentElement.clientWidth + 1
                            }))''')
                            for item in sizes:
                                self.assertLessEqual(item['lines'], 2, item)
                                self.assertFalse(item['overflow'], item)
                                if item['key'].startswith('idle_'):
                                    self.assertLessEqual(item['width'], 125, item)
                            expect(page.locator('.agent-grid th').first).to_have_css('position', 'sticky')
                            expect(page.locator('.agent-grid td').first).to_have_css('position', 'sticky')
                            expect(page.locator('.agent-grid td[data-ui]').first).to_have_css('white-space', 'nowrap')
                            if not chinese:
                                self.assertTrue(any(item['lines'] == 2 for item in sizes))
                        if route == 'api-config':
                            expect(page.locator('#em-active')).not_to_be_checked()
                            for endpoint in ('email', 'email/providers', 'email/senders', 'voice', 'sms'):
                                self.assertEqual(reads.count('/api/config/' + endpoint), 1, endpoint)
                            expect(page.locator('[data-vc-id] form').first).to_be_visible()
                        if not i:
                            before = state()
                        else:
                            self.assertEqual(state(), before)
                            self.assertEqual(page.url.split('#/')[-1], route)

                if route == 'agent-report':
                    search = page.locator('.agent-overview input[name=query]')
                    members = page.locator('.agent-picker:not([data-columns]) input')
                    search.fill('absent')
                    expect(members).to_have_count(0)
                    expect(page.locator('.agent-overview [data-export]')).to_be_disabled()
                    search.fill('worker')
                    expect(members).to_have_count(1)
                if route == 'work-quality':
                    teams = page.locator('#page-content select[onchange^="state.workQuality.team"]')
                    count = teams.locator('option').count()
                    teams.select_option(label='leader')
                    expect(teams.locator('option')).to_have_count(count)
                    teams.select_option(label='other')
                    expect(teams.locator('option:checked')).to_have_text('other')
                if route == 'activity':
                    team = page.locator('#page-content select[onchange^="state.activity.team"]')
                    account = page.locator('#page-content select[onchange^="state.activity.account"]')
                    choices = account.locator('option')
                    team.select_option(label='leader')
                    expect(choices).to_have_count(4, timeout=2000)
                    expect(choices).to_contain_text(['Todas las cuentas','leader','observer','worker'])
                    account.select_option(label='worker')
                    export = page.locator('#page-content a[href*="export=1"]')
                    expect(export).to_be_visible()
                    params = parse_qs(urlsplit(export.get_attribute('href')).query)
                    self.assertEqual(params['team'], [team.input_value()])
                    self.assertEqual(params['account'], [account.input_value()])
                    self.assertCountEqual([(r['Cuenta'], r['Tipo']) for r in download(export)],
                                          [('worker','Email'), ('worker','Telefono')])
                    picker.select_option('zh')
                    expect(account).to_have_value(params['account'][0])
                    team.select_option(label='other')
                    expect(account).to_have_value('')
                    expect(choices).to_have_count(3)
                    expect(choices).to_contain_text(['全部账户','other','outside'])
                    self.assertNotIn('account=',export.get_attribute('href'))
                    team.select_option(value='')
                    expect(choices).to_have_count(7)
                    expect(account).to_have_value('')

            # Legacy admin pages keep their controls and warnings.
            picker.select_option('es')
            page.evaluate("() => { location.hash = '#/voice-config' }")
            expect(page.locator('#page-content')).to_contain_text('Proveedor unico')
            expect(page.locator('[data-vc-id] .alert-danger').first).to_be_visible()
            page.evaluate("() => { location.hash = '#/config' }")
            expect(page.locator('#page-content')).to_contain_text('Registros de Actividad')
            expect(page.locator('#page-content')).to_contain_text('Facturacion por SMS')
            page.evaluate("() => { location.hash = '#/email-config' }")
            expect(page.locator('#em-active')).not_to_be_checked()

            for route, handler in [('content-search', 'handleContent'), ('email-records-team', 'handleEmailRecord')]:
                picker.select_option('es')
                page.evaluate('r => location.hash = "#/" + r', route)
                team = page.locator(f'#page-content select[onchange^="{handler}Team"]')
                account = page.locator(f'#page-content select[onchange^="{handler}Sender"]')
                choices = account.locator('option')
                team.select_option(label='leader')
                expect(choices).to_have_count(4)
                expect(choices).to_contain_text(['Todas las cuentas','leader','observer','worker'])
                account.select_option(label='worker')
                export = page.locator('#page-content [data-csv]')
                expect(export).to_be_visible()
                params = parse_qs(urlsplit(export.get_attribute('data-csv')).query)
                self.assertEqual(params['team'], [team.input_value()])
                self.assertEqual(params['sender'], [account.input_value()])
                self.assertNotIn('page', params)
                self.assertNotIn('per_page', params)
                expected = ['worker'] if route == 'email-records-team' else []
                self.assertEqual([row['Usuario'] for row in download(export)], expected)
                picker.select_option('zh')
                team.select_option(label='other')
                expect(choices).to_have_count(3)
                expect(choices).to_contain_text(['全部账户', 'other', 'outside'])
                expect(account).to_have_value('')
                expect(export).to_be_visible()
                self.assertNotIn('sender=', export.get_attribute('data-csv'))
                team.select_option(value='')
                expect(choices).to_have_count(7)

            page.evaluate('location.hash = "#/templates"')
            search = page.locator('#template-search')
            search.fill('needle-demo')
            search.press('Enter')
            expect(page.locator('#page-content tbody tr')).to_have_count(1)
            expect(page.locator('#page-content tbody')).to_contain_text('needle-demo')
            expect(search).to_have_value('needle-demo')

            # Names and message bodies may coincide with actual menu labels.
            page.evaluate("""() => document.querySelector('#page-content').insertAdjacentHTML(
                'beforeend','<table id="fixture"><tr><td>Guardar</td></tr></table>' +
                '<textarea id="draft" placeholder="Escriba su mensaje aqui...">Guardar</textarea>')""")
            picker.select_option('zh')
            expect(page.locator('#draft')).to_have_attribute('placeholder', '请输入消息…')
            expect(page.locator('#draft')).to_have_value('Guardar')
            expect(page.locator('#fixture td')).to_have_text('Guardar')
            for text,zh in [('Etapas de cuentas','账户阶段'),('Rendimiento y bonos','业绩与奖金试算'),
                            ('Por etapa de cuenta','按账户阶段')]:
                self.assertEqual(page.evaluate('text=>window.panelText(text)',text),zh)
            page.evaluate("navigateTo('staff-onboarding')")
            page.click('[data-tab=links]')
            source = page.locator('[data-area] [name=source]')
            source.select_option('Recomendado')
            for lang, origin, title, hint, hours in [('zh','来源','推荐','请输入组长名字','有效小时数'),
                                                      ('es','Origen','Recomendado','Nombre del líder','Horas de validez')]:
                picker.select_option(lang)
                expect(source.locator('..')).to_contain_text(origin)
                expect(source.locator('option:checked')).to_have_text(title)
                expect(source).to_have_value('Recomendado')
                for brand in ('Computrabajo','Facebook'):
                    option = source.locator(f'option[value={brand}]')
                    expect(option).to_have_text(brand)
                    expect(option).to_have_attribute('translate','no')
                expect(page.locator('[data-area] [name=label]')).to_have_attribute('placeholder',hint)
                expect(page.locator('[data-area] [name=hours]')).to_have_value('24')
                expect(page.locator('[data-area]')).to_contain_text(hours)
            self.assertEqual(errors, [])
            self.assertEqual(writes, [])
            browser.close()
