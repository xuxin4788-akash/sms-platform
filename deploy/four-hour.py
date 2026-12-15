"""One transient systemd job; never installed as a persistent service."""
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import time

BASE = '01367e85b557b4d9ca873818ff30350c19975cdb'
ROTATION = '1cdf89cc8dcb4c034a4c0c939d1b70c487d0e64a'
BACKUP = Path('/opt/sms-platform-backup')
STOP = Path('/run/sms-main-4h.stop')


def clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def ready():
    require(git('branch', '--show-current') == 'main', '当前分支不是 main')
    run('git', 'diff', '--quiet', 'HEAD', '--')
    require(not (BACKUP / 'pending-db-rotation').exists(), '密码轮换尚未完成')
    require(not Path('.env').is_symlink() and Path('.env').is_file(), '请检查 .env')


def health():
    run('docker', 'compose', 'exec', '-T', 'app', 'python', '-B', '-', input=b"""
import os,time,urllib.request,psycopg2
with psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5) as c:
    c.set_session(readonly=True)
    with c.cursor() as cur:
        cur.execute('SELECT quota_country FROM sms_records LIMIT 0')
for i in range(40):
    try:
        with urllib.request.urlopen('http://127.0.0.1:5000/',timeout=4) as r:
            if r.status == 200: break
    except OSError: pass
    time.sleep(2)
else: raise SystemExit(1)
""")
    run('docker', 'compose', 'exec', '-T', 'nginx', 'nginx', '-t')
    run('docker', 'compose', 'exec', '-T', 'nginx', 'nginx', '-s', 'reload')


def deploy(old, target):
    run('git', 'merge-base', '--is-ancestor', old, target)
    # Changes to database/network settings require separate maintenance.
    run('git', 'diff', '--quiet', old, target, '--', 'docker-compose*.yml',
        'compose*.yaml', 'nginx/', 'deploy/rotate-db.py')
    print('开始更新', target, flush=True)
    if git('diff','--name-only',old,target,'--','.',':!deploy/',':!tests/',':!*.md',':!.github/'):
        with tempfile.NamedTemporaryFile(dir=BACKUP, suffix='.dump', delete=False) as dump:
            run('docker','compose','exec','-T','db','sh','-ec',
                'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"', stdout=dump)
            dump.seek(0)
            run('docker','compose','exec','-T','db','pg_restore','-l',
                stdin=dump, stdout=subprocess.DEVNULL)
            print('数据库备份',dump.name,flush=True)
        run('git','merge','--ff-only',target)
        run('docker','compose','build','app')
        run('docker','compose','up','-d','--no-deps','--force-recreate','app')
        health()
    else:
        run('git','merge','--ff-only',target)
    print('已同步',target,flush=True)


def watch(end):
    while clock() < end and not STOP.exists():
        try:
            run('git','fetch','--no-tags','origin','refs/heads/main:refs/remotes/origin/main',timeout=45)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            print('拉取失败，稍后重试',flush=True)
        else:
            ready()
            old, target = git('rev-parse','HEAD'), git('rev-parse','refs/remotes/origin/main')
            if old != target and clock() < end and not STOP.exists():
                deploy(old, target)
        time.sleep(max(0,min(60,end-clock())))
    print('临时自动更新已停止',flush=True)


def main():
    end = clock() + 14400
    os.chdir('/opt/sms-platform')
    os.umask(0o022)
    os.environ.pop('DB_PASSWORD',None)
    os.environ['GIT_TERMINAL_PROMPT']='0'
    lock = open('/run/sms-main-4h.lock','a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    ready()
    Path('.env').chmod(0o600)
    BACKUP.mkdir(mode=0o700,exist_ok=True)
    if git('rev-parse','HEAD') == BASE:
        run('git','merge','--ff-only',ROTATION)
        run('python3','tests/test_db_rotation.py')
        run('python3','-u','deploy/rotate-db.py')
    run('git','merge-base','--is-ancestor',ROTATION,'HEAD')
    run('docker','compose','config','-q')
    health()
    print('检查通过，开始跟踪 origin/main',flush=True)
    watch(end)


if __name__ == '__main__':
    main()
