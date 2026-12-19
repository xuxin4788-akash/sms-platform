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
    def test_window_excludes_backup_and_work(self):
        for hour,minute,allow in [(6,30,False),(6,59,False),(7,0,True),(7,59,True),(8,0,False),(15,0,False)]:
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
                    Mounts=[dict(Destination='/app/logs')])
        for env in [{},dict(SES_MX_FEEDBACK_TOPIC='wrong')]:
            with self.assertRaises(SystemExit) as result:
                GUARD['compare']([live],env)
            self.assertNotIn('original',str(result.exception))
        GUARD['compare']([live],dict(SES_MX_FEEDBACK_TOPIC='original'))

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
