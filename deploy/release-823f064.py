"""Staff v2 -> v3, cases v1. Retain the frozen v2 database. Run outside the production checkout with python3 -IBu."""

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types

BASE = '4824b118d374cbade84e0def1e3d3983d1e92c27'
TARGET = '823f0640268c2ec4480093319472f5f9aed0f4d4'
OLD = 'sha256:2e2de218299402253562002307057731f77942023eae9cb3ed076559da0a3eb9'
ROOT = Path('/opt/sms-platform')
BACKUP = ROOT.parent / 'sms-platform-backup'
PREFIX = 'staff-823f064-'
RECEIPT = BACKUP / 'staff-823f064.json'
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
    h.git('diff', '--quiet', '--no-renames', '--diff-filter=D', BASE, TARGET)
    h.git(
        'diff',
        '--quiet',
        BASE,
        TARGET,
        '--',
        'Dockerfile',
        'docker-compose.yml',
        'requirements.txt',
        'nginx/',
        '.dockerignore',
        'deploy/*.Dockerfile',
        'ses_feedback.py',
        'deploy/install-cases.sql',
    )
    h.check(
        h.git('diff', '--name-only', BASE, TARGET, '--', 'deploy/*.sql').splitlines()
        == [b'deploy/install-staff.sql'],
        '迁移范围异常',
    )
    h.check(
        h.sha(installer()) == '5c79cf4b0bdb9a84206c36689d253b57d86879bf8365cff9580e63d262486d87',
        '迁移文件异常',
    )
    h.check(h.ref(BASE, 'deploy/staff-guard.py') == guard, '基线维护策略不同')
    changes = h.git('diff', '--no-renames', '--name-status', BASE, TARGET, '--', 'static/')
    expected = {
        'static/css/staff.css': 'M',
        'static/js/access.js': 'M',
        'static/js/app.js': 'M',
        'static/js/core/api.js': 'M',
        'static/js/core/spreadsheet.js': 'A',
        'static/js/labels.js': 'M',
        'static/js/language.js': 'M',
        'static/js/pages/account-stages.js': 'M',
        'static/js/staff/activity.js': 'A',
        'static/js/staff/application.js': 'M',
        'static/js/staff/directory.js': 'M',
        'static/js/staff/documents.js': 'M',
        'static/js/staff/roster.js': 'A',
        'static/js/staff/workbench.js': 'M',
    }
    h.static_files = sorted(expected)
    h.check(
        changes.decode().splitlines() == [f'{expected[path]}\t{path}' for path in h.static_files],
        '目标静态清单或变更类型不符',
    )


def workspace():
    head = h.git('rev-parse', 'HEAD').decode().strip()
    h.check(head == BASE, f'本次仅允许从 {BASE} 升级，实际 HEAD 为 {head}，请核对生产基线，勿重置生产版本')
    h.clean()
    for protected in ('.env', 'docker-compose.override.yml'):
        t.check_private(Path(protected), 0o600)
    h.check(h.sha(Path('deploy/staff-guard.py').read_bytes()) == GUARD_PIN, '本地维护策略变化')
    h.git('diff', '--quiet', BASE, '--', '.', ':!ses_feedback.py')
    extra = set(h.git('ls-files', '--others', '--exclude-standard', '-z').split(b'\0'))
    h.check(
        not extra.difference({b'', b'.env', b'docker-compose.override.yml'}),
        '存在未跟踪的非运行配置文件，请人工复核 git status --short',
    )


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
    h.check(
        all(c['State']['Running'] and not c['State']['OOMKilled'] and not c['RestartCount'] for c in items),
        '隔离阶段容器异常',
    )
    cfg = json.loads(h.run(*h.DC, 'config', '--format', 'json'))
    env = cfg['services']['app']['environment']
    h.guard['compare'](items[:3], env, h.guard['mount_plan'](cfg))
    h.check(env['SMS_DB_MODE'] == 'runtime' and env['ENABLE_IN_PROCESS_WORKERS'] == '0', '运行模式变化')
    h.check(mx_digest() == mx, 'MX 凭据变化')
    for name in h.FOUR[:3]:
        h.check(h.run('docker', 'exec', name, 'sha256sum', t.MX) == mx, 'MX 挂载不一致')
        h.check(
            h.run('docker', 'exec', name, 'sha256sum', '/app/ses_feedback.py').split()[0].decode() == t.SES,
            'SES 补丁变化',
        )
    for name in (*h.FOUR, 'sms-platform-db'):
        h.check(not h.run('docker', 'port', name), '隔离阶段端口暴露')
    h.nginx()
    dbcheck(3)
    for name in h.static_files:
        h.check(h.https('/' + name) == h.ref(TARGET, name), '静态文件不符 ' + name)
    h.print('隔离三容器及全部变更静态文件通过', len(h.static_files))


def dbcheck(version=2):
    count = "五" if version == 3 else "三"
    out = h.run('bash', 'deploy/check-db-modules.sh').decode().splitlines()
    for token in (
        '邮箱全部暂停 True',
        '无效索引数 0',
        '分案与回款 v1 权限、规则冻结及去重索引检查通过',
        f'档案 v{version} 全部字段、权限及索引契约通过',
        f'档案字段、表权限和{count}项索引检查 True',
        '证件密钥格式及分机密钥区分检查 True',
        'ROLLBACK',
    ):
        h.check(token in out, '模块验收缺少 ' + token)
    h.check(
        any(
            re.fullmatch(r"只读、PG版本、运行账户匹配、非超级用户 \('on', '16[0-9]{4}', True, True\)", x)
            for x in out
        ),
        'PG16 runtime 只读身份异常',
    )
    h.check(
        h.sql("SELECT count(*)<current_setting('max_connections')::int*0.8 FROM pg_stat_activity;") == b't\n',
        '数据库连接余量不足',
    )
    if version == 3:
        for index in (
            'staff_account',
            'staff_slot',
            'staff_pending',
            'staff_portal_user',
            'staff_change_one_pending',
        ):
            h.check(index + ' 唯一索引检查 True' in out, '唯一索引异常 ' + index)
    h.print(f'check-db-modules.sh 通过，邮箱暂停、索引、凭据、staff v{version} 和 cases v1 契约正常')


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
    return 'sms-local:staff-823f064-' + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'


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
        and any(x.startswith('Ran 192 tests ') for x in lines),
        'Python 回归或跳过项异常',
    )
    for mod in (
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
    h.print('JS 28，Python 192（预期跳过', len(expected), '），改密专项 4，Chromium 17 通过')

    return dict(
        js=28,
        python_total=192,
        python_passed=192 - len(expected),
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
        'rehearsal.json',
        'baseline.snapshot',
    ):
        t.check_private(t.D / name, 0o600)
        logs[name] = h.sha((t.D / name).read_bytes())
    counts = validate_logs(
        *((t.D / name).read_text() for name in ('tests.log', 'browser.log', 'passwords.log'))
    )
    verify_image()
    syntax = (t.D / 'syntax.log').read_text().splitlines()
    h.check(syntax == changed_js(), 'JS 语法校验清单不符')
    trial = json.loads((t.D / 'rehearsal.json').read_bytes())
    h.check(
        trial['image'] == t.NEW
        and trial['migration'] == h.sha(installer())
        and trial['versions'] == [2, 3]
        and trial['dump'] == retained_digest(t.D),
        '备份演练证据异常',
    )
    return dict(
        tests=counts,
        syntax=syntax,
        rehearsal=trial,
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
    h.check(
        saved.get('EVIDENCE_OK') == 1
        and saved.get('target') == TARGET
        and saved.get('base') == BASE
        and saved.get('rollback') == OLD,
        '阶段 0 版本不符',
    )
    h.check(saved == receipt(config, mx), '证据或受保护文件变化')
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def prepare():
    workspace()
    original = t.config()
    mx = mx_digest()
    t.health(OLD, mx)
    h.verify(BASE)
    dbcheck()
    preflight()
    baseline = h.snapshot(False)
    for image in ('postgres:16-alpine', 'node:22-alpine', QA):
        h.run('docker', 'image', 'inspect', image)
    t.D = Path(tempfile.mkdtemp(dir=BACKUP, prefix=PREFIX))
    h.print('隔离记录目录', t.D)
    h.mark('校验 24h 备份')
    h.atomic(t.D / 'baseline.snapshot', baseline)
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
    h.check(re.fullmatch('sha256:[0-9a-f]{64}', t.NEW) and t.NEW != OLD, '候选镜像异常')
    h.atomic(t.D / 'manifest.sha256', manifest())
    verify_image()
    rehearsal(t.D, digest)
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
        *changed_js(),
    )
    logged('tests.log', 'bash', src / 'deploy/test-mail-image.sh', t.NEW, '--staff')
    # The pinned --staff suite does not yet include password delivery. Use an
    # independent networkless database; no production environment or mounts.
    h.mark('改密专项隔离 PG16')
    pg = (
        h.run(
            'docker',
            'run',
            '-d',
            '--rm',
            '--network',
            'none',
            '--pull=never',
            '--memory',
            '640m',
            '--cpus',
            '0.6',
            '--tmpfs',
            '/var/lib/postgresql/data:rw,size=384m',
            '-e',
            'POSTGRES_HOST_AUTH_METHOD=trust',
            'postgres:16-alpine',
        )
        .decode()
        .strip()
    )
    h.check(re.fullmatch('[0-9a-f]{64}', pg), '临时 PG 容器标识异常')
    try:
        h.wait_for(lambda: h.run('docker', 'exec', pg, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'))
        logged(
            'passwords.log',
            'docker',
            'run',
            '--rm',
            '--pull=never',
            '--network',
            'container:' + pg,
            '--memory',
            '768m',
            '--cpus',
            '1',
            '-e',
            'APP_ENVIRONMENT=test',
            '-e',
            'ENABLE_IN_PROCESS_WORKERS=0',
            '-e',
            'AWS_EC2_METADATA_DISABLED=true',
            '-e',
            'PYTHONPATH=/app:/app/tests',
            '-e',
            'TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5432/postgres',
            t.NEW,
            'python',
            '-B',
            '-m',
            'unittest',
            '-v',
            'test_password_delivery_policy',
        )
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
    preflight()
    h.check(mx_digest() == mx and h.snapshot(False) == baseline, '阶段 0 摘要或 MX 凭据变化')
    h.mark('签发候选证据')
    h.atomic(RECEIPT, json.dumps(receipt(original, mx), sort_keys=True).encode())
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def changed_js():
    return h.git('diff', '--name-only', BASE, TARGET, '--', '*.js').decode().splitlines()


def retained_digest(out, fresh=False):
    dump = out / 'before.dump'
    marker = out / 'before.dump.sha256'
    for p in (dump, marker):
        t.check_private(p, 0o600)
        if fresh:
            h.check(0 <= time.time() - p.stat().st_mtime <= 86400, '备份已过期')
    value = h.run('sha256sum', dump, timeout=300).split()[0]
    h.check(marker.read_bytes().split()[0] == value, '硬链接备份摘要变化')
    return value.decode()


def installer():
    data = h.ref(TARGET, 'deploy/install-staff.sql')
    h.check(
        data.startswith(b'\\set ON_ERROR_STOP on\nBEGIN;')
        and data.count(b'\nCOMMIT;') == 1
        and data.rstrip().endswith(b'-- END STAFF CONTRACT\nCOMMIT;'),
        '迁移缺少事务内契约',
    )
    return data


def contract_parts(version):
    staff = h.ref(BASE, 'deploy/install-staff.sql') if version == 2 else installer()
    cases = h.ref(TARGET, 'deploy/install-cases.sql')
    return (
        staff.split(b'-- BEGIN STAFF CONTRACT')[1].split(b'-- END STAFF CONTRACT')[0],
        cases.split(b'-- BEGIN CONTRACT')[1].split(b'-- END CONTRACT')[0],
        b"""
DO $runtime$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='sms_runtime' AND rolcanlogin
       AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
    OR has_database_privilege('sms_runtime',current_database(),'CREATE')
    OR has_schema_privilege('sms_runtime','public','CREATE')
    OR EXISTS (SELECT FROM pg_index WHERE NOT indisvalid OR NOT indisready)
    OR has_table_privilege('sms_runtime','users','DELETE,TRUNCATE')
 THEN RAISE EXCEPTION 'Invalid runtime or indexes'; END IF;
END $runtime$;
"""
    )


def contracts(version):
    return b'\n'.join(contract_parts(version))


# V2 already has validated CHECKs. The new country/defaults and nullable
# portal reference must be pristine, not a partial rollout with a v2 marker.
PREFLIGHT = b"""
DO $pre$
BEGIN
 IF EXISTS(SELECT FROM users WHERE lower(trim(role))='staff_member')
    OR EXISTS(SELECT FROM role_permissions WHERE lower(trim(role))='staff_member')
 THEN RAISE EXCEPTION 'Reserved role conflict'; END IF;
 IF to_regclass('public.staff_profile_change_requests') IS NOT NULL OR EXISTS (
    SELECT FROM pg_attribute WHERE NOT attisdropped AND attnum>0 AND
      ((attrelid='users'::regclass AND attname='must_change_password')
       OR (attrelid IN ('staff_lead_codes'::regclass,'staff_invite_links'::regclass) AND attname='country')
       OR (attrelid='staff_profiles'::regclass AND attname IN ('country','portal_user_id','payout_method',
           'payout_account','payout_confirmed_at','resigned_at','resign_reason','resigned_by','portal_access_until'))))
    OR EXISTS (SELECT FROM pg_constraint WHERE conrelid IN
        ('staff_profiles'::regclass,'staff_invite_links'::regclass,'staff_lead_codes'::regclass)
        AND NOT convalidated)
    -- The validated v2 pattern is a strict subset of the v3 alphabet.
    -- One row per lead also implies uniqueness after adding the VE default.
    OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_lead_codes'::regclass
        AND convalidated AND contype='c' AND conname='staff_code_chars'
        AND pg_get_expr(conbin,conrelid)=$pattern$(code ~ '^[A-Z0-9]{2,8}$'::text)$pattern$)
    OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_lead_codes'::regclass
        AND conname='staff_lead_codes_pkey' AND pg_get_constraintdef(oid)='PRIMARY KEY (lead_id)')
    OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='staff_lead_codes'::regclass
        AND convalidated AND pg_get_constraintdef(oid)='UNIQUE (code)')
    OR (SELECT count(*) FROM pg_constraint WHERE conrelid='staff_invite_links'::regclass
        AND contype='c' AND convalidated AND pg_get_expr(conbin,conrelid) IN
        ('(max_uses >= 0)','(used_count >= 0)')) <> 2
 THEN RAISE EXCEPTION 'Invalid v2 rows or partial migration'; END IF;
END $pre$;
"""


def preflight():
    h.check(
        h.sql("""SELECT (SELECT count(*) FROM users WHERE lower(trim(role))='staff_member'),
                    (SELECT count(*) FROM role_permissions WHERE lower(trim(role))='staff_member');""")
        == b'0|0\n',
        'staff_member 角色重名',
    )
    h.sql(contracts(2), role='sms_runtime')
    h.sql(PREFLIGHT)


# Only aggregate hashes leave PostgreSQL. Compare all original columns of
# the four altered tables, excluding exactly the columns added in v3.
HISTORY = rb"""
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SELECT format('SELECT %L,count(*),sum(hashtextextended((to_jsonb(r)-%L::text[])::text,0)),
       bit_xor(hashtextextended((to_jsonb(r)-%L::text[])::text,1)) FROM public.%I r',
       tablename,added,added,tablename)
FROM (VALUES
 ('users','{must_change_password}'),
 ('staff_profiles','{country,portal_user_id,payout_method,payout_account,payout_confirmed_at,resigned_at,resign_reason,resigned_by,portal_access_until}'),
 ('staff_invite_links','{country}'), ('staff_lead_codes','{country}')
) AS altered(tablename,added) ORDER BY tablename
\gexec
ROLLBACK;
"""


def observe(out, since):
    # Persist the actual counts from the same log buffers as the release gate.
    original = t.classify
    services = {}

    def record(name, logs, counter):
        counts, events = original(name, logs, counter)
        services[name] = counts
        return counts, events

    t.classify = record
    try:
        t.observe(out, since)
        h.check(
            set(services) == set(h.FOUR) and all(list(x) == [0] * 5 for x in services.values()),
            '四路日志不完整或异常',
        )
        h.atomic(
            out / 'observation.json', json.dumps(dict(target=TARGET, since=since, services=services)).encode()
        )
    finally:
        t.classify = original


# Never log stderr, SQL text, identifiers from the dump or exception arguments.
SQL_ERRORS = {
    '42P01': 'undefined_table', '42703': 'undefined_column', '42501': 'insufficient_privilege',
    '42704': 'undefined_object', '23505': 'unique_violation', '23514': 'check_violation',
    '23503': 'foreign_key_violation', '23502': 'not_null_violation', 'P0001': 'guard_exception',
    '55P03': 'lock_not_available', '57014': 'query_canceled', '53100': 'disk_full',
    '53200': 'out_of_memory', '42P07': 'duplicate_table', '42710': 'duplicate_object',
}


def diagnostic(exc):
    state = code = None
    kind = 'validation_failed'
    if isinstance(exc, subprocess.CalledProcessError):
        code = exc.returncode
        # psql VERBOSITY=verbose exposes SQLSTATE. pg_restore may omit it.
        match = re.search(rb'(?m)^(?:pg_restore: error: [^\n]*?: )?(?:ERROR|FATAL|PANIC): +([0-9A-Z]{5}):',
                          exc.stderr or b'')
        state = match[1].decode('ascii') if match else None
        kind = SQL_ERRORS.get(state, 'postgres_error' if state else 'command_failed')
    elif isinstance(exc, subprocess.TimeoutExpired):
        kind = 'timeout'
    elif isinstance(exc, OSError):
        kind = 'io_error'
    return dict(step=h.phase, sqlstate=state, error=kind, exit_code=code)


def replica_command(cmd, *, data=None, stdin=None, timeout=600):
    h.window()
    return subprocess.run(cmd, input=data, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=min(timeout, max(1, h.END - time.time())), check=True).stdout


def check_replica(query, version, label):
    steps = (f'staff v{version} 契约', 'cases v1 契约', 'runtime 最小权限及索引')
    parts = contract_parts(version)
    h.check(len(parts) == len(steps) and all(parts), '副本契约不完整')
    for step, sql in zip(steps, parts):
        h.mark(f'{label} {step}')
        query(sql, 'sms_runtime')


def rehearse_schema(query):
    # A valid daily dump may predate installation of cases v1. Never fabricate
    # the missing schema or grant privileges to make a stale dump pass.
    h.mark('副本基线版本 staff v2 / cases v1')
    versions = query(b"""SELECT max(version) FILTER (WHERE module='staff'),
                         max(version) FILTER (WHERE module='cases') FROM module_migrations;""")
    h.check(versions.strip() == b'2|1', '备份不是 staff v2 + cases v1，请生成当前基线的已验证备份')
    check_replica(query, 2, '迁移前')
    h.mark('副本 staff_member 与 v3 约束预检')
    query(PREFLIGHT)

    def summary(label):
        h.mark(label + ' 原表历史摘要')
        history = query(HISTORY)
        h.mark(label + ' 邮箱暂停、邮件与授权计费摘要')
        return h.sha(history + query(h.ref(TARGET, 'deploy/staff-snapshot.sql')))

    before = summary('迁移前')
    for step in (1, 2):
        label = f'副本安装 {step}/2'
        h.mark(label + ' 执行 install-staff.sql')
        query(installer())
        check_replica(query, 3, label)
        after = summary(label)
        h.mark(label + ' 摘要一致性')
        h.check(after == before, '副本历史数据或邮件计费摘要变化')
    return before


def rehearsal(out, digest):
    try:
        restore_and_verify(out, digest)
    except Exception as exc:
        report = diagnostic(exc)
        h.print('隔离演练失败', report['step'], 'SQLSTATE', report['sqlstate'] or '未提供',
                '类型', report['error'], '退出码', report['exit_code'])
        try:
            h.atomic(out / 'rehearsal-error.json', json.dumps(report, ensure_ascii=False).encode(), 0o600)
        except OSError:
            h.print('脱敏诊断写入失败')
        raise


def restore_and_verify(out, digest):
    h.mark('创建断网 PG16 副本')
    capacity()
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
    h.check(re.fullmatch('[0-9a-f]{64}', cid), '临时 PG 标识异常')
    base = ['docker', 'exec', '-i', cid]

    def query(data, role='sms_user'):
        return replica_command(
            [*base, 'psql', '-XqAt', '-v', 'VERBOSITY=verbose', '-v', 'ON_ERROR_STOP=1',
             '-v', 'quiet=false', '-U', role, '-d', h.LIVE], data=data,
        )

    try:
        cfg = h.inspect(cid)[0]['HostConfig']
        h.check(cfg['NetworkMode'] == 'none' and not cfg['Binds'] and not cfg['PortBindings'], '副本隔离异常')
        h.wait_for(lambda: h.run(*base, 'pg_isready', '-h', '127.0.0.1', '-U', 'sms_user') is not None, 90)
        h.mark('副本 PG16 版本')
        version = query(b'SHOW server_version_num;').strip()
        h.check(re.fullmatch(b'16[0-9]{4}', version), '要求 PG16')
        h.mark('副本初始化 sms_runtime')
        query(
            b'CREATE ROLE sms_runtime LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;'
        )
        h.mark('pg_restore 恢复完整备份与原权限')
        with (out / 'before.dump').open('rb') as f:
            replica_command(
                [*base, 'pg_restore', '--exit-on-error', '-U', 'sms_user', '-d', h.LIVE],
                stdin=f, timeout=1200,
            )
        before = rehearse_schema(query)
        h.mark('保存副本演练证据')
        h.atomic(
            out / 'rehearsal.json',
            json.dumps(
                dict(
                    image=t.NEW,
                    dump=digest,
                    pg=version.decode(),
                    versions=[2, 3],
                    migration=h.sha(installer()),
                    history=before,
                )
            ).encode(),
        )
    finally:
        # Preserve the primary error even if removal also fails.
        failed = sys.exc_info()[0] is not None
        try:
            subprocess.run(['docker', 'rm', '-fv', cid], timeout=60, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            h.print('隔离 PG16 清理失败，请人工检查', cid[:12])
            if not failed:
                h.mark('清理隔离 PG16')
                raise


def capacity():
    size = int(h.sql('SELECT pg_database_size(current_database());'))
    free = (
        int(
            h.run('docker', 'exec', 'sms-platform-db', 'sh', '-ec', 'df -Pk "$PGDATA"')
            .splitlines()[-1]
            .split()[3]
        )
        * 1024
    )
    h.check(min(free, shutil.disk_usage(BACKUP).free) > 4 * size + 2**30, '恢复演练或数据库副本空间不足')


def frozen_oid(name):
    h.check(re.fullmatch('staff_v2_[0-9a-f]{12}', name), '副本名称异常')
    return (
        h.sql(f"SELECT oid FROM pg_database WHERE datname='{name}' AND NOT datallowconn;", db='postgres')
        .strip()
        .decode()
    )


def live_oid():
    value = (
        h.sql("SELECT oid FROM pg_database WHERE datname='sms_platform' AND datallowconn;", db='postgres')
        .strip()
        .decode()
    )
    h.check(value.isdigit(), '生产数据库身份异常')
    return value


def verify_frozen(name, clone):
    h.check(live_oid() == clone['source'], '生产库身份变化')
    h.check(frozen_oid(name) == clone['oid'] and h.dbmeta(name) == clone['meta'], '禁连副本身份或权限变化')


def freeze(name):
    capacity()
    h.check(not frozen_oid(name) and not h.dbmeta(name), '副本已存在')
    meta = h.dbmeta(h.LIVE)
    h.check(meta.startswith(b'sms_user|-1|') and meta.endswith(b'|0\n'), '数据库属主或独立配置需复核')
    h.wait_for(h.sessions, 30)
    h.admin(f'CREATE DATABASE {name} WITH TEMPLATE sms_platform OWNER sms_user ALLOW_CONNECTIONS false')
    if h.dbmeta(name) != meta:
        h.admin(f'GRANT CONNECT ON DATABASE {name} TO sms_runtime')
    oid = frozen_oid(name)
    h.check(oid.isdigit(), '未能锁定禁连副本')
    clone = dict(oid=oid, meta=meta, source=live_oid())
    verify_frozen(name, clone)
    return clone


def restore(name, clone):
    verify_frozen(name, clone)
    failed = name.replace('staff_v2_', 'staff_failed_')
    h.check(not h.dbmeta(failed), '失败库命名冲突')
    h.mark('隔离失败库，恢复停写点数据库')
    h.wait_for(h.sessions, 40)
    # Both catalog renames commit together. No runtime is started on a failed restore.
    h.admin(f"""BEGIN;
        ALTER DATABASE sms_platform ALLOW_CONNECTIONS false;
        ALTER DATABASE sms_platform RENAME TO {failed};
        ALTER DATABASE {name} RENAME TO sms_platform;
        ALTER DATABASE sms_platform ALLOW_CONNECTIONS true;
        COMMIT""")
    h.check(h.dbmeta(h.LIVE) == clone['meta'] and live_oid() == clone['oid'], '恢复库身份或权限异常')
    h.print('已恢复停写点数据库，保留禁连失败库供人工核对新增写入', failed)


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
    preflight()
    return t.guarded_snapshot()


def switch(out, baseline, original, mx, online, timing, digest):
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
    stopped = down = attempted = False
    frozen = online
    name = 'staff_v2_' + secrets.token_hex(6)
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
        frozen = gate(900)
        h.check(frozen == online and config() == original, '停写摘要或配置变化')
        (out / 'frozen.snapshot').write_bytes(frozen)
        h.mark('停写点创建禁连 v2 副本')
        h.check(retained_digest(out, fresh=True) == digest, '停写备份异常')
        before = h.sql(HISTORY)
        clone = freeze(name)
        h.print('已锁定禁连副本', name)
        h.atomic(
            out / 'recovery.json',
            json.dumps(
                dict(
                    database=name, oid=clone['oid'], source=clone['source'], base=B, image=OLD, backup=digest
                )
            ).encode(),
        )
        h.check(gate(900) == frozen and h.sql(HISTORY) == before, '副本建立期间数据变化')
        h.mark('事务升级 staff v2 → v3')
        sql = installer()
        h.wait_for(h.sessions, 30)
        attempted = True  # Even a lost COMMIT acknowledgement requires a full database rollback.
        h.sql(sql, write=True, role='sms_user')
        h.sql(contracts(3), role='sms_runtime')
        h.check(h.sql(HISTORY) == before and t.guarded_snapshot() == frozen, '迁移后原数据或摘要变化')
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
        h.check(h.verify(T, baseline) == baseline, '隔离待复核基线变化')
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
        h.check(h.verify(T, baseline) == baseline, '开放后待复核基线变化')
        dbcheck(3)
        observe(out, since)
        health(NEW, mx)
        h.check(
            h.git('rev-parse', 'HEAD').strip() == T.encode() and config() == original, '最终版本或配置异常'
        )
        h.check(h.snapshot(False) == frozen, '开放写入后邮件或授权计费摘要变化')
        verify_frozen(name, clone)
        h.print('发布通过', T, '保留禁连 v2 副本', name)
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
        h.mark('恢复生产基线')
        # Fail closed: no unconditional timer/worker start if restore or v2 checks fail.
        if down:
            timing.stop()
            h.system('stop', h.TIMER)
            h.run(*h.DC, 'stop', '-t', '40', 'nginx', 'app')
            h.system('stop', *h.SERVICES, 'sms-infinity.service')
            h.wait_for(h.sessions, 40)
            if attempted:
                restore(name, clone)
                h.check(h.sql(HISTORY) == before, '回退数据与停写点不符')
            # A v3 eligibility failure (e.g. a reserved name) is not a
            # reason to keep a valid v2 system offline.
            h.sql(contracts(2), role='sms_runtime')
            if attempted:
                h.check(h.snapshot(False) == frozen, '数据库回退摘要异常')
            h.check(config() == original, '外部配置变更')
            head = h.git('rev-parse', 'HEAD').decode().strip()
            h.check(head in (B, T), '外部版本变动')
            if head == T:
                h.git('status', '--short', '--untracked-files=no')
                h.git('reset', '--keep', B)
            workspace()
            h.permissions()
            h.start_web(OLD)
            dbcheck()
        if stopped:
            h.system('start', *h.SERVICES)
        ready()
        if down:
            h.run(*h.DC, *h.UP, 'nginx')
            h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and h.panel())
            timing.ready()
        h.system('start', h.TIMER)
        health(OLD, mx)
        h.check(h.verify(B, baseline) == baseline, '回退待复核基线不符')
        dbcheck()
        h.check(h.snapshot(False) == frozen, '回退后摘要变化')
        h.print('已恢复', B, OLD)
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
        preflight()
        h.snapshot(False)
        return
    t.require_quiet = not args.allow_active_staff
    h.print('豁免固定窗口', args.allow_any_time, '豁免员工在线', args.allow_active_staff)
    set_window(args.allow_any_time, datetime.now(timezone.utc))
    h.window(1500)  # Preserve the reviewed 25-minute start reserve.
    gate(900)
    out = Path(tempfile.mkdtemp(dir=t.D, prefix='release-'))
    h.print('记录目录', out)
    h.mark('留存验证备份')
    digest = keep_backup(out)
    trial = json.loads((t.D / 'rehearsal.json').read_bytes())
    if trial['dump'] != digest:
        rehearsal(out, digest)
    else:
        h.print('与阶段 0 已恢复验证的完整备份相同')
    h.check(retained_digest(out, fresh=True) == digest, '正式备份变化')
    if trial['dump'] == digest:
        h.atomic(out / 'rehearsal.json', json.dumps(trial).encode())
    h.check(t.config() == original and mx_digest() == mx, '停服前配置变化')
    h.mark('停服前验收及待复核基线')
    baseline = h.verify(BASE)
    dbcheck()
    t.health(OLD, mx)
    h.window(1500)
    switch(out, baseline, original, mx, gate(900), timing, digest)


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
