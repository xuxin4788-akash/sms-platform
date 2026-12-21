"""No system services or production paths: exercise the release state machine."""
import contextlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

SCRIPT=Path(__file__).resolve().parents[1]/'deploy/release-staff-1b.py'


class Cutover(unittest.TestCase):
    def setUp(self):
        self.ns=runpy.run_path(str(SCRIPT))['release'].__globals__

    def test_exact_window(self):
        for offset,permitted in [(-1,False),(0,True),(3599,True),(3600,False)]:
            with patch('time.time',return_value=self.ns['START']+offset):
                if permitted:
                    self.ns['window']()
                else:
                    with self.assertRaises(RuntimeError):
                        self.ns['window']()

    def test_pinned_prerequisite(self):
        n=self.ns
        data=subprocess.check_output(["git","show",n["PRE"]+":deploy/prepare-staff-1b.sh"],cwd=SCRIPT.parents[1])
        self.assertEqual(n["sha"](data),n["PIN"])
        self.assertIn(n["TARGET"].encode(),data)

    def test_maintenance_override(self):
        n=self.ns
        with patch.dict(n,run=Mock(return_value=b'location ^~ /apply/ { access_log off; }')):
            with self.assertRaises(RuntimeError):
                n['nginx']()

    def test_observe_streams(self):
        n=self.ns
        with patch.dict(n,run=Mock(return_value=b''),mark=Mock(),healthy=Mock(return_value=[]),
                        clock=Mock(side_effect=[0,60]),panel=lambda:True):
            n['observe']({}, {}, '100')
            for name in (n['APP'],n['NG']):
                n['run'].assert_any_call('docker','logs','--since','100',name,stderr_only=name==n['NG'])
        with patch.dict(n,window=Mock()),patch('subprocess.Popen') as popen:
            child=popen.return_value.__enter__.return_value
            child.returncode=0
            child.communicate.return_value=(None,b'[crit] failure')
            self.assertEqual(n['run']('docker','logs',n['NG'],stderr_only=True),b'[crit] failure')
            self.assertEqual(popen.call_args.kwargs['stdout'],subprocess.DEVNULL)
            self.assertEqual(popen.call_args.kwargs['stderr'],subprocess.PIPE)

    def test_nginx_service_errors_only(self):
        n=self.ns
        logs=(b'GET /?status=failed HTTP/1.1\n'
              b'[error] open() "/.env" failed (13: Permission denied), client: test, request: "GET /[crit] upstream timed out"\n'
              b'[info] client prematurely closed connection while connecting to upstream\n')
        self.assertEqual(sum(n['log_counts'](n['NG'],logs)),0)
        for msg in (b'nginx: [emerg] bad config',b'[alert] failure',b'2026/12/21 07:01:00 [crit] failure',
                    b'[error] connect() failed (111: Connection refused) while connecting to upstream, client: x',
                    b'[error] upstream timed out',b'[error] no live upstreams'):
            self.assertEqual(sum(n['log_counts'](n['NG'],msg)),1,msg)

    def test_application_log_counts(self):
        n=self.ns
        for name in n['FOUR'][:3]:
            count=n['log_counts']
            self.assertEqual(sum(count(name,b'failed=0 failed: 0 ?status=failed')),0)
            for msg in (b'ERROR',b'CRITICAL',b'Worker failed to boot',b'Failed for job',b'[alert]',b'[emerg]'):
                self.assertEqual(count(name,msg)[4],1,msg)
            self.assertEqual(count(name,b'Traceback deadlock permission denied OperationalError'),[1,1,1,1,0])

    def test_review_counts(self):
        n=self.ns
        def output(a,b):
            return ('后台进程独占锁正常\n'
                    f'Data Agent 授权项 200 归属或状态待复核 {a}\n'
                    f'已指定国家但分机绑定待复核 {b}\n'
                    '版本、静态文件、数据库连接及登录页检查通过\n').encode()
        with patch.dict(n,run=Mock(return_value=output(12,3)),print=Mock()):
            baseline=n['verify'](n['BASE'])
            self.assertEqual(baseline,(12,3))
            for version in (n['BASE'],n['TARGET']):
                for pair in (baseline,(10,2),(0,0)):
                    n['run'].return_value=output(*pair)
                    self.assertEqual(n['verify'](version,baseline),pair)
                for pair in ((13,0),(0,4)):
                    n['run'].return_value=output(*pair)
                    with self.assertRaisesRegex(RuntimeError,'待复核数增加'):
                        n['verify'](version,baseline)
                for bad in (output('?',0),output(0,''),output(1,2)*2):
                    n['run'].return_value=bad
                    with self.assertRaisesRegex(RuntimeError,'计数缺失或重复'):
                        n['verify'](version,baseline)

    def test_rollback_only_before_open(self):
        for fault in ['busy','baseline','migration','summary','dbcheck','observe']:
            with self.subTest(fault=fault):
                self.simulate(fault)

    def simulate(self,fault):
        n=self.ns
        temp=Path(self.enterContext(tempfile.TemporaryDirectory()))
        work=temp/'production'
        work.mkdir()
        self.enterContext(contextlib.chdir(work))
        daily=temp/'daily'
        daily.mkdir()
        (temp/'candidate.env').write_text(''.join(f'STAFF_OSS_{i}=x\n' for i in range(5)))
        (temp/'manifest.sha256').touch()
        (temp/'.env').touch()
        (temp/'candidate.env').chmod(0o600)
        for p in ['deploy/staff-guard.py','deploy/install-staff.sql','docker-compose.yml']:
            (temp/'src'/p).parent.mkdir(parents=True,exist_ok=True)
            (temp/'src'/p).touch()
        for p in n['PAGES']:
            (temp/p).parent.mkdir(exist_ok=True,parents=True)
            (temp/p).touch()
            (work/p).parent.mkdir(parents=True,exist_ok=True)
        report=dict(OLD_IMAGE='old',CANDIDATE_IMAGE='new',PROTECTED={p:n['sha'](b'') for p in n['PAGES']})
        stage=dict(production=Mock(),configs=Mock(return_value=b''),sha=lambda f:'x',SES='test',
                   runpy=Mock(run_path=Mock(return_value=dict(compare=Mock(),mount_plan=Mock()))))
        cfg=dict(services=dict(nginx=dict(image='ng'),app=dict(environment={
            'STAFF_OSS_'+str(i):'x' for i in range(5)}),db={}))
        def command(*args,**kwargs):
            if 'deploy/backup-verified.sh' in args:
                (daily/'a.dump').touch()
                (daily/'a.dump.sha256').write_text('x')
            if 'config' in args:
                return json.dumps(cfg).encode()
            if 'image' in args or '443/tcp' in args:
                return b'ng'
            return b''
        def git(*args):
            return n['TARGET'].encode() if args[0]=='rev-parse' and fault=='observe' else n['BASE'].encode()
        mocks={k:Mock() for k in ['active','idle','clean','protected','lock','contract','config','window',
               'permissions','healthy','verify','restore','system','start_web','wait_for','nginx','dbcheck','observe']}
        mocks['config'].side_effect=lambda d,r,apply: (work/'.env').write_bytes(b'candidate' if apply else b'')
        mocks['verify'].return_value=(12,3)
        if fault=='baseline':
            mocks['verify'].side_effect=RuntimeError(fault)
        mocks['gate']=Mock(return_value=b'ok')
        mocks['snapshot']=Mock(return_value=b'ok')
        if fault=='summary':
            mocks['snapshot'].side_effect=[b'ok',b'ok',b'ok',b'changed',b'ok']
        if fault in ('busy','dbcheck','observe'):
            mocks['gate' if fault=='busy' else fault].side_effect=RuntimeError(fault)
        with patch('signal.signal'),patch('os.geteuid',return_value=0),patch('os.umask'),patch.dict(n,**mocks,
            ROOT=work,PLAN=temp/'plan',approved=lambda:(temp,report,stage),
            inspect=lambda *names:[dict(Image='ng' if i==n['NG'] else 'old') for i in names],
            git=git,ref=lambda *a:b'',run=command,clone=lambda name:b'meta',
            sql=Mock(side_effect=RuntimeError('migration') if fault=='migration' else None)):
            with self.assertRaises(RuntimeError):
                n['release']()
            self.assertEqual(mocks['restore'].called,fault in ('migration','summary','dbcheck'))
            if fault in ('busy','baseline'):
                mocks['system'].assert_not_called()
            else:
                version=n['TARGET'] if fault=='observe' else n['BASE']
                self.assertEqual(mocks['verify'].call_args_list,[call(n['BASE']),call(version,(12,3))])
            if fault=='observe':
                mocks['observe'].assert_called_once()
                self.assertFalse(n['rollback'] and mocks['restore'].called)
            if fault=='dbcheck':
                mocks['config'].assert_called_with(temp,report,False)
                mocks['start_web'].assert_called_with('old')
