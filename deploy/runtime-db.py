"""Manual switch for the standard production Compose project, with rollback."""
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
BACKUP = ROOT.parent / (ROOT.name + '-backup')
ENV = ROOT / '.env'
OVERRIDE = ROOT / 'docker-compose.override.yml'
CONFIG = b"""# Managed by deploy/runtime-db.py
services:
  app:
    environment:
      SMS_DB_MODE: runtime
      DATABASE_URL: postgresql://sms_runtime:${SMS_RUNTIME_PASSWORD:?missing runtime password}@db:5432/sms_platform
"""
DC = ['docker', 'compose']
BASE = DC + ['-f', 'docker-compose.yml']


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def put(path, data):
    with tempfile.NamedTemporaryFile(dir=ROOT, prefix='.env.rotate-', delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def sql(data):
    subprocess.run(BASE + ['exec','-T','db','psql','-Xq','-v','ON_ERROR_STOP=1',
                            '-U','sms_user','-d','sms_platform'], input=data, check=True)


def migrate(*, bootstrap=False):
    # Existing sites must not run unrelated legacy DDL on users or mail.
    scripts = ('runtime-grants.sql',) if bootstrap else ()
    for name in (*scripts, 'install-staff.sql'):
        sql((ROOT/'deploy'/name).read_bytes())


def verify_document_key(app, live):
    key = app.get('STAFF_DOCUMENT_KEY') or ''
    if key:
        require(re.fullmatch('[0-9a-fA-F]{64}', key) and
                key.lower() != (app.get('EXTENSION_KEY') or '').lower(), '请配置独立的证件密钥')
    if live:
        require(live.lower() == key.lower(), '现有证件密钥与 Compose 不一致，停止切换')


def verify(role):
    config = json.loads(subprocess.check_output(DC + ['config','--format','json']))
    app = config['services']['app']['environment']
    container = subprocess.check_output(DC + ['ps','-q','app'], text=True).strip()
    env = json.loads(subprocess.check_output(['docker','inspect','--format','{{json .Config.Env}}',container]))
    verify_document_key(app, dict(item.split('=',1) for item in env if '=' in item).get('STAFF_DOCUMENT_KEY'))
    require(app['DATABASE_URL'].startswith('postgresql://' + role + ':'), 'Compose 未加载预期账户')
    require(not config['services']['db'].get('ports'), '数据库仍有外部映射')
    if role == 'sms_runtime':
        require(app.get('SMS_DB_MODE') == 'runtime' and
                config['services']['db']['environment']['POSTGRES_PASSWORD'] not in app['DATABASE_URL'],
                '数据库账户没有正确分离')
    subprocess.run(DC + ['exec','-T','app','python','-B','-',role], check=True, input=b"""
import os,sys,psycopg2,urllib.request,time
try:
    with psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5) as conn:
        with conn.cursor() as c:
            c.execute("SELECT current_user, current_database()")
            if c.fetchone() != (sys.argv[1],'sms_platform'): raise ValueError()
            c.execute('SELECT quota_country FROM sms_attempts LIMIT 0')
            c.execute('SELECT id FROM users LIMIT 0')
            if sys.argv[1]=='sms_runtime':
                c.execute("SELECT has_table_privilege('users','DELETE'),has_table_privilege('access_history','UPDATE'),has_schema_privilege('public','CREATE')")
                if any(c.fetchone()): raise ValueError()
                c.execute("SELECT rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=current_user")
                if any(c.fetchone()): raise ValueError()
                c.execute("SELECT has_table_privilege('access_history','DELETE'),has_table_privilege('send_logs','UPDATE'),has_table_privilege('sms_attempts','UPDATE')")
                if any(c.fetchone()): raise ValueError()
except Exception:
    sys.exit('Database role check failed')
for _ in range(40):
    try:
        with urllib.request.urlopen('http://127.0.0.1:5000/',timeout=4) as r:
            if r.status==200: break
    except OSError: pass
    time.sleep(2)
else: sys.exit('App health check failed')
print('Database and HTTP OK', sys.argv[1])
""")


def restart(role):
    subprocess.run(DC + ['up','-d','--no-deps','--no-build','--pull','never','--force-recreate','app'],check=True)
    verify(role)
    subprocess.run(DC + ['exec','-T','nginx','nginx','-t'],check=True)
    subprocess.run(DC + ['exec','-T','nginx','nginx','-s','reload'],check=True)


def rollback():
    require(OVERRIDE.read_bytes() == CONFIG, '无法识别覆盖文件，停止')
    OVERRIDE.unlink()
    restart('sms_user')
    sql(b'ALTER ROLE sms_runtime NOLOGIN PASSWORD NULL;')
    put(ENV, re.sub(rb'(?m)^SMS_RUNTIME_PASSWORD=[0-9a-f]{64}\n?', b'', ENV.read_bytes()))
    print('已恢复维护账户连接，并停用业务角色')


def apply():
    if OVERRIDE.exists():
        require(OVERRIDE.read_bytes() == CONFIG, '已有其他 Compose 覆盖文件，停止')
        verify('sms_runtime')
        migrate()
        return
    verify('sms_user')
    original = ENV.read_bytes()
    require(re.search(rb'(?m)^DB_PASSWORD=[a-f0-9]{64}$',original), '请先完成数据库密码轮换')
    require(b'SMS_RUNTIME_PASSWORD=' not in original, '已有业务密码配置，停止')
    cfg = json.loads(subprocess.check_output(DC + ['config','--format','json']))
    dbpass = cfg['services']['db']['environment']['POSTGRES_PASSWORD']
    require(cfg['services']['app']['environment']['DATABASE_URL'] ==
            'postgresql://sms_user:' + dbpass + '@db:5432/sms_platform', '维护账户配置不一致')
    with tempfile.NamedTemporaryFile(prefix='runtime-',dir=BACKUP,suffix='.dump',delete=False) as dump:
        subprocess.run(BASE + ['exec','-T','db','pg_dump','-Fc','-U','sms_user','-d','sms_platform'],
                       stdout=dump,check=True)
        dump.seek(0)
        subprocess.run(BASE + ['exec','-T','db','pg_restore','-l'],stdin=dump,
                       stdout=subprocess.DEVNULL,check=True)
        print('备份目录验证通过', dump.name, flush=True)
    subprocess.run(DC + ['build','app'],check=True)
    subprocess.run(DC + ['run','--rm','-T','--no-deps','app','python','-c',
                        "import pathlib,sys;sys.exit('SMS_DB_MODE' not in pathlib.Path('app.py').read_text())"],check=True)
    migrate(bootstrap=True)
    password = secrets.token_hex(32).encode()
    require(ENV.read_bytes()==original and not OVERRIDE.exists(), '配置发生变化，停止')
    try:
        sql(b"SET password_encryption='scram-sha-256';\n\\password sms_runtime\n"
            + password + b'\n' + password + b'\nALTER ROLE sms_runtime LOGIN;\n')
        put(ENV, original + b'\nSMS_RUNTIME_PASSWORD=' + password + b'\n')
        put(OVERRIDE, CONFIG)
        restart('sms_runtime')
    except (Exception,KeyboardInterrupt):
        if OVERRIDE.exists():
            rollback()
        else:
            put(ENV,original)
            sql(b'ALTER ROLE sms_runtime NOLOGIN PASSWORD NULL;')
        raise
    print('切换成功，应用使用 sms_runtime，数据库容器未重建')


def main():
    os.chdir(ROOT)
    os.umask(0o077)
    require(not any(k in os.environ for k in ('COMPOSE_FILE','DB_PASSWORD','SMS_RUNTIME_PASSWORD')),
            '请取消 shell 中的 Compose 文件及数据库密码覆盖')
    require(ENV.is_file() and not ENV.is_symlink() and ENV.stat().st_uid==os.geteuid(), '请核对 .env')
    require(not OVERRIDE.is_symlink() and not (ROOT/'docker-compose.override.yaml').exists(), '检查覆盖文件')
    require(not (BACKUP/'pending-db-rotation').exists(), '轮换尚未完成')
    if sys.argv[1:]==['check']:
        verify('sms_runtime')
        return
    if ROOT == Path('/opt/sms-platform'):
        window = open('/run/sms-main-4h.lock','a')
        try:
            fcntl.flock(window,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit('四小时更新任务仍在运行，请在结束后切换')
    ENV.chmod(0o600)
    BACKUP.mkdir(mode=0o700,exist_ok=True)
    with (BACKUP/'rotation.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if sys.argv[1:]==['migrate']:
            migrate()
        elif sys.argv[1:]==['apply']:
            apply()
        elif sys.argv[1:]==['rollback']:
            rollback()
        else:
            sys.exit('apply | migrate | check | rollback')


if __name__=='__main__':
    main()
