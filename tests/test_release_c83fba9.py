"""No Docker, production filesystem or network access."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy/release-c83fba9.py'
OLD = 'sha256:' + '1' * 64


class StaffRelease(unittest.TestCase):
    def setUp(self):
        self.m = m = types.ModuleType('manual_release')
        m.__file__ = str(SCRIPT)
        exec(compile(SCRIPT.read_bytes(), str(SCRIPT), 'exec'), vars(m))
        self.out = m.BACKUP = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(ROOT)
        m.load()
        m.h.print = Mock()

    def test_modes(self):
        m = self.m
        for mode in ('prepare', 'check-evidence', 'check-only', 'switch'):
            self.assertTrue(getattr(m.parse_args(['--' + mode]), mode.replace('-', '_')))
        for args in (
            [],
            ['--prepare', '--switch'],
            ['--release'],
            ['--exec'],
            ['--check-only', '--switch'],
            ['--check-only', '--allow-outside-window'],
            ['--prepare', '--allow-any-time'],
            ['--prepare', '--allow-active-staff'],
            ['--check-evidence', '--allow-any-time'],
            ['--check-evidence', '--allow-active-staff'],
            ['--switch', '--allow-any'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                m.parse_args(args)
        with patch.dict(os.environ, {'TMUX': ''}), self.assertRaisesRegex(RuntimeError, 'tmux'):
            m.execute(m.parse_args(['--switch']), Mock())

    def test_old_image_and_receipt(self):
        m = self.m
        path = self.out / 'staff-v7-315009f.json'

        def write(**changes):
            receipt = dict(script=m.BASE_SCRIPT, target=m.BASE, EVIDENCE_OK=1, image=OLD)
            path.write_text(json.dumps(m.sign({**receipt, **changes}, path)))
            path.chmod(0o600)

        items = [dict(Image=OLD, State=dict(Running=True, OOMKilled=False), RestartCount=0) for _ in range(3)]
        m.h.inspect = Mock(return_value=items)
        for changes in [dict(image='sha256:'+'2'*64),
                        dict(target='faee55ef11ddc549b613a0204e3eb5147510dff8'),
                        dict(target=m.TARGET), dict(EVIDENCE_OK=0), dict(image='latest'), dict(script="wrong"), dict(EVIDENCE_OK=True)]:
            write(**changes)
            with self.assertRaises(RuntimeError):
                m.bind_old()
        write()
        signed = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(signed, signature='0'*64)))
        with self.assertRaisesRegex(RuntimeError, '签名'):
            m.bind_old()
        write()
        path.chmod(0o644)
        with self.assertRaises(RuntimeError):
            m.bind_old()
        write()
        for item in items:
            with patch.dict(item, Image='different'), self.assertRaises(RuntimeError):
                m.bind_old()
        m.bind_old()
        self.assertEqual(m.t.OLD, OLD)


    def test_reject_scope_drift(self):
        m = self.m
        git = m.h.git
        guard = m.h.ref(m.TARGET, 'deploy/staff-guard.py')
        for key, extra, reason in (
            ('--name-status', b'M\tunknown.py\n', '完整发布'),
            (':(icase)*.sql', b'deploy/unexpected.sql\n', 'SQL'),
            ('--parents', b'bad', '提交链'),
            ('--diff-filter=D', b'gone.py\n', '删除'),
            (':(glob)**/*.py', b'extra.py\n', 'Python'),
            ('static/', b'static/js/new.js\n', '静态'),
        ):
            def changed(*args):
                return git(*args) + (extra if key in args else b'')

            with self.subTest(key=key), patch.object(m.h, 'git', changed), self.assertRaisesRegex(
                RuntimeError, reason
            ):
                m.validate_scope(guard)

    def test_password_summary_with_buffered_benchmark(self):
        cases = ''.join(f'test_{engine} (test_password_delivery_policy.{cls}.test_{engine}) ... ok\n'
                        for cls in ('Delivery', 'StaffPasswords') for engine in ('postgres', 'sqlite'))
        timing = '500 reset total 122.010s, lock request through response 0.125s\n'
        summary = 'Ran 4 tests in 285.407s\n\nOK\n'
        for n in range(3):
            self.m.validate_passwords(cases + timing*(2-n) + summary + timing*n)
        for bad in (summary.replace('4 tests','3 tests'), summary.replace('OK','FAILED (errors=1)'),
                    summary.replace('OK','OK (skipped=1)'), summary+summary, summary+'unexpected\n',
                    summary+timing*3, summary+timing+'FAILED\n'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                self.m.validate_passwords(cases+bad)
        for bad in (cases+cases, cases.split('\n',1)[1], cases.replace(' ... ok',' ... skipped')):
            with self.assertRaises(RuntimeError):
                self.m.validate_passwords(bad+summary)

    def test_cli_failed_zero_only_with_successful_fixture(self):
        m = self.m
        case = '(test_cli_policy.Maintenance.test_mail_maintenance_no_delivery) ... ok'
        log = '\n'.join([case, 'HEALTHY 0', 'FAILED 0',
                '(test_payroll_policy.FixedBonus.test_country_locked_commissions_and_legacy_reads) ... ok',
                "a ... skipped 'PostgreSQL snapshot only'", "b ... skipped 'requires PostgreSQL'",
                "c ... skipped 'checkout test requires git'", 'Ran 239 tests in 154.139s', '', 'OK (skipped=3)'])
        self.assertEqual(len(m.validate_python(log)), 3)
        m.validate_python(log.replace('FAILED 0\n', ''))
        for bad in ('FAILED', 'FAILED 1', 'FAILED 00', 'FAILED 0 extra', 'FAILED (errors=1)',
                    'FAILED 0\nFAILED 0', 'FAILED 0\nFAILED (failures=1)', 'ERROR: test_x',
                    'FAIL: test_x', 'test_x (x.test_x) ... ERROR'):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                m.validate_python(log.replace('FAILED 0', bad))
        for key in (case, 'requires PostgreSQL', '239', 'OK (skipped=3)'):
            with self.assertRaises(RuntimeError):
                m.validate_python(log.replace(key, 'unexpected'))

    def test_offline_checker_has_no_production_endpoint(self):
        m = self.m
        m.check_output = Mock()
        m.replica_command = Mock(return_value=b'checked')
        m.offline_modules('a'*64, self.out)
        script = m.replica_command.call_args.kwargs['data']
        self.assertNotIn(b'docker compose', script)
        self.assertNotIn(b'/opt/sms-platform', script)
        self.assertIn(b'--network "container:$1"', script)
        self.assertIn(b'sms_runtime@127.0.0.1', script)
        self.assertIn(b'c.execute(payroll_contract())', script)
        m.check_output.assert_called_once_with(['checked'])

    def test_receipt_signature_and_current_script(self):
        m = self.m
        m.RECEIPT = self.out / 'receipt.json'
        m.OLD = OLD
        payload = dict(EVIDENCE_OK=1, base=m.BASE, target=m.TARGET, rollback=OLD, script='current',
                       directory=m.PREFIX+'abcdefgh', image='sha256:'+'b'*64)
        (self.out / payload['directory']).mkdir(mode=0o700)
        signature = m.sign(payload, m.RECEIPT)['signature']
        m.receipt = Mock(return_value=payload)
        m.RECEIPT.write_text(json.dumps(dict(payload, signature=signature)))
        m.RECEIPT.chmod(0o600)
        m.evidence({}, b'mx')
        m.consume_evidence(self.out)
        with self.assertRaises(FileExistsError):
            m.consume_evidence(self.out)
        with self.assertRaisesRegex(RuntimeError,'禁止重放'):
            m.evidence({},b'mx')
        m.t.D = self.out / (m.PREFIX+'ijklmnop')
        m.t.D.mkdir(mode=0o700)
        payload['directory'] = m.t.D.name
        signature = m.sign(payload,m.RECEIPT)['signature']
        m.RECEIPT.write_text(json.dumps(dict(payload,signature=signature)))
        m.receipt.return_value = dict(payload, script='changed')
        with self.assertRaisesRegex(RuntimeError, '证据或受保护文件变化'):
            m.evidence({}, b'mx')
        m.RECEIPT.write_text(json.dumps(dict(payload, script='changed', signature=signature)))
        with self.assertRaisesRegex(RuntimeError, '签名'):
            m.evidence({}, b'mx')

    def test_prepare_never_calls_live_database_or_services(self):
        m = self.m
        m.OLD = m.t.OLD = OLD
        m.t.deployment_locks = Mock()
        m.workspace = Mock()
        m.bind_old = Mock()
        m.t.config = Mock(return_value={'ses_feedback.py':b'fixture'})
        m.mx_digest = Mock(return_value=b'mx')
        h = m.h
        suite = m.regression_suite()
        h.run = Mock(return_value=b'0'*64)
        m.javascript = Mock(return_value=['static/js/labels.js','tests/test_payroll.js'])
        h.git = Mock(return_value=b'archive')
        h.sql = h.system = Mock(side_effect=AssertionError('live'))
        h.healthy = h.wait_for = Mock()
        h.fds = [os.open(os.devnull,os.O_RDONLY)]
        m.RECEIPT = self.out / m.RECEIPT.name
        m.capacity = m.ports = Mock()
        m.keep_backup = Mock(return_value='f'*64)
        m.restore_and_verify = Mock()
        m.verify_image = Mock()
        m.manifest = Mock(return_value=b'0'*64+b'  app.py\n')
        m.receipt = Mock(return_value={'EVIDENCE_OK':1})
        def run(*args,**kwargs):
            if args[0]=='tar':
                tests = args[-1]/'tests'
                tests.mkdir()
                (tests/'test_staff_onboarding_browser.py').touch()
            if 'inspect' in args:
                return ('sha256:'+'b'*64).encode()
            return b'0'*64
        h.run.side_effect = run
        m.regression_suite = Mock(return_value=suite)
        with patch.object(m.subprocess,'run') as logged:
            m.execute(m.parse_args(['--prepare']),Mock())
        calls = [c.args[0] for c in logged.call_args_list]
        syntax = next(cmd for cmd in calls if 'syntax' in cmd)
        self.assertTrue(any('python3' in cmd and set(m.PYTHON_FILES) <= set(cmd) for cmd in calls))
        self.assertEqual(list(syntax[-len(m.javascript()):]),m.javascript())
        job = next(c for c in logged.call_args_list if '--staff' in c.args[0])
        self.assertIn(b'node --test tests/*.js', suite)
        self.assertIn(m.t.NEW, job.args[0])
        for call in h.run.call_args_list:
            if call.args[:2] == ('docker','exec'):
                self.assertEqual(call.args[2], '0'*64)
        build = next(c for c in logged.call_args_list if 'build' in c.args[0])
        for name in m.RETIRED:
            self.assertIn(name.encode(),build.kwargs['input'])
        self.assertEqual(job.kwargs['input'], suite)
        for name in (b'test_schedule_policy', b'test_impersonation_policy', b'test_payroll_policy',
                     b'test_staff_policy', b'test_staff_onboarding_policy', b'test_watch_performance',
                     b'test_module_boundaries', b'test_timezone_audit'):
            self.assertEqual(suite.count(name), 1)
        export = next(c for c in h.run.call_args_list if '--null' in c.args)
        self.assertIn(m.t.NEW, export.args)
        self.assertEqual(export.kwargs['data'], b'app.py\0')
        browser = next(c for c in logged.call_args_list if m.QA in c.args[0])
        options = browser.args[0][:browser.args[0].index(m.QA)]
        for flag, value in (('--memory', '4g'), ('--shm-size', '1g'),
                            ('--cpus', '1'), ('--network', 'none')):
            with self.subTest(flag=flag):
                self.assertEqual(options.count(flag), 1)
                self.assertEqual(options[options.index(flag) + 1], value)
        self.assertIn('test_user_filters', browser.args[0])
        self.assertIn(m.VOICE_SMOKE, browser.args[0])
        shell = browser.args[0][browser.args[0].index('-ec') + 1]
        self.assertIn('VOICE_SMOKE_OK=1', shell)
        m.subprocess.run(['sh', '-n', '-c', shell], check=True)
        self.assertEqual(browser.kwargs['input'], b'0'*64)
        self.assertTrue(any('-Bu' in cmd and 'test_password_delivery_policy' in cmd for cmd in calls))
        self.assertTrue(any(m.QA in cmd and 'none' in cmd and 'test_staff_onboarding_browser' in cmd
                            for cmd in calls))
        self.assertEqual(m.RECEIPT.stat().st_mode & 0o777,0o600)
        m.keep_backup.assert_called_once_with(m.t.D)
        m.restore_and_verify.assert_called_once_with(m.t.D, 'f'*64)
        for call in m.mx_digest.call_args_list:
            self.assertEqual(call.kwargs, {'offline':True})

    def test_only_http_and_https_ports(self):
        m = self.m
        cfg = {'80/tcp':[{'HostPort':'80'}], '443/tcp':[{'HostPort':'443'}]}
        m.h.inspect = Mock(return_value=[dict(HostConfig=dict(PortBindings=cfg))])
        m.h.run = Mock(return_value=b'')
        m.ports()
        with patch.dict(cfg, {'8080/tcp': []}), self.assertRaises(RuntimeError):
            m.ports()
        with patch.dict(cfg, {'443/tcp': [{'HostPort':'8443'}]}), self.assertRaises(RuntimeError):
            m.ports()
        m.h.run.return_value = b'5000'
        with self.assertRaises(RuntimeError):
            m.ports()

    def test_policy_log_requires_both_engines(self):
        m = self.m
        for module in ('test_schedule_policy.Duty', 'test_impersonation_policy.Switch',
                       'test_staff_onboarding_policy.LegacyRoster', 'test_staff_documents_policy.StaffDocuments'):
            for engine in ('postgres', 'sqlite'):
                line = f'test_{engine} ({module}.test_{engine}) ...'
                m.require_engine_case([line+' ok'], module, engine)
                for bad in ([], [line+' skipped'], [line+' ok']*2):
                    with self.assertRaises(RuntimeError):
                        m.require_engine_case(bad, module, engine)
        with self.assertRaisesRegex(RuntimeError, 'JS'):
            m.validate_logs('# tests 47\n# pass 47\n# fail 0\n# skipped 0', '', '')

    def test_each_pinned_blob_and_template_scope(self):
        m = self.m
        ref = m.h.ref
        guard = ref(m.TARGET, 'deploy/staff-guard.py')
        for path in [m.NG_TEMPLATE, *('deploy/install-'+k+'.sql' for k in m.SQL_PINS)]:
            def drift(revision, name):
                return ref(revision, name) + (b' ' if name == path else b'')
            with self.subTest(path=path), patch.object(m.h, 'ref', drift), self.assertRaises(RuntimeError):
                m.validate_scope(guard)

    def test_rendered_config_and_stale_mount(self):
        m = self.m
        marker = '# configuration file /etc/nginx/conf.d/default.conf:\n'
        def render(template):
            return marker + template.replace('${DOMAIN}', 'demo.test').replace('$DOMAIN', 'demo.test')
        for revision in (m.BASE, m.TARGET):
            template = m.h.ref(revision, m.NG_TEMPLATE).decode()
            m.check_rendered(render(template), revision, 'demo.test')
            with self.assertRaises(RuntimeError):
                m.check_rendered(render(template)+'extra', revision, 'demo.test')
        for directive in ('client_max_body_size 2112k;', 'client_body_buffer_size 2112k;',
                          'access_log off;', '/(api/staff/)?capture/ 0;', 'location ^~ /api/staff/capture/'):
            damaged = template.replace(directive, '')
            with self.subTest(directive=directive), patch.object(m.h, 'ref', return_value=damaged.encode()), \
                    self.assertRaises(RuntimeError):
                m.check_rendered(render(damaged), m.TARGET, 'demo.test')

    def test_public_probes_all_assets_and_rejects_wrong_employee_portal(self):
        m = self.m
        m.h.nginx, m.check_rendered, m.panel = Mock(), Mock(), Mock(return_value=True)
        m.h.https = Mock(side_effect=lambda path: m.h.ref(m.TARGET, path[1:]))
        normal = b'js/app.js data-portal="panel"\n200'
        employee = b'js/app.js data-portal="employee"\n200'
        m.h.run = Mock(side_effect=[b'demo.test', b'config', normal, employee])
        with patch.object(m.h, 'ref', side_effect=lambda rev, path: path.encode()):
            m.verify_https(m.TARGET)
            self.assertEqual([c.args[0] for c in m.h.https.call_args_list], ['/'+p for p in m.STATIC_PROBES])
        self.assertEqual(m.h.run.call_args_list[1].args[-2:], ('nginx','-T'))
        self.assertTrue(m.h.run.call_args.args[-1].endswith('/empleado'))
        m.h.run.side_effect = [b'demo.test', b'config', normal, normal]
        with self.assertRaisesRegex(RuntimeError, 'empleado'):
            m.verify_https(m.TARGET)

    def test_suite_is_pinned(self):
        m = self.m
        with patch.object(m.h, 'ref', return_value=b'test_watch_performance)'):
            with self.assertRaisesRegex(RuntimeError, '测试入口'):
                m.regression_suite()

    def test_failed_isolation_restores_base_before_reopening(self):
        self.rollback_scenario(False)

    def test_failed_observation_restores_base_after_opening(self):
        self.rollback_scenario(True)

    def test_success_and_digest_drift(self):
        self.rollback_scenario(True, success=True)
        self.rollback_scenario(True, drift=True)

    def rollback_scenario(self, after_open, success=False, drift=False):
        m = self.m
        m.OLD = m.t.OLD = OLD
        h,t = m.h,m.t
        t.NEW = 'candidate'
        head = m.BASE
        events = []
        def git(*args):
            nonlocal head
            if args[0] in ('merge','reset'):
                head = args[-1]
                events.append(head)
            return head.encode()
        def run(*args,**kwargs):
            if 'config' in args:
                return b'{"services":{"app":{},"db":{},"nginx":{"image":"ng"}}}'
            if 'inspect' in args:
                return b'ng'
            if list(args)==h.DC+list(h.UP)+['nginx']:
                events.append('public')
            return b''
        def isolated(image,mx,rev):
            events.append(('isolated',image,rev))
            if image==t.NEW and not after_open:
                raise RuntimeError('static mismatch')
        h.run,h.git = run,git
        h.inspect = Mock(return_value=[{'Image':'ng'}])
        h.system,h.permissions,h.verify,h.snapshot,h.wait_for = (Mock() for _ in range(5))
        h.start_web = events.append
        h.sql = Mock(side_effect=AssertionError('unexpected SQL'))
        t.pause,t.ready,t.health = Mock(),Mock(),Mock()
        t.config = Mock(return_value={})
        t.guarded_snapshot = m.gate = Mock(return_value=b'same')
        m.workspace,m.bind_old,m.dbcheck,m.verify_image = (Mock() for _ in range(4))
        m.isolated = isolated
        m.ports = Mock()
        m.verify_https = Mock()
        h.nginx = Mock()
        m.panel = Mock(return_value=True)
        h.snapshot.return_value = b'same'
        if success:
            t.observe = Mock()
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
            self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),'public'])
            t.observe.assert_called_once()
            h.verify.assert_called_once_with(m.TARGET,'baseline')
            self.assertEqual([c.args[0] for c in m.verify_https.call_args_list],[m.TARGET]*2)
            return
        if drift:
            t.observe = Mock()
            h.snapshot.side_effect = [b'drift', b'same']
            failure = '授权计费摘要变化'
        else:
            t.observe = Mock(side_effect=RuntimeError('observation failure'))
            failure = 'observation failure' if after_open else 'static mismatch'
        with patch.object(m.signal,'signal'),self.assertRaisesRegex(RuntimeError,failure):
            m.switch(self.out,'baseline',{},b'',b'same',Mock())
        self.assertEqual(events,[m.TARGET,t.NEW,('isolated',t.NEW,m.TARGET),*(['public'] if after_open else []),
                                 m.BASE,OLD,('isolated',OLD,m.BASE),'public'])
        self.assertEqual([c.args[0] for c in m.verify_https.call_args_list],
                         [m.TARGET,m.TARGET,m.BASE] if drift else [m.TARGET,m.BASE] if after_open else [m.BASE])
        h.verify.assert_called_with(m.BASE,'baseline')
        t.health.assert_called_with(OLD,b'')
        self.assertEqual(m.dbcheck.call_count,3 if drift else 2 if after_open else 1)
        self.assertNotIn(failure,(self.out/'errors.json').read_text())

    def test_backup_lock_hardlinks_and_age(self):
        m = self.m
        daily = self.out/'daily'
        daily.mkdir()
        dump = daily/'fixture.dump'
        marker = daily/'fixture.dump.sha256'
        m.h.atomic(dump,b'backup')
        m.h.atomic(marker,m.h.run('sha256sum',dump))
        m.h.lock = m.h.idle = Mock()
        m.h.system = Mock(return_value=b'success')
        m.keep_backup(self.out)
        m.h.lock.assert_any_call(daily/'backup.lock')
        self.assertTrue(dump.samefile(self.out/'before.dump'))
        self.assertTrue(marker.samefile(self.out/'before.dump.sha256'))
        os.utime(dump,(0,0))
        with self.assertRaisesRegex(RuntimeError,'过期'):
            m.keep_backup(self.out)

    def test_scope_and_assets(self):
        m = self.m
        self.assertEqual(m.BASE,'315009f0c71ca2de8f22e29c00b3d391e1618f8c')
        self.assertEqual(m.TARGET,'c83fba9fde4c983482d01b61fa72a51a3574104c')
        self.assertEqual(m.PREVIOUS_RELEASE,'4c668279f7622bb17ca88763661a336db0b32e1c')
        self.assertEqual(m.BASE_SCRIPT,'3beec7bf446aa85d519959ffffc00ced8bfe121c973bf6f70baf79d00421755f')
        self.assertEqual(m.RECEIPT.name,'code-c83fba9.json')
        self.assertEqual(m.PREFIX,'code-c83fba9-')
        self.assertEqual([(rev[:7],len(files)) for rev,files in m.CHAIN],
                         [('2f1787d',2),('4c66827',2),('aee6b61',12),('c83fba9',5)])
        self.assertEqual(set(m.STATIC),{'static/css/staff.css','static/js/labels.js',
            *('static/js/staff/'+name+'.js' for name in ('directory','documents','preview','roster','workbench'))})
        self.assertTrue(set(m.STATIC) < set(m.STATIC_PROBES))
        manifest = m.manifest()
        self.assertIn(m.t.SES.encode()+b'  ses_feedback.py\n', manifest)
        for path in m.STATIC_PROBES:
            self.assertIn(b'  '+path.encode()+b'\n',manifest)
            self.assertTrue(m.h.ref(m.BASE,path))
        for name in m.RETIRED:
            self.assertNotIn(b'  '+name.encode()+b'\n',manifest)

    def test_each_commit_rejects_unexpected_sql_even_if_reverted(self):
        m = self.m
        git = m.h.git
        guard = m.h.ref(m.TARGET,'deploy/staff-guard.py')
        for rev,_ in m.CHAIN:
            def drift(*args):
                if '--name-status' in args and args[-1]==rev:
                    self.assertIn('--no-renames',args)
                    return git(*args)+b'M\tdeploy/unexpected.sql\n'
                return git(*args)
            with patch.object(m.h,'git',drift), self.assertRaisesRegex(RuntimeError,'清单'):
                m.validate_scope(guard)
        with self.assertRaisesRegex(RuntimeError,'维护策略'):
            m.validate_scope(guard+b'x')

    def test_offline_receipt_check_never_execs_in_live_containers(self):
        m = self.m
        m.OLD = OLD
        m.workspace = m.bind_old = m.h.healthy = m.ports = Mock()
        m.h.run = m.h.sql = m.t.health = m.prepare = m.switch = Mock(side_effect=AssertionError)
        m.t.config = Mock(return_value={'config':b'original'})
        m.mx_digest = Mock(return_value=b'host')
        m.evidence = Mock()
        for option in ('--check-evidence','--check-only'):
            m.execute(m.parse_args([option]),Mock())
            m.mx_digest.assert_called_with(offline=True)
            m.evidence.assert_called_with({'config':b'original'},b'host')

    def test_restore_only_in_disposable_postgres(self):
        m = self.m
        cid = 'a'*64
        m.t.NEW = 'candidate'
        (self.out/'before.dump').write_bytes(b'dump')
        m.capacity = m.h.wait_for = Mock()
        m.h.ref = Mock(return_value=m.h.ref(m.TARGET,'deploy/staff-snapshot.sql'))
        m.h.run = Mock(return_value=cid.encode())
        m.h.inspect = Mock(side_effect=[
            [dict(Image='pg',Mounts=[dict(Source='/data',Destination='/var/lib/postgresql/data')])],
            [dict(HostConfig=dict(NetworkMode='none',Binds=[],PortBindings={}))]])
        m.h.sql = Mock(side_effect=AssertionError)
        m.offline_modules = Mock()
        queries = []
        def replica(cmd, *, data=None, stdin=None, timeout=None):
            self.assertEqual(cmd[:4],['docker','exec','-i',cid])
            if 'pg_restore' in cmd:
                self.assertEqual(stdin.read(),b'dump')
                self.assertNotIn('--no-acl',cmd)
                return
            queries.append(data)
            if data.startswith(b'SHOW'):
                return b'160015'
            if b'module_migrations' in data:
                return b'1,2,3,4,5,6,7|2|3|t'
            if b'email_config' in data:
                return b'1|2|0|0|0|0|0\n'+b'a'*32+b'\n'
        m.replica_command = replica
        with patch.object(m.subprocess,'run') as cleanup:
            m.restore_and_verify(self.out,'d'*64)
        self.assertIn('none',m.h.run.call_args.args)
        m.offline_modules.assert_called_once_with(cid,self.out)
        cleanup.assert_called_once_with(['docker','rm','-fv',cid],timeout=60,check=True,
                                       stdout=m.subprocess.DEVNULL,stderr=m.subprocess.DEVNULL)
        self.assertTrue(all(q.startswith(b'SET default_transaction_read_only=on;') for q in queries[2:]))
        self.assertEqual(sum(b'email_config' in q for q in queries),2)
        self.assertNotRegex(b' '.join(queries),rb'(?i)(CREATE|ALTER|DROP)\s+(TABLE|DATABASE)')
        self.assertEqual(json.loads((self.out/'rehearsal.json').read_text())['versions'],
                         dict(staff=7,cases=2,payroll=3))

    def test_no_live_ddl_or_migration(self):
        m = self.m
        source = SCRIPT.read_text()
        self.assertNotRegex(source,r'(?i)\b(?:CREATE|ALTER|DROP)\s+(?:DATABASE|TABLE)\b|write=True|h\.admin\(')
        for bad in (b'1,2,3,4,5,6|2|3|t',b'1,2,3,4,5,6,7|2|2|t'):
            with self.assertRaisesRegex(RuntimeError,'模块版本'):
                m.contracts(Mock(return_value=bad))
        for bad in (b'',b'1|2|1|0|0|0|0\n'+b'a'*32+b'\n'):
            with self.assertRaisesRegex(RuntimeError,'摘要'):
                m.mail_snapshot(Mock(return_value=bad))
        with self.assertRaisesRegex(RuntimeError,'死锁'):
            m.check_output(['死锁次数 (1, 0, 0, 1)'])

    def test_browser_logs_require_named_cases(self):
        import ast
        m = self.m
        lines = ['=> 11 passed, 0 failed','VOICE_SMOKE_OK=1']
        modules = [p.stem for p in (ROOT/'tests').glob('test_*browser.py')]
        for mod in modules+['test_user_filters','test_language_regression']:
            tree = ast.parse(m.h.ref(m.TARGET,'tests/'+mod+'.py'))
            for cls in tree.body:
                if isinstance(cls,ast.ClassDef):
                    for method in cls.body:
                        if isinstance(method,ast.FunctionDef) and method.name.startswith('test_'):
                            lines.append(f'{method.name} ({mod}.{cls.name}.{method.name}) ... ok')
        self.assertEqual(len(lines)-2,18)
        log = '\n'.join(lines+['Ran 18 tests in 170.000s','','OK'])
        m.validate_browser(log)
        for missing in ('test_group_lead_browser','test_staff_onboarding_browser',
                        'test_language_regression','test_work_watch_browser','VOICE_SMOKE_OK=1','Ran 18'):
            with self.assertRaises(RuntimeError):
                m.validate_browser(log.replace(missing,'other'))

    def test_switch_cli_consumes_evidence_without_rebuild(self):
        m = self.m
        h = m.h
        m.t.D = self.out
        m.OLD = OLD
        m.prepare = Mock(side_effect=AssertionError)
        m.workspace = m.bind_old = m.capacity = m.ports = m.verify_https = m.dbcheck = Mock()
        m.keep_backup = m.t.deployment_locks = m.t.health = Mock()
        m.t.config = Mock(return_value={})
        m.mx_digest = Mock(return_value=b'mx')
        m.gate = Mock(return_value=b'snapshot')
        m.verify_image = Mock()
        h.verify = Mock(return_value='baseline')
        h.run = Mock(return_value=b'/dev/pts/1\n')
        h.maintenance_window = Mock(return_value=(0,2**40))
        m.switch = Mock()
        m.evidence = Mock(side_effect=RuntimeError('unsigned'))
        with patch.dict(os.environ,TMUX='session'), patch.object(m.sys,'stdin') as stdin, \
                patch.object(m.os,'ttyname',return_value='/dev/pts/1'):
            stdin.isatty.return_value = True
            with self.assertRaisesRegex(RuntimeError,'unsigned'):
                m.execute(m.parse_args(['--switch']),Mock())
            m.switch.assert_not_called()
            m.evidence.side_effect = None
            m.execute(m.parse_args(['--switch']),Mock())
        m.verify_image.assert_called_once()
        m.switch.assert_called_once()
        self.assertTrue((self.out/'switch-used').exists())
        self.assertTrue(m.t.require_quiet)
        self.assertFalse(any('build' in c.args for c in h.run.call_args_list))

    def test_candidate_rollback_tags_and_manifest_must_match(self):
        m = self.m
        m.t.D = self.out
        m.t.NEW = 'sha256:'+'a'*64
        m.OLD = OLD
        m.manifest = Mock(return_value=b'pinned')
        manifest = self.out/'manifest.sha256'
        manifest.write_bytes(b'pinned')
        for pair in ((OLD,OLD),(m.t.NEW,m.t.NEW)):
            m.h.run = Mock(side_effect=[i.encode() for i in pair])
            with self.assertRaisesRegex(RuntimeError,'标签'):
                m.verify_image()
        m.h.run = Mock(side_effect=[m.t.NEW.encode(),OLD.encode(),b''])
        manifest.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError,'清单'):
            m.verify_image()

    def test_module_output_requires_all_three_and_paused_mail(self):
        lines = [
            "只读、PG版本、运行账户匹配、非超级用户 ('on', '160015', True, True)",
            "数据库字节数、临时文件数及字节数、死锁次数（统计重置以来） (1600, 2, 3, 0)",
            "邮箱全部暂停 True", "无效索引数 0",
            "工资逐日明细账 v3 字段、外键、索引与最小权限检查通过",
            "分案与回款 v2 权限、规则冻结及去重索引检查通过",
            "档案 v7 全部字段、权限及索引契约通过",
            "档案字段、表权限和五项索引检查 True",
            "证件密钥格式及分机密钥区分检查 True", "ROLLBACK",
        ]
        self.m.check_output(lines)
        for i in range(len(lines)):
            with self.subTest(missing=lines[i]), self.assertRaises(RuntimeError):
                self.m.check_output(lines[:i]+lines[i+1:])
