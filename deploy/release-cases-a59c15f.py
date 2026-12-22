"""Cases v1. Run outside the production checkout with python3 -IBu."""

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types

# Production advanced through release tooling only. Its app image is still the
# verified c82b2c6 build. Restore the exact checkout and image independently.
BASE = 'f19e0e5c4a177794c43732fce43fa12d4a46a9c4'
TARGET = 'a59c15f31e84acc943d080afa01485e48a2e374b'
OLD = 'sha256:544453447338e9a16242ee53130fda7764f5deb749484c3123d659a47f289db7'
ROOT = Path('/opt/sms-platform')
BACKUP = ROOT.parent / 'sms-platform-backup'
PREFIX = 'cases-a59c15f-'
RECEIPT = BACKUP / 'cases-a59c15f.json'
QA = 'sms-local:staff-browser-qa'
TENANT_PIN = '4016c520d7ee5aba364c9b0f3898ac76d6ac970ed465d087a79d568c6b9290a5'
# The verified application commit predates the lunch window. Fetch the
# reviewed guard by immutable blob, independently of the app and receipt.
GUARD_BLOB = '68e8a2d5fd277ab7108488518e13f317a3e2cbe4'
GUARD_PIN = 'b44baeccd6ed10dd00dfa60d27ed6754f8fc91d4e1e1872d0575434c2a7326a7'
t = types.ModuleType('tenant')
h = None


def load():
    global h

    # Load only immutable helpers, never their old CLI or database migration.
    def source(name):
        return subprocess.check_output(['git', 'show', TARGET + ':deploy/' + name], stderr=subprocess.DEVNULL)

    tenant = source('release-tenant-c82b2c6.py')
    if hashlib.sha256(tenant).hexdigest() != TENANT_PIN:
        raise RuntimeError('发布辅助脚本摘要异常')
    exec(compile(tenant, 'tenant', 'exec'), vars(t))
    h = t.h
    staff = source('release-staff-1b.py')
    if hashlib.sha256(staff).hexdigest() != t.PIN:
        raise RuntimeError('切服辅助脚本摘要异常')
    exec(compile(staff, 'staff_release', 'exec'), vars(h))
    h.BASE = t.B = BASE
    h.TARGET = t.T = TARGET
    t.OLD = OLD
    h.START, h.END = 0, int(time.time()) + 7200
    guard = h.git('cat-file', 'blob', GUARD_BLOB)
    h.check(h.sha(guard) == GUARD_PIN, '维护窗口脚本摘要异常')
    policy = {'__name__': 'guard'}
    exec(compile(guard, 'staff-guard', 'exec'), policy)
    h.maintenance_window = policy['window']
    h.check(h.git('rev-parse', TARGET + '^{commit}').strip() == TARGET.encode(), '目标提交不符')
    h.git('merge-base', '--is-ancestor', BASE, TARGET)
    h.git(
        'diff',
        '--quiet',
        BASE,
        TARGET,
        '--',
        'requirements.txt',
        'Dockerfile',
        'docker-compose.yml',
        'nginx',
        'ses_feedback.py',
        'deploy/*.sql',
        ':!deploy/install-cases.sql',
    )
    h.git('diff', '--quiet', '--diff-filter=D', BASE, TARGET)


def set_window(any_time, now):
    if any_time:
        h.START, h.END = 0, int(now.timestamp()) + 7200
        return
    h.START, h.END = h.maintenance_window(now)


def keep_backup(out):
    daily = BACKUP / 'daily'
    h.idle()
    h.lock(daily / 'backup.lock')
    h.idle()
    h.check(
        h.system('show', 'sms-verified-backup.service', '-p', 'Result', '--value') == b'success',
        '备份服务异常',
    )
    marker = max(daily.glob('*.dump.sha256'), key=lambda p: p.lstat().st_mtime_ns, default=None)
    h.check(marker is not None, '缺少备份')
    dump = marker.with_suffix('')
    for path in (marker, dump):
        t.check_private(path, 0o600)
        st = path.stat()
        h.check(st.st_size and 0 <= time.time() - st.st_mtime <= 30 * 3600, '备份为空、过期或时间异常')
    digest = h.run('sha256sum', dump, timeout=300)
    h.check(marker.read_bytes() == digest, '备份摘要或路径不符')
    os.link(dump, out / 'before.dump')
    os.link(marker, out / 'before.dump.sha256')
    h.print('备份验证及硬链接留存通过', dump.name)
    return digest.split()[0].decode()


# In the disposable clone only, compare every pre-existing public table, including
# historical ciphertext. Exclude just the cases installation and its registry row.
HISTORY = rb"""
BEGIN READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SELECT format('SELECT %L,count(*),sum(hashtextextended(row_to_json(x)::text,0)),
               bit_xor(hashtextextended(row_to_json(x)::text,1)) FROM public.%I x %s',
               tablename,tablename,CASE WHEN tablename='module_migrations'
               THEN 'WHERE module IS DISTINCT FROM ''cases''' ELSE '' END)
FROM pg_tables WHERE schemaname='public' AND tablename NOT IN
('case_stages','case_account_stages','case_clients','case_rule_versions','case_import_batches',
 'case_assignments','case_repayments','case_import_issues') ORDER BY tablename
\gexec
ROLLBACK;
"""


def contracts():
    # Execute both schema readers inside the pinned candidate, without any secrets.
    return h.run(
        'docker',
        'run',
        '--rm',
        '--pull=never',
        '--network',
        'none',
        '--read-only',
        '--entrypoint',
        'python',
        t.NEW,
        '-B',
        '-c',
        'import staff.schema,cases.schema;print(staff.schema.contract());print(cases.schema.contract())',
    )


def rehearsal(out, script, checks):
    h.mark('隔离 PG16 恢复及原表摘要')
    size = int(h.sql('SELECT pg_database_size(current_database());'))
    h.check(shutil.disk_usage(BACKUP).free > 4 * size + 2**30, '恢复演练空间不足')
    image = h.inspect('sms-platform-db')[0]['Image']
    cid = (
        h.run(
            'docker',
            'run',
            '--rm',
            '--pull=never',
            '-d',
            '--network',
            'none',
            '--cpus',
            '0.75',
            '--memory',
            '896m',
            '--shm-size',
            '128m',
            '--log-driver',
            'none',
            '-e',
            'POSTGRES_HOST_AUTH_METHOD=trust',
            '-e',
            'POSTGRES_USER=sms_user',
            '-e',
            'POSTGRES_DB=sms_platform',
            image,
            '-c',
            'shared_buffers=96MB',
        )
        .decode()
        .strip()
    )
    h.check(re.fullmatch('[0-9a-f]{64}', cid), '临时数据库标识异常')
    base = ['docker', 'exec', '-i', cid]

    def query(data, role='sms_user', file='-'):
        return h.run(
            *base,
            'psql',
            '-XqAt',
            '-v',
            'ON_ERROR_STOP=1',
            '-v',
            'quiet=false',
            '-U',
            role,
            '-d',
            h.LIVE,
            '-f',
            file,
            data=data,
            timeout=1200,
        )

    def summary():
        rows = query(HISTORY)
        h.check(
            b'staff_profiles|' in rows and b'email_records|' in rows and b'users|' in rows, '副本历史摘要缺失'
        )
        return h.sha(rows + query(h.ref(TARGET, 'deploy/staff-snapshot.sql')))

    try:
        cfg = h.inspect(cid)[0]['HostConfig']
        h.check(cfg['NetworkMode'] == 'none' and not cfg['Binds'] and not cfg['PortBindings'], '副本隔离异常')
        h.wait_for(lambda: h.run(*base, 'pg_isready', '-h', '127.0.0.1', '-U', 'sms_user') is not None, 90)
        h.check(query(b'SHOW server_version_num;').startswith(b'16'), '要求 PG16')
        query(
            b'CREATE ROLE sms_runtime LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;'
        )
        with (out / 'before.dump').open('rb') as f:
            subprocess.run(
                [*base, 'pg_restore', '--exit-on-error', '-U', 'sms_user', '-d', h.LIVE],
                stdin=f,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1200,
                check=True,
            )
        before = summary()
        h.run(*base, 'sh', '-ec', 'mkdir -p /tmp/deploy; cat > /tmp/deploy/install-cases.sql', data=script)
        for step in (1, 2):
            h.mark(f'副本安装 {step}/2、双契约与历史摘要复核')
            query(None, file='/tmp/deploy/install-cases.sql')
            query(checks, 'sms_runtime')
            h.check(summary() == before, '副本原表或授权计费摘要变化')
        return before
    finally:
        subprocess.run(
            ['docker', 'rm', '-fv', cid],
            check=True,
            timeout=60,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def tags():
    suffix = t.D.name.removeprefix(PREFIX)
    return 'sms-local:cases-a59c15f-' + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'


def manifest():
    files = {}
    with tarfile.open(fileobj=io.BytesIO(h.git('archive', TARGET))) as archive:
        for item in archive:
            if item.isdir():
                continue
            h.check(item.isfile(), '目标存在特殊文件')
            files[item.name] = h.sha(archive.extractfile(item).read())
    files['ses_feedback.py'] = t.SES
    # Build context uses the target .dockerignore. No host working tree files.
    return ''.join(
        f'{digest}  {name}\n'
        for name, digest in sorted(files.items())
        if not name.startswith('.github/') and name != '.dockerignore'
    ).encode()


def verify_image():
    for tag, image in zip(tags(), (t.NEW, OLD)):
        h.check(
            h.run('docker', 'image', 'inspect', '-f', '{{.Id}}', tag).decode().strip() == image,
            '镜像标签变化',
        )
    data = manifest()
    h.check((t.D / 'manifest.sha256').read_bytes() == data, '目标清单变化')
    h.run(
        'docker',
        'run',
        '--rm',
        '--read-only',
        '--network',
        'none',
        '--pull=never',
        '-i',
        '-w',
        '/app',
        '--entrypoint',
        'sha256sum',
        t.NEW,
        '-c',
        '-',
        data=data,
    )


def validate_logs(logs, browser):
    lines = logs.rstrip().splitlines()
    h.check(
        all(x in lines for x in ('# pass 24', '# fail 0', '# skipped 0'))
        and 'dragging from dialog to backdrop never dismisses a form or a viewer' in logs,
        'JS / modal',
    )
    skips = sorted(x.split(' ... skipped ')[1] for x in lines if ' ... skipped ' in x)
    expected = ['PostgreSQL snapshot only', 'requires PostgreSQL']
    if len(skips) == 3:
        expected.append('checkout test requires git')
    h.check(
        skips == sorted(map(repr, expected))
        and lines[-1] == f'OK (skipped={len(expected)})'
        and any(x.startswith('Ran 181 tests ') for x in lines),
        'Python 回归或跳过项异常',
    )
    for mod in (
        'test_cases_import_policy.Analytics',
        'test_cases_import_policy.Cases',
        'test_staff_onboarding_policy.TenantIsolation',
        'test_staff_attachments_policy.AttachmentPolicy',
        'test_contact_page_policy.ContactPage',
        'test_watch_accuracy.WatchAccuracyTest',
    ):
        for engine in ('postgres', 'sqlite'):
            t.require_case(lines, mod, engine)
    for mod in ('test_module_boundaries', 'test_timezone_audit'):
        h.check('(' + mod + '.' in logs, '缺少 ' + mod)
    h.check(browser.rstrip().endswith('\nOK') and re.search(r'(?m)^Ran 16 tests ', browser), 'Chromium')
    for mod in (
        'test_cases_browser',
        'test_sms_browser',
        'test_staff_onboarding_browser',
        'test_language_regression',
    ):
        h.check('(' + mod + '.' in browser, '缺少 ' + mod)
    h.print('JS 24，Python 181（预期跳过', len(expected), '），Chromium 16 通过')


def receipt(config, mx):
    logs = {}
    for name in ('tests.log', 'browser.log', 'manifest.sha256', 'rehearsal.json'):
        t.check_private(t.D / name, 0o600)
        logs[name] = h.sha((t.D / name).read_bytes())
    trial = json.loads((t.D / 'rehearsal.json').read_bytes())
    h.check(
        trial['installs'] == 2 and all(re.fullmatch('[0-9a-f]{64}', trial[k]) for k in ('history', 'backup')),
        '副本演练凭据异常',
    )
    validate_logs((t.D / 'tests.log').read_text(), (t.D / 'browser.log').read_text())
    verify_image()
    return dict(
        EVIDENCE_OK=1,
        target=TARGET,
        base=BASE,
        image=t.NEW,
        rollback=OLD,
        directory=t.D.name,
        files=logs,
        protected={k: h.sha(v) for k, v in config.items()},
        mx=h.sha(mx),
    )


def evidence(config, mx):
    t.check_private(RECEIPT, 0o600)
    saved = json.loads(RECEIPT.read_bytes())
    h.check(
        re.fullmatch(PREFIX + '[a-z0-9_]{8}', saved['directory'])
        and re.fullmatch('sha256:[0-9a-f]{64}', saved['image'])
        and saved['image'] != OLD,
        '候选清单无效',
    )
    t.D = BACKUP / saved['directory']
    t.NEW = saved['image']
    t.check_private(t.D, 0o700)
    h.check(saved == receipt(config, mx), '证据或受保护文件变化')
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def prepare():
    h.clean()
    original = t.config()
    mx = h.run('docker', 'exec', h.APP, 'sha256sum', t.MX)
    t.health(OLD, mx)
    h.dbcheck()
    h.snapshot(False)
    for image in ('postgres:16-alpine', 'node:22-alpine', QA):
        h.run('docker', 'image', 'inspect', image)
    t.D = Path(tempfile.mkdtemp(dir=BACKUP, prefix=PREFIX))
    h.print('隔离记录目录', t.D)
    h.mark('校验备份')
    digest = keep_backup(t.D)
    src = t.D / 'src'
    src.mkdir()
    h.run('tar', '-x', '-C', src, data=h.git('archive', TARGET))
    (src / 'ses_feedback.py').write_bytes(original['ses_feedback.py'])
    tag, rollback = tags()
    h.run('docker', 'tag', OLD, rollback)

    def logged(name, *cmd, data=None):
        h.mark(name)
        with (t.D / name).open('xb') as log:
            subprocess.run(
                cmd,
                input=data,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=min(1800, h.END - time.time()),
                check=True,
            )

    logged(
        'build.log',
        'docker',
        'build',
        '--network',
        'none',
        '--pull=false',
        '-t',
        tag,
        '-f',
        '-',
        src,
        data=f'FROM {rollback}\nWORKDIR /app\nCOPY . /app/\n'.encode(),
    )
    t.NEW = h.run('docker', 'image', 'inspect', '-f', '{{.Id}}', tag).decode().strip()
    h.check(t.NEW != OLD, '候选镜像异常')
    h.atomic(t.D / 'manifest.sha256', manifest())
    verify_image()
    history = rehearsal(t.D, h.ref(TARGET, 'deploy/install-cases.sql'), contracts())
    h.atomic(t.D / 'rehearsal.json', json.dumps(dict(backup=digest, history=history, installs=2)).encode())
    logged('tests.log', 'bash', src / 'deploy/test-mail-image.sh', t.NEW, '--staff')
    modules = sorted(p.stem for p in (src / 'tests').glob('test_*browser.py'))
    logged(
        'browser.log',
        'docker',
        'run',
        '--rm',
        '--pull=never',
        '--network',
        'none',
        '--cpus',
        '1',
        '--memory',
        '1280m',
        '--shm-size',
        '256m',
        '-v',
        f'{src}:/source:ro',
        '--entrypoint',
        'sh',
        QA,
        '-ec',
        'mkdir /qa && cp -a /source/. /qa/ && cd /qa && exec env -i '
        'PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp APP_ENVIRONMENT=test '
        'ENABLE_IN_PROCESS_WORKERS=0 PYTHONPATH=.:tests AWS_EC2_METADATA_DISABLED=true '
        'python3 -B -m unittest -v "$@"',
        'qa',
        *modules,
        'test_language_regression',
    )
    h.clean()
    h.check(t.config() == original, '构建期间配置变化')
    t.health(OLD, mx)
    h.snapshot(False)
    h.atomic(RECEIPT, json.dumps(receipt(original, mx), sort_keys=True).encode())
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def gate(reserve):
    h.window(reserve)
    h.idle()
    h.clean()
    h.check(
        h.sql(
            "SELECT current_database()='sms_platform' AND current_user='sms_user' AND "
            "current_setting('server_version_num')::int BETWEEN 160000 AND 169999 AND "
            "pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=current_database();"
        )
        == b't\n',
        '数据库版本或属主异常',
    )
    h.check(h.sql("SELECT count(*) FROM pg_index WHERE NOT indisvalid;") == b'0\n', '索引异常')
    return t.guarded_snapshot()


def migrate(checks):
    h.mark('停写安装 cases v1，复核 staff v2 与 cases v1')
    script = h.ref(TARGET, 'deploy/install-cases.sql')
    h.check(b'\nBEGIN;' in script and script.rstrip().endswith(b'COMMIT;'), '缺少事务')
    h.sql(script, write=True, role='sms_user')
    h.sql(checks, role='sms_runtime')


def switch(out, baseline, original, mx, online, timing):
    # BASE ignores cases v1. Never drop cases or rewind any data on failure.
    checks = contracts()
    B, T, NEW, MX = BASE, TARGET, t.NEW, t.MX
    config, health, ready = t.config, t.health, t.ready
    closed = out / 'closed.yml'
    closed.write_text('services:\n  nginx:\n    ports: !reset []\n')
    local = h.DC + ['-f', str(closed)]
    cfg = json.loads(h.run(*local, 'config', '--format', 'json'))['services']
    h.check(not any(cfg[k].get('ports') for k in ('app', 'db', 'nginx')), '未能隔离端口')
    h.check(
        h.inspect(h.NG)[0]['Image']
        == h.run('docker', 'image', 'inspect', '-f', '{{.Id}}', cfg['nginx']['image']).decode().strip(),
        'Nginx 标签漂移',
    )
    stopped = down = False
    try:
        h.mark('暂停 Infinity 并复核门禁')
        t.pause()
        h.check(gate(900) == online and config() == original, '停服前摘要或配置变化')
        stopped = True
        h.system('stop', *h.SERVICES)
        h.check(
            not set(h.FOUR[1:3]).intersection(
                h.run('docker', 'ps', '--format', '{{.Names}}').decode().splitlines()
            ),
            '后台未停止',
        )
        h.check(gate(900) == online, '停后台后摘要变化')
        h.mark('关闭入口及 Web，复核停写点')
        down = True
        timing.stop()
        h.run(*h.DC, 'stop', '-t', '40', 'nginx', 'app')
        h.wait_for(h.sessions, 30)
        frozen = gate(600)
        h.check(frozen == online and config() == original, '停写摘要或配置变化')
        (out / 'frozen.snapshot').write_bytes(frozen)
        migrate(checks)
        h.check(t.guarded_snapshot() == frozen, '迁移后摘要变化')
        h.mark('快进目标并隔离启动')
        h.git('merge', '--ff-only', T)
        h.permissions()
        since = str(int(time.time()))
        h.start_web(NEW)
        h.check(h.run('docker', 'exec', h.APP, 'sha256sum', MX) == mx, 'MX 凭据变化')
        h.run(*local, *h.UP, 'nginx')
        h.check(not h.run('docker', 'port', h.NG), '隔离失败')
        h.wait_for(h.panel)
        h.nginx()
        h.dbcheck()
        for name in h.git('diff', '--name-only', B, T, '--', 'static').decode().splitlines():
            h.check(h.https('/' + name) == h.ref(T, name), '静态文件不符')
        h.check(t.guarded_snapshot() == frozen and config() == original, '开放前摘要或配置异常')
        h.window(600)
        h.mark('启动后台和公网入口')
        h.system('start', *h.SERVICES)
        ready()
        h.run(*h.DC, *h.UP, 'nginx')
        h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and h.panel())
        timing.ready()
        h.nginx()
        h.run('docker', 'exec', h.NG, 'nginx', '-s', 'reload')
        h.wait_for(h.panel)
        h.system('start', h.TIMER)
        h.mark('目标版本及后台独占锁验收')
        health(NEW, mx)
        h.verify(T, baseline)
        h.dbcheck()
        t.observe(out, since)
        health(NEW, mx)
        h.check(
            h.git('rev-parse', 'HEAD').strip() == T.encode() and config() == original, '最终版本或配置异常'
        )
        if h.snapshot(False) != frozen:
            h.print('⚠️ 告警：开放写入后摘要发生变化，请人工复核邮件、授权和计费，保留当前版本')
        h.print('发布通过', T)
    except BaseException as error:
        h.rollback = True
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        if not (out / 'errors.json').exists():
            try:
                h.atomic(
                    out / 'errors.json',
                    json.dumps(
                        dict(target=T, phase=h.phase, error=type(error).__name__, services={})
                    ).encode(),
                )
            except OSError:
                h.print('无法写入脱敏摘要')
        h.print('失败阶段', h.phase, type(error).__name__)
        h.mark('恢复原服务，仅回退代码和镜像')
        try:
            if down:
                h.system('stop', h.TIMER)
                h.system('stop', *h.SERVICES)
                timing.stop()
                h.run(*h.DC, 'stop', '-t', '40', 'nginx', 'app')
                h.check(config() == original, '检测到外部配置变更')
                head = h.git('rev-parse', 'HEAD').decode().strip()
                h.check(head in (B, T), '外部版本变动')
                if head == T:
                    h.git('status', '--short', '--untracked-files=no')
                    h.git('reset', '--keep', B)
                h.check(h.git('rev-parse', 'HEAD').strip() == B.encode(), '回退 HEAD 不匹配')
                h.permissions()
                h.start_web(OLD)
            try:
                if stopped:
                    h.system('start', *h.SERVICES)
            finally:
                if down:
                    h.run(*h.DC, *h.UP, 'nginx')
                    h.wait_for(h.panel)
                    timing.ready()
        finally:
            h.system('start', h.TIMER)
        ready()
        health(OLD, mx)
        h.verify(B, baseline)
        h.dbcheck()
        h.snapshot(False)
        h.print('原版本已恢复', B)
        h.mark('已回退，发布未通过')
        raise


def execute(args, timing):
    if args.prepare:
        h.mark('阶段 0 双锁与只读预检')
        t.deployment_locks()
        prepare()
        return
    if args.release:
        h.mark('双部署锁')
        t.deployment_locks()
    h.mark('候选镜像及证据复核')
    original = t.config()
    mx = h.run('docker', 'exec', h.APP, 'sha256sum', t.MX)
    evidence(original, mx)
    if args.check_evidence:
        return
    if h.git('rev-parse', 'HEAD').strip() == TARGET.encode():
        h.mark('已在目标版本，仅只读验收')
        h.git('diff', '--quiet', 'HEAD', '--', '.', ':!ses_feedback.py')
        t.health(t.NEW, mx)
        h.verify(TARGET)
        h.dbcheck()
        h.snapshot(False)
        h.print('已在目标版本，未切服', TARGET)
        return
    set_window(args.allow_any_time, datetime.now(timezone.utc))
    t.require_quiet = not args.allow_active_staff
    h.print('豁免固定窗口', args.allow_any_time, '豁免员工在线', args.allow_active_staff)
    h.window(1500)  # Preserve the reviewed 25-minute start reserve.
    gate(900)
    t.health(OLD, mx)
    out = Path(tempfile.mkdtemp(dir=t.D, prefix='release-'))
    h.print('记录目录', out)
    h.mark('留存验证备份')
    keep_backup(out)
    h.mark('停服前验收及待复核基线')
    baseline = h.verify(BASE)
    h.dbcheck()
    t.health(OLD, mx)
    switch(out, baseline, original, mx, gate(900), timing)


def parse_args(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    for option in ('--prepare', '--check-evidence', '--release'):
        mode.add_argument(option, action='store_true')
    parser.add_argument('--allow-any-time', action='store_true')
    parser.add_argument('--allow-active-staff', action='store_true')
    args = parser.parse_args(argv)
    if not args.release and (args.allow_any_time or args.allow_active_staff):
        parser.error('豁免仅适用于正式发布')
    return args


def cli(argv):
    args = parse_args(argv)
    if os.geteuid() != 0:
        sys.exit('root required')
    os.umask(0o077)
    os.chdir(ROOT)
    load()
    timing = t.WebTiming()
    done = threading.Event()
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, h.abort)
    threading.Thread(target=h.progress, args=(done,), daemon=True).start()
    try:
        execute(args, timing)
    finally:
        done.set()
        h.print(
            'Web 中断秒数',
            round(timing.total(), 1),
            '尚未确认恢复' if timing.start is not None else '',
            '总秒数',
            round(h.clock() - h.started, 1),
        )


if __name__ == '__main__':
    try:
        cli(sys.argv[1:])
    except Exception as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            print('失败程序', Path(exc.cmd[0]).name, '退出码', exc.returncode)
        print(
            'STOP',
            getattr(h, 'phase', '初始化'),
            str(exc) if type(exc) is RuntimeError else type(exc).__name__,
        )
        sys.exit(1)
