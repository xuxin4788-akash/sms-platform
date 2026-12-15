"""Manual Compose maintenance: python3 deploy/rotate-db.py [--recover]."""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BACKUPS = ROOT.parent / (ROOT.name + '-backup')
ENV = ROOT / '.env'
PENDING = BACKUPS / 'pending-db-rotation'
COMPOSE = ['docker', 'compose']


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args, data=None, output=subprocess.PIPE, env=None):
    # Do not echo interpolated Compose errors, SQL or secrets.
    result = subprocess.run(args, input=data, stdout=output, stderr=subprocess.PIPE, env=env)
    require(result.returncode == 0, '命令失败 ' + ' '.join(args[:3]))
    return result.stdout


def write_private(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.env.rotate-', delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def with_password(original, password):
    require(re.fullmatch(rb'[A-Za-z0-9_.~-]+', password), '仅支持 URL 安全字符，原配置未变更')
    pattern = rb'(?m)^[ \t]*(?:export[ \t]+)?DB_PASSWORD[ \t]*=[^\n]*'
    result, n = re.subn(pattern, b'DB_PASSWORD=' + password, original)
    require(n <= 1, '重复的 DB_PASSWORD')
    return result if n else original + b'\nDB_PASSWORD=' + password + b'\n'


def config(path):
    cfg = json.loads(run(*COMPOSE, '--env-file', str(path), 'config', '--format', 'json'))
    db = cfg['services']['db']
    app = cfg['services']['app']
    require(not db.get('ports') and not db.get('network_mode'), '数据库网络配置异常')
    password = db['environment']['POSTGRES_PASSWORD']
    require(app['environment']['DATABASE_URL'] ==
            'postgresql://sms_user:' + password + '@db:5432/sms_platform', '应用配置不一致')
    return cfg, password.encode()


def db_sql(sql):
    return run(*COMPOSE, 'exec', '-T', 'db', 'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1',
               '-U', 'sms_user', '-d', 'sms_platform', data=sql)


def cluster():
    return db_sql(b'SELECT system_identifier FROM pg_control_system();').strip()


def check_app(expected):
    result = run(*COMPOSE, 'exec', '-T', 'app', 'python', '-B', '-', data=b"""
import os, psycopg2
with psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5) as conn:
    conn.set_session(readonly=True)
    with conn.cursor() as c:
        c.execute('SELECT system_identifier FROM pg_control_system()')
        print(c.fetchone()[0])
        c.execute('SELECT quota_country FROM sms_records LIMIT 0')
""")
    require(result.strip() == expected, '应用连接的数据库不一致')


def switch(path, identifier):
    _, password = config(path)
    write_private(ENV, path.read_bytes())
    run(*COMPOSE, 'up', '-d', '--no-recreate', '--no-deps', '--pull', 'never', '--wait', '--wait-timeout', '90', 'db')
    require(cluster() == identifier, '集群标识不一致')
    print('暂停应用，更新数据库口令及容器配置', flush=True)
    run(*COMPOSE, 'stop', '-t', '60', 'app')
    # psql hashes the password client-side. No cleartext SQL or shell arguments.
    db_sql(b"SET password_encryption='scram-sha-256';\n\\password sms_user\n" +
           password + b'\n' + password + b'\n')
    for service in ('db', 'app'):
        run(*COMPOSE, 'up', '-d', '--no-deps', '--force-recreate', '--pull', 'never',
            '--no-build', '--wait', '--wait-timeout', '120', service)
    require(cluster() == identifier, '重建后集群标识不一致')
    check_app(identifier)
    run(*COMPOSE, 'exec', '-T', 'nginx', 'nginx', '-t')
    run(*COMPOSE, 'exec', '-T', 'nginx', 'nginx', '-s', 'reload')
    run(*COMPOSE, 'exec', '-T', 'app', 'python', '-B', '-', data=b"""
import urllib.request, time
for i in range(40):
    try:
        with urllib.request.urlopen('http://127.0.0.1:5000/',timeout=4) as response:
            if response.status == 200: break
    except OSError: pass
    time.sleep(2)
else: raise SystemExit(1)
""")


def recover():
    require(PENDING.is_file(), '没有未完成的轮换')
    directory = Path(PENDING.read_text())
    switch(directory / 'rollback.env', (directory / 'cluster').read_bytes())
    PENDING.unlink()
    print('已恢复旧口令、配置及应用连接。请排查后再轮换。')


def rotate():
    require(not PENDING.exists(), '存在未完成的轮换，请先执行 --recover')
    directory = Path(tempfile.mkdtemp(prefix='rotate-', dir=BACKUPS))
    original = ENV.read_bytes()
    new = directory / 'next.env'
    secret = secrets.token_hex(32).encode()
    write_private(new, with_password(original, secret))
    cfg, resolved = config(new)
    require(resolved == secret, '新密码受其他环境配置覆盖')
    ids = {}
    for name in ('db', 'app'):
        cid = run(*COMPOSE, '--env-file', str(new), 'ps', '-q', name).strip().decode()
        require(cid, name + ' 未运行')
        ids[name] = json.loads(run('docker', 'inspect', cid))[0]
        image = cfg['services'][name].get('image') or cfg['name'] + '-' + name
        require(run('docker','image','inspect','-f','{{.Id}}',image).strip().decode()
                == ids[name]['Image'], name + ' 镜像变化，请先核对')
    volume = cfg['volumes']['postgres-data']['name']
    require(any(m.get('Name') == volume and m['Destination'] == '/var/lib/postgresql/data'
                for m in ids['db']['Mounts']), '数据卷不匹配')
    def setting(service, key):
        return next(s.split('=',1)[1] for s in ids[service]['Config']['Env'] if s.startswith(key+'='))
    old = setting('db','POSTGRES_PASSWORD').encode()
    if re.search(rb'(?m)^[ \t]*(?:export[ \t]+)?DB_PASSWORD[ \t]*=[ \t]*[^\s#]', original):
        require(config(ENV)[1] == old, '文件与容器中的密码配置不一致，停止')
    for name in ('db','app'):
        current = dict(item.split('=',1) for item in ids[name]['Config']['Env'])
        for k, value in cfg['services'][name]['environment'].items():
            if k not in ('POSTGRES_PASSWORD','DATABASE_URL'):
                require(current.get(k) == value, name + ' 存在其他环境配置差异，停止')
    rollback = directory / 'rollback.env'
    write_private(rollback, with_password(original, old))
    previous, prior = config(rollback)
    require(prior == old and previous['services']['app']['environment']['DATABASE_URL']
            == setting('app','DATABASE_URL'), '现有数据库和应用配置不一致')
    # Use the private backup for preflight even when the old .env had no DB_PASSWORD.
    COMPOSE.extend(['--env-file', str(rollback)])
    identifier = cluster()
    require(identifier.isdigit(), '无法确认原集群')
    check_app(identifier)
    write_private(directory / 'cluster', identifier)
    dump = directory / 'database.dump'
    with dump.open('xb') as f:
        run(*COMPOSE, 'exec','-T','db','pg_dump','-Fc','-U','sms_user','-d','sms_platform', output=f)
    with dump.open('rb') as f:
        subprocess.run([*COMPOSE,'exec','-T','db','pg_restore','-l'], stdin=f,
                       stdout=subprocess.DEVNULL, check=True)
    del COMPOSE[-2:]
    require(ENV.read_bytes() == original, '备份期间 .env 发生变化，停止')
    print('备份目录检查通过', directory, flush=True)
    write_private(PENDING, str(directory).encode())
    try:
        switch(new, identifier)
    except (Exception, KeyboardInterrupt):
        print('轮换异常，正在尝试恢复旧配置', flush=True)
        recover()
        raise
    PENDING.unlink()
    new.unlink()
    print('轮换成功，数据库标识、内网连接、首页及 Nginx 检查通过')


if __name__ == '__main__':
    os.chdir(ROOT)
    os.umask(0o077)
    try:
        require(sys.argv[1:] in ([], ['--recover']), '仅支持 --recover 或不带参数')
        require('DB_PASSWORD' not in os.environ, '请先 unset DB_PASSWORD')
        require(ENV.is_file() and not ENV.is_symlink() and ENV.stat().st_uid == os.geteuid(),
                '请用 .env 文件所有者执行，并确认文件不是符号链接')
        ENV.chmod(0o600)
        BACKUPS.mkdir(mode=0o700,exist_ok=True)
        lock = (BACKUPS / 'rotation.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recover() if sys.argv[1:] else rotate()
    except Exception as err:
        sys.exit(str(err) if isinstance(err, RuntimeError) else '操作中止 ' + type(err).__name__)
