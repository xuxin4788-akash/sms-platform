"""Code-only a8feb10. Run outside the production checkout with python3 -IBu."""

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types

BASE = '823f0640268c2ec4480093319472f5f9aed0f4d4'
TARGET = 'a8feb10c73c161374c1088b7085ef8501e7b9fe4'
OLD = 'sha256:0b7b3f5c5ce4bd49fd018dbd0fbb122e67fcfa8130cf41717dbcec454fb85691'
ROOT = Path('/opt/sms-platform')
BACKUP = ROOT.parent / 'sms-platform-backup'
PREFIX = 'code-a8feb10-'
RECEIPT = BACKUP / 'code-a8feb10.json'
QA = 'sms-local:staff-browser-qa'
TENANT_PIN = '4016c520d7ee5aba364c9b0f3898ac76d6ac970ed465d087a79d568c6b9290a5'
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
    guard = source('staff-guard.py')
    h.check(h.sha(guard) == GUARD_PIN, '维护窗口脚本摘要异常')
    policy = {'__name__': 'guard'}
    exec(compile(guard, 'staff-guard', 'exec'), policy)
    h.maintenance_window = policy['window']
    h.guard = policy
    h.check(h.git('rev-parse', TARGET + '^{commit}').strip() == TARGET.encode(), '目标提交不符')
    h.git('merge-base', '--is-ancestor', BASE, TARGET)
    t.code_only()  # All deploy/*.sql, Dockerfile, requirements, nginx, SES, no deleted files.
    h.git('diff', '--quiet', '--no-renames', '--diff-filter=D', BASE, TARGET)
    h.git('diff', '--quiet', BASE, TARGET, '--', '.dockerignore', 'deploy/*.Dockerfile')
    h.check(h.ref(BASE, 'deploy/staff-guard.py') == guard, '基线维护策略不同')
    h.static_files = h.git('diff', '--name-only', '-z', BASE, TARGET, '--', 'static/').decode().split('\0')[:-1]
    h.check(set(h.static_files) == {
        'static/js/pages/users.js', 'static/js/staff/roster.js', 'static/js/staff/workbench.js',
    }, '目标静态清单不符')


def workspace():
    head = h.git('rev-parse', 'HEAD').decode().strip()
    h.check(head == BASE, f'本次仅允许从 {BASE} 升级，实际 HEAD 为 {head}，请核对生产基线，勿重置生产版本')
    h.clean()
    h.check(h.sha(Path('deploy/staff-guard.py').read_bytes()) == GUARD_PIN, '本地维护策略变化')
    h.git('diff', '--quiet', BASE, '--', '.', ':!ses_feedback.py')
    extra = set(h.git('ls-files', '--others', '--exclude-standard', '-z').split(b'\0'))
    h.check(not extra.difference({b'', b'.env', b'docker-compose.override.yml'}),
            '存在未跟踪的非运行配置文件，请人工复核 git status --short')


def mx_digest():
    # Compare the current bind source with the running mount as well as the receipt.
    src = Path('/etc/sms-platform/ses-mx-credentials')
    h.check(src.is_file() and not src.is_symlink() and src.stat().st_size, 'MX 凭据源异常')
    digest = h.run('docker', 'exec', h.APP, 'sha256sum', t.MX)
    h.check(digest.split()[0].decode() == h.sha(src.read_bytes()), 'MX 凭据源与挂载不符')
    return digest


def isolated(image, mx):
    # The timer and public listener must still be off here; t.health requires both on.
    h.active(*h.SERVICES)
    items = h.inspect(*h.FOUR)
    h.check(all(c['Image'] == image for c in items[:3]), '隔离阶段三容器镜像不一致')
    h.check(all(c['State']['Running'] and not c['State']['OOMKilled'] and not c['RestartCount']
                for c in items), '隔离阶段容器异常')
    cfg = json.loads(h.run(*h.DC, 'config', '--format', 'json'))
    env = cfg['services']['app']['environment']
    h.guard['compare'](items[:3], env, h.guard['mount_plan'](cfg))
    h.check(env['SMS_DB_MODE'] == 'runtime' and env['ENABLE_IN_PROCESS_WORKERS'] == '0', '运行模式变化')
    h.check(mx_digest() == mx, 'MX 凭据变化')
    for name in h.FOUR[:3]:
        h.check(h.run('docker', 'exec', name, 'sha256sum', t.MX) == mx, 'MX 挂载不一致')
        h.check(h.run('docker', 'exec', name, 'sha256sum', '/app/ses_feedback.py').split()[0].decode()
                == t.SES, 'SES 补丁变化')
    for name in (h.APP, h.NG, 'sms-platform-db'):
        h.check(not h.run('docker', 'port', name), '隔离阶段端口暴露')
    h.nginx()
    dbcheck()
    for name in h.static_files:
        h.check(h.https('/' + name) == h.ref(TARGET, name), '静态文件不符 ' + name)
    h.print('隔离三容器及全部变更静态文件通过', len(h.static_files))


def dbcheck():
    out = h.run('bash', 'deploy/check-db-modules.sh').decode().splitlines()
    for token in ('邮箱全部暂停 True', '无效索引数 0', '分案与回款 v1 权限、规则冻结及去重索引检查通过',
                  '档案 v3 全部字段、权限及索引契约通过', '档案字段、表权限和五项索引检查 True',
                  '证件密钥格式及分机密钥区分检查 True', 'ROLLBACK'):
        h.check(token in out, '模块验收缺少 ' + token)
    h.check(any(re.fullmatch(r"只读、PG版本、运行账户匹配、非超级用户 \('on', '16[0-9]{4}', True, True\)", x)
                for x in out), 'PG16 runtime 只读身份异常')
    h.check(h.sql("SELECT count(*)<current_setting('max_connections')::int*0.8 FROM pg_stat_activity;")
            == b't\n', '数据库连接余量不足')
    h.print('check-db-modules.sh 通过，邮箱暂停、索引、凭据、staff v3 和 cases v1 契约正常')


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
        h.check(st.st_size and 0 <= time.time() - st.st_mtime <= 24 * 3600, '备份为空、过期或时间异常')
    digest = h.run('sha256sum', dump, timeout=300)
    h.check(marker.read_bytes() == digest, '备份摘要或路径不符')
    os.link(dump, out / 'before.dump')
    os.link(marker, out / 'before.dump.sha256')
    h.print('备份验证及硬链接留存通过', dump.name)
    return digest.split()[0].decode()


def tags():
    suffix = t.D.name.removeprefix(PREFIX)
    return 'sms-local:code-a8feb10-' + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'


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


def validate_logs(logs, browser, passwords):
    lines = logs.rstrip().splitlines()
    h.check(
        all(lines.count(x) == 1 for x in ('# tests 28', '# pass 28', '# fail 0', '# skipped 0'))
        and 'pool management entry excludes trainers and disabled teams; admin can only pick eligible teams'
        in logs
        and 'pool selection escapes names, disables occupied accounts and retains filtered selections' in logs
        and 'trainer permissions submit one atomic edit and cancel removals before PUT' in logs
        and 'dragging from dialog to backdrop never dismisses a form or a viewer' in logs,
        'JS / modal / training pool',
    )
    skips = sorted(x.split(' ... skipped ')[1] for x in lines if ' ... skipped ' in x)
    expected = ['PostgreSQL snapshot only', 'requires PostgreSQL']
    if len(skips) == 3:
        expected.append('checkout test requires git')
    h.check(
        skips == sorted(map(repr, expected))
        and lines[-1] == f'OK (skipped={len(expected)})'
        and any(x.startswith('Ran 194 tests ') for x in lines),
        'Python 回归或跳过项异常',
    )
    for mod in (
        'test_staff_onboarding_policy.LeadCodes',
        'test_staff_onboarding_policy.EmployeePortal',
        'test_staff_onboarding_policy.LegacyRoster',
        'test_staff_onboarding_policy.StaffV3Upgrade',
        'test_staff_documents_policy.StaffDocuments',
        'test_cases_import_policy.StageFiles',
        'test_access_policy.PolicyTest',
        'test_business_policy.BusinessPermissions',
        'test_infinity_policy.ArchiveTest',
        'test_staff_onboarding_policy.TrainingRoster',
        'test_cases_import_policy.Analytics',
        'test_cases_import_policy.Cases',
        'test_staff_onboarding_policy.TenantIsolation',
        'test_staff_attachments_policy.AttachmentPolicy',
        'test_contact_page_policy.ContactPage',
        'test_watch_accuracy.WatchAccuracyTest',
    ):
        for engine in ('postgres', 'sqlite'):
            t.require_case(lines, mod, engine)
    h.check(
        '(test_cases_import_policy.WorkbookLimits.test_reject_oversized_inputs_before_loading)' in logs,
        '缺少 WorkbookLimits',
    )
    for mod in ('test_module_boundaries', 'test_timezone_audit'):
        h.check('(' + mod + '.' in logs, '缺少 ' + mod)
    # Password tests deliberately inject errors. Require unittest success, not silent application logs.
    h.check(re.search(r'(?m)^Ran 4 tests in [0-9.]+s\n\nOK$', passwords), '改密回归失败')
    for cls in ('Delivery', 'StaffPasswords'):
        for engine in ('postgres', 'sqlite'):
            h.check(f'(test_password_delivery_policy.{cls}.test_{engine})' in passwords, '缺少改密专项')
    h.check(browser.rstrip().endswith('\nOK') and re.search(r'(?m)^Ran 17 tests ', browser), 'Chromium')
    for mod in (
        'test_cases_browser',
        'test_sms_browser',
        'test_staff_onboarding_browser',
        'test_voice_pages_browser',
        'test_user_filters',
        'test_language_regression',
    ):
        h.check('(' + mod + '.' in browser, '缺少 ' + mod)
    for case in (
        'test_cases_browser.CasesBrowser.test_import',
        'test_staff_onboarding_browser.ReviewBrowser.test_intake',
        'test_voice_pages_browser.VoicePages.test_lazy_routes_keep_ve_time',
    ):
        h.check(browser.count('(' + case + ') ...') == 1, 'Chromium 缺少或重复 ' + case)
    h.print('JS 28，Python 194（预期跳过', len(expected), '），改密专项 4，Chromium 17 通过')

    return dict(
        js=28,
        python_total=194,
        python_passed=194 - len(expected),
        python_skips=expected,
        passwords=4,
        chromium=17,
    )


def receipt(config, mx):
    logs = {}
    for name in (
        'before.dump.sha256',
        'tests.log',
        'browser.log',
        'manifest.sha256',
        'passwords.log',
        'build.log',
        'syntax.log',
    ):
        t.check_private(t.D / name, 0o600)
        logs[name] = h.sha((t.D / name).read_bytes())
    counts = validate_logs(
        *((t.D / name).read_text() for name in ('tests.log', 'browser.log', 'passwords.log'))
    )
    verify_image()
    syntax = (t.D / 'syntax.log').read_text().splitlines()
    h.check(syntax == h.static_files, 'JS 语法校验清单不符')
    return dict(
        tests=counts,
        syntax=syntax,
        EVIDENCE_OK=1,
        script=h.sha(Path(__file__).read_bytes()),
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
    h.check(saved.get('EVIDENCE_OK') == 1 and saved.get('target') == TARGET and
            saved.get('base') == BASE and saved.get('rollback') == OLD, '阶段 0 版本不符')
    h.check(saved == receipt(config, mx), '证据或受保护文件变化')
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def prepare():
    workspace()
    original = t.config()
    mx = mx_digest()
    t.health(OLD, mx)
    dbcheck()
    before = h.snapshot(False)
    for image in ('postgres:16-alpine', 'node:22-alpine', QA):
        h.run('docker', 'image', 'inspect', image)
    t.D = Path(tempfile.mkdtemp(dir=BACKUP, prefix=PREFIX))
    h.print('隔离记录目录', t.D)
    h.mark('校验 24h 备份')
    keep_backup(t.D)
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
    h.check(re.fullmatch('sha256:[0-9a-f]{64}', t.NEW) and t.NEW != OLD, '候选镜像异常')
    h.atomic(t.D / 'manifest.sha256', manifest())
    verify_image()
    logged(
        'syntax.log',
        'docker',
        'run',
        '--rm',
        '--pull=never',
        '--network',
        'none',
        '--read-only',
        '-v',
        f'{src}:/src:ro',
        '-w',
        '/src',
        'node:22-alpine',
        'sh',
        '-ec',
        'for f do node --check "$f"; echo "$f"; done',
        'syntax',
        *h.static_files,
    )
    logged('tests.log', 'bash', src / 'deploy/test-mail-image.sh', t.NEW, '--staff')
    # The pinned --staff suite does not yet include password delivery. Use an
    # independent networkless database; no production environment or mounts.
    h.mark('改密专项隔离 PG16')
    pg = h.run('docker', 'run', '-d', '--rm', '--network', 'none', '--pull=never',
               '--memory', '640m', '--cpus', '0.6', '--tmpfs', '/var/lib/postgresql/data:rw,size=384m',
               '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', 'postgres:16-alpine').decode().strip()
    h.check(re.fullmatch('[0-9a-f]{64}', pg), '临时 PG 容器标识异常')
    try:
        h.wait_for(lambda: h.run('docker', 'exec', pg, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'))
        logged('passwords.log', 'docker', 'run', '--rm', '--pull=never', '--network', 'container:' + pg,
               '--memory', '768m', '--cpus', '1', '-e', 'APP_ENVIRONMENT=test',
               '-e', 'ENABLE_IN_PROCESS_WORKERS=0', '-e', 'AWS_EC2_METADATA_DISABLED=true',
               '-e', 'PYTHONPATH=/app:/app/tests', '-e', 'TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5432/postgres',
               t.NEW, 'python', '-B', '-m', 'unittest', '-v', 'test_password_delivery_policy')
    finally:
        subprocess.run(['docker', 'stop', '-t', '3', pg], timeout=30, check=True, stdout=subprocess.DEVNULL)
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
        'test_user_filters',
        'test_language_regression',
    )
    workspace()
    h.check(t.config() == original, '构建期间配置变化')
    t.health(OLD, mx)
    h.check(h.snapshot(False) == before, '预检期间邮件或授权计费摘要变化')
    h.mark('签发候选证据')
    h.atomic(RECEIPT, json.dumps(receipt(original, mx), sort_keys=True).encode())
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def gate(reserve):
    h.window(reserve)
    h.idle()
    workspace()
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


def switch(out, baseline, original, mx, online, timing):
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
        verify_image()
        stopped = True
        h.mark('优雅停止 worker / watch')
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
        h.mark('快进目标并隔离启动')
        h.git('merge', '--ff-only', T)
        h.check(h.git('rev-parse', 'HEAD').strip() == T.encode(), '快进目标不符')
        h.permissions()
        since = str(int(time.time()))
        h.start_web(NEW)
        h.check(h.run('docker', 'exec', h.APP, 'sha256sum', MX) == mx, 'MX 凭据变化')
        h.run(*local, *h.UP, 'nginx')
        h.check(not h.run('docker', 'port', h.NG), '隔离失败')
        h.wait_for(h.panel)
        h.check(t.guarded_snapshot() == frozen and config() == original, '启动后台前摘要或配置异常')
        h.window(600)
        h.mark('隔离启动后台、三容器与静态文件验收')
        h.system('start', *h.SERVICES)
        ready()
        isolated(NEW, mx)
        h.check(h.git('rev-parse', 'HEAD').strip() == T.encode(), '开放前版本变化')
        h.git('diff', '--quiet', T, '--', '.', ':!ses_feedback.py')
        h.check(t.guarded_snapshot() == frozen and config() == original, '开放前摘要或配置异常')
        h.window(600)
        h.mark('开放公网入口')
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
        dbcheck()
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
                    h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and h.panel())
                    timing.ready()
        finally:
            h.system('start', h.TIMER)
        ready()
        health(OLD, mx)
        h.verify(B, baseline)
        dbcheck()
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
    workspace()
    original = t.config()
    mx = mx_digest()
    t.health(OLD, mx)
    evidence(original, mx)
    if args.check_evidence:
        return
    t.require_quiet = not args.allow_active_staff
    h.print('豁免固定窗口', args.allow_any_time, '豁免员工在线', args.allow_active_staff)
    set_window(args.allow_any_time, datetime.now(timezone.utc))
    h.window(1500)  # Preserve the reviewed 25-minute start reserve.
    gate(900)
    out = Path(tempfile.mkdtemp(dir=t.D, prefix='release-'))
    h.print('记录目录', out)
    h.mark('留存验证备份')
    keep_backup(out)
    h.mark('停服前验收及待复核基线')
    baseline = h.verify(BASE)
    dbcheck()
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
    os.environ['GIT_NO_REPLACE_OBJECTS'] = '1'
    os.environ['GIT_OPTIONAL_LOCKS'] = '0'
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
