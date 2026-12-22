"""Exercise the real release traps in a temporary checkout, without Docker or systemd."""
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
GUARD = runpy.run_path(str(ROOT/'deploy/staff-guard.py'))
RELEASE = ROOT/'deploy/release-staff.sh'


class StaffRelease(unittest.TestCase):
    def test_default_maintenance_windows(self):
        for hour,minute,allow in [(3,59,False),(4,0,True),(6,30,True),(10,59,True),(11,0,False),(15,0,False),
                                  (16,59,False),(17,0,True),(17,59,True),(18,0,False)]:
            now = datetime(2026,12,19,hour,minute,tzinfo=timezone.utc)
            if allow:
                GUARD['window'](now)
            else:
                with self.assertRaises(SystemExit):
                    GUARD['window'](now)

    def test_key_and_config_protection(self):
        stage = GUARD['staged']
        env = b'SES_MX_FEEDBACK_TOPIC=sample'
        new = stage(env,False)
        self.assertTrue(new.startswith(env+b'\nSTAFF_DOCUMENT_KEY='))
        self.assertEqual(new,stage(new,True))
        for bad in [env,new+new,env+b'\nSTAFF_DOCUMENT_KEY=']:
            with self.assertRaises(SystemExit):
                stage(bad,True)

    def test_detects_undeclared_or_changed_mail_settings(self):
        live = dict(Config=dict(Env=['SES_MX_FEEDBACK_TOPIC=original']),State=dict(Running=True,OOMKilled=False),
                    Mounts=[dict(Destination='/app/logs',Type='volume',Name='sms-platform_app-logs',RW=True)])
        plan = {'/app/logs': ('volume','sms-platform_app-logs',True)}
        for env in [{},dict(SES_MX_FEEDBACK_TOPIC='wrong')]:
            with self.assertRaises(SystemExit) as result:
                GUARD['compare']([live],env,plan)
            self.assertNotIn('original',str(result.exception))
        GUARD['compare']([live],dict(SES_MX_FEEDBACK_TOPIC='original'),plan)

    def test_live_compose_mount_contract(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root, patch.object(Path,'cwd',return_value=Path(root)/'app'):
            template = Path.cwd()/'templates/index.html'
            template.parent.mkdir(parents=True)
            template.write_text('page')
            secret = Path(root)/'sample'
            secret.write_text('dummy')
            mounts = [dict(type='volume',source='app-logs',target=GUARD['LOG']),
                      dict(type='bind',source=str(template),target=GUARD['TEMPLATE'],read_only=True),
                      dict(type='bind',source=str(secret),target=GUARD['SES'],read_only=True)]
            config = dict(services=dict(app=dict(volumes=mounts)),
                          volumes={'app-logs':dict(name='sms-platform_app-logs')})
            plan = GUARD['mount_plan'](config)
            live = [dict(Destination=d,Type=t,Source=s,Name=s,RW=w) for d,(t,s,w) in plan.items()]
            check = GUARD['check_mounts']
            check(live[::-1],plan)
            for bad in [live[:2],live+live[:1],live[:2]+live[:1],
                        [dict(live[0],Name='other')]+live[1:],
                        live[:2]+[dict(live[2],Source='/other')],
                        [live[0],dict(live[1],RW=True),live[2]]]:
                with self.assertRaises(SystemExit):
                    check(bad,plan)
            for changed in [dict(read_only=False),dict(target='/app/app.py'),dict(source=str(template))]:
                before = mounts[-1]
                mounts[-1] = dict(before,**changed)
                with self.assertRaises(SystemExit):
                    GUARD['mount_plan'](config)
                mounts[-1] = before

    def test_exit_trap_restores_both_workers_and_keeps_overlay(self):
        # Only use local functions. CI images need not include git.
        import shutil
        if not shutil.which('git'):
            self.skipTest('checkout test requires git')
        with tempfile.TemporaryDirectory() as root:
            command = r'''
source "$1"
git init -q -b main
git config user.email test@example.invalid
git config user.name test
echo old > code
echo original > ses_feedback.py
git add code ses_feedback.py
git commit -qm old
base=$(git rev-parse HEAD)
echo patch > ses_feedback.py
echo new > code
git commit -qm new code
target=$(git rev-parse HEAD)
d=$PWD
touch before grants
old=old-image
changed=yes
paused=yes
check_local() { grep -qx patch ses_feedback.py; }
stop_pair() { echo stopped >> actions; }
guard() { echo "$1" >> actions; }
start_pair() { echo "$1" >> actions; }
resume_timer() { echo timer >> actions; }
snapshot() { touch "$2"; }
grants() { touch "$1"; }
trap cleanup EXIT
false
'''
            result = subprocess.run(['bash','-c',command,'test',str(RELEASE)],cwd=root,
                                    capture_output=True,text=True,env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')})
            self.assertEqual(result.returncode,1,result.stderr)
            self.assertEqual((Path(root)/'code').read_text().strip(),'old',result.stderr)
            self.assertEqual((Path(root)/'ses_feedback.py').read_text().strip(),'patch')
            self.assertEqual((Path(root)/'actions').read_text().splitlines(),['stopped','restore','old-image','timer','pre'])

    def test_busy_gate_before_traffic_and_no_legacy_ddl(self):
        script = RELEASE.read_text().split('main() {')[1]
        self.assertLess(script.index('preflight'),script.index('db < "$d/install-staff.sql"'))
        self.assertLess(script.index('stop_pair'),script.index('git merge --ff-only'))
        self.assertLess(script.index('snapshot true drained'),script.index('guard apply'))
        self.assertNotIn('runtime-grants.sql',script)
        self.assertLess(script.index('    verify\n'),script.rindex('changed=no'))
