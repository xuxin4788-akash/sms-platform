"""Resolve actual Compose files with synthetic live data, no live containers or secrets."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('overview_env',ROOT/'deploy/overview-env.py')
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)
TOPIC='arn:aws:sns:us-east-1:123456789012:mx-feedback'


class Handoff(unittest.TestCase):
    def test_guard(self):
        self.assertEqual(e.staged_env(b'X=1',TOPIC),b'X=1\nSES_MX_FEEDBACK_TOPIC='+TOPIC.encode()+b'\n')
        for invalid in ('value\nX=1','${SECRET}','bad topic'):
            with self.assertRaises(SystemExit):
                e.staged_env(b'',invalid)
        with self.assertRaises(SystemExit):
            e.staged_env(b'SES_MX_FEEDBACK_TOPIC=x\nSES_MX_FEEDBACK_TOPIC=x',TOPIC)

    def test_transition(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{'PWD':tmp},clear=False):
            old = Path.cwd()
            try:
                os.chdir(tmp)
                self.simulate()
            finally:
                os.chdir(old)

    def simulate(self):
        d=Path.cwd()/'backup'
        d.mkdir()
        target=(ROOT/'docker-compose.yml').read_text()
        (d/'compose.yml').write_text(target)
        compose=Path('docker-compose.yml')
        compose.write_text(''.join(x for x in target.splitlines(True) if e.KEY not in x))
        Path('docker-compose.override.yml').write_text('services:\n  app:\n    environment:\n      SMS_DB_MODE: runtime\n')
        Path('deploy').mkdir()
        Path('deploy/watch-limits.yml').write_bytes((ROOT/'deploy/watch-limits.yml').read_bytes())
        original=b'DB_PASSWORD=example\nMAIL_REQUIRE_PERMISSION=1\n'
        Path('.env').write_bytes(original)
        (d/'.env').write_bytes(original)
        read=e.read
        env=read('docker','compose','config','--format','json')['services']['app']['environment']
        def container(name):
            return dict(Name='/'+name,Config=dict(Env=[k+'='+v for k,v in env.items()]),
                        Mounts=[dict(Type='volume',RW=True,Destination='/app/logs')])
        app,watch=container(e.LIVE),container(e.WATCH)
        app['Config']['Env'].append(e.KEY+'='+TOPIC)
        for key in ('templates','static','app.py','ses_feedback.py','mail_guard.py'):
            app['Mounts'].append(dict(Type='bind',RW=False,Destination='/app/'+key,Source=str(Path.cwd()/key)))
        def mock(*args):
            if args[:2]==('docker','inspect'):
                return app,watch
            return read(*args)
        with patch.object(e,'read',mock):
            e.main(d,'pre',True)
            self.assertEqual(Path('.env').read_bytes(),original)
            app['Mounts'][-1]['RW']=True
            with self.assertRaises(SystemExit):
                e.main(d,'pre',True)
            app['Mounts'][-1]['RW']=False
            watch['Config']['Env'].append('MAIL_UNEXPECTED=1')
            with self.assertRaises(SystemExit):
                e.main(d,'pre',True)
            watch['Config']['Env'].pop()
            e.main(d,'pre',True)
            compose.write_text(target)
            e.main(d,'apply',True)
            self.assertEqual(Path('.env').stat().st_mode & 0o777,0o600)
            app['Mounts']=app['Mounts'][:1]
            with self.assertRaises(SystemExit):
                e.main(d,'post',True)
            watch['Config']['Env'].append(e.KEY+'='+TOPIC)
            e.main(d,'post',True)
            e.main(d,'restore',True)
            self.assertEqual(Path('.env').read_bytes(),original)
            Path('.env').write_bytes(original+b'SES_MX_FEEDBACK_TOPIC=different\n')
            with self.assertRaises(SystemExit):
                e.main(d,'apply',True)
