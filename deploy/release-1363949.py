"""Payroll v1 to v2, staff v3 and cases v2 unchanged. Manual --prepare, --check-evidence or --execute (tmux). Run outside the production checkout with python3 -IBu."""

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

BASE = 'd9aa3e734bb1d244723bfcab56c4561f493c477b'
TARGET = '276de21e387bf3144a632b6f17a892599bf726e2'
PAYROLL_PIN = 'e622d634170b3eb7bc0e50575a358661fd5b111d4d863f8bb2dc463a045c96b1'
RULE_BASE = 'f12a16c53135426a84256b251ca53c9e7f3c2d7d'
RULE_FILES = {
    'DATA_SPEC.md', 'cases/analytics.py', 'cases/routes.py', 'cases/rules.py',
    'static/js/language.js', 'static/js/pages/cases.js', 'static/js/pages/intervals.js',
    'tests/test_cases_browser.py', 'tests/test_cases_import_policy.py',
    'tests/test_intervals.js', 'tests/test_payroll_policy.py',
}
OLD = None
ROOT = Path('/opt/sms-platform')
BACKUP = ROOT.parent / 'sms-platform-backup'
PREFIX = 'payroll-276de21-'
RECEIPT = BACKUP / 'payroll-276de21.json'
# Only this completed preparation from 0812c3f may cross the CLI revision.
PREVIOUS_SCRIPT = '5c421e9b521392f832e7ee0044fc85c249eb684ea05320bc711a52c30c16bcdb'
PREVIOUS_DIRECTORY = 'payroll-276de21-dl4a7h5_'
PREVIOUS_IMAGE = 'sha256:9d6ddbd640c042dadb36165056e08853ee362295a6da35c8b83f3320a9234a5f'
PREVIOUS_ROLLBACK = 'sha256:8f064dff20365231f7c9e9a2087504871d4edb57c09e72a6349745823e10ad90'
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
    validate_scope(guard)


def validate_scope(guard):
    h.check(h.sha(installer('payroll')) == PAYROLL_PIN, '工资升级 SQL 摘要异常')
    h.git('merge-base', '--is-ancestor', BASE, TARGET)
    h.git('merge-base', '--is-ancestor', RULE_BASE, TARGET)
    h.check(
        set(h.git('diff', '--name-only', RULE_BASE, TARGET).decode().splitlines()) == RULE_FILES,
        '奖金规则增量清单不符',
    )
    h.git(
        'diff',
        '--quiet',
        BASE,
        TARGET,
        '--',
        'Dockerfile',
        'docker-compose.yml',
        'requirements.txt',
        'nginx',
        'ses_feedback.py',
    )
    h.check(
        set(h.git('diff', '--name-only', BASE, TARGET, '--', '*.sql').decode().splitlines())
        == {'deploy/install-payroll.sql'},
        '非预期 SQL 差异',
    )
    h.check(
        h.git('diff', '--name-only', '--no-renames', '--diff-filter=D', BASE, TARGET).splitlines()
        == [],
        '非预期删除文件',
    )
    h.git('diff', '--quiet', BASE, TARGET, '--', '.dockerignore', 'deploy/*.Dockerfile', 'deploy/staff-guard.py')
    h.check(h.ref(BASE, 'deploy/staff-guard.py') == guard, '基线维护策略不同')
    h.static_files = (
        h.git('diff', '--name-only', '-z', BASE, TARGET, '--', 'static/')
        .decode()
        .split('\0')[:-1]
    )
    h.check(
        set(h.static_files)
        == {
            'static/js/pages/users.js',
            'static/css/style.css',
            'static/js/language.js',
            'static/js/pages/cases.js',
            'static/js/pages/intervals.js',
            'static/js/pages/payroll.js',
        },
        '目标静态清单不符',
    )


def workspace():
    head = h.git('rev-parse', 'HEAD').decode().strip()
    h.check(head == BASE, f'本次仅允许从 {BASE} 升级，实际 HEAD 为 {head}，请核对生产基线，勿重置生产版本')
    h.clean()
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


def dbcheck(upgraded=False):
    out = h.run('bash', 'deploy/check-db-modules.sh').decode().splitlines()
    for token in (
        '邮箱全部暂停 True',
        '无效索引数 0',
        f'工资逐日明细账 v{2 if upgraded else 1} 字段、外键、索引与最小权限检查通过',
        '分案与回款 v2 权限、规则冻结及去重索引检查通过',
        '档案 v3 全部字段、权限及索引契约通过',
        '档案字段、表权限和五项索引检查 True',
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
    h.print('check-db-modules.sh 通过')


def keep_backup(out, since=None):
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
    if since is not None:
        h.check(marker.stat().st_mtime_ns >= since, '未找到本次全量备份')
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
    return 'sms-local:payroll-276de21-' + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'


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
    h.run(
        'docker',
        'run',
        '--rm',
        '--network',
        'none',
        '--pull=never',
        '--entrypoint',
        'sh',
        t.NEW,
        '-ec',
        'test ! -e /app/static/js/pages/account-stages.js',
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


def require_engine_case(lines, mod, engine):
    if mod in ('test_contact_page_policy.ContactPage', 'test_report_speed_policy.ReportSpeed'):
        # These tests deliberately cancel SQL. Only tolerate the Flask error
        # logger for expected exceptions, never unittest errors or skips.
        prefix = f'test_{engine} ({mod}.test_{engine}) ...'
        start = next((i for i, line in enumerate(lines) if line.startswith(prefix)), None)
        h.check(start is not None, '缺少 ' + prefix)
        lines = lines.copy()
        expected = 'psycopg2.errors.QueryCanceled: cancel' if engine == 'postgres' else 'TimeoutError'
        pending = False
        for i in range(start, len(lines)):
            line = lines[i]
            if i > start and re.match(r'^(?:test\w*\s+\(|-{6,}|={6,})', line):
                break
            if re.search(r'ERROR in errors: Internal error id=[0-9a-f]{16}$', line):
                h.check(not pending, '非预期错误 ' + prefix)
                lines[i] = line.replace('ERROR in errors:', 'errors:')
                pending = True
            elif line == expected:
                pending = False
        h.check(not pending, '非预期错误 ' + prefix)
    t.require_case(lines, mod, engine)


def validate_logs(logs, browser, passwords):
    lines = logs.rstrip().splitlines()
    h.check(
        all(lines.count(x) == 1 for x in ('# tests 36', '# pass 36', '# fail 0', '# skipped 0'))
        and 'country overrides copied TL fields and duplicate keys require an explicit revision' in logs
        and 'signed fixed TL and percent rules round-trip without losing micros' in logs
        and 'filtered points salary uses exact period denominator and signed TL' in logs
        and 'payroll filters by team report fields' in logs
        and 'payroll groups by lead and currency' in logs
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
        and '(test_payroll_policy.FixedBonus.test_country_locked_commissions_and_legacy_reads) ... ok' in logs
        and lines[-1] == f'OK (skipped={len(expected)})'
        and re.findall(r'(?m)^Ran (\d+) tests ', logs) == ['209'],
        'Python 回归或跳过项异常',
    )
    for mod in (
        'test_staff_onboarding_policy.LeadCodes',
        'test_staff_onboarding_policy.EmployeePortal',
        'test_staff_onboarding_policy.LegacyRoster',
        'test_staff_onboarding_policy.StaffV3Upgrade',
        'test_staff_documents_policy.StaffDocuments',
        'test_cases_import_policy.StageFiles',
        'test_cases_import_policy.CasesV2Upgrade',
        'test_cases_import_policy.ClientStages',
        'test_payroll_policy.Payroll',
        'test_payroll_policy.Contract',
        'test_payroll_policy.Incentives',
        'test_payroll_policy.PayrollUpgrade',
        'test_report_speed_policy.ReportSpeed',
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
            require_engine_case(lines, mod, engine)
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
    h.check(browser.rstrip().endswith('\nOK') and re.search(r'(?m)^Ran 18 tests ', browser), 'Chromium')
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
        'test_payroll_browser.PayrollBrowser.test_payroll',
        'test_cases_browser.CasesBrowser.test_import',
        'test_staff_onboarding_browser.ReviewBrowser.test_intake',
        'test_voice_pages_browser.VoicePages.test_lazy_routes_keep_ve_time',
    ):
        h.check(browser.count('(' + case + ') ...') == 1, 'Chromium 缺少或重复 ' + case)
    h.print('JS 36，Python 209（预期跳过', len(expected), '），改密专项 4，Chromium 18 通过')

    return dict(
        js=36,
        python_total=209,
        python_passed=209 - len(expected),
        python_skips=expected,
        passwords=4,
        chromium=18,
    )


def check_rehearsal():
    dump = t.D / 'before.dump'
    t.check_private(dump, 0o600)
    digest = h.run('sha256sum', dump, timeout=300).split()[0].decode()
    record = json.loads((t.D / 'rehearsal.json').read_bytes())
    h.check(
        record['image'] == t.NEW
        and record['versions'] == dict(staff=3, cases=2, payroll=2)
        and record['dump'] == digest == (t.D / 'before.dump.sha256').read_text().split()[0]
        and record['migration'] == [PAYROLL_PIN, PAYROLL_PIN]
        and re.fullmatch('16[0-9]{4}', record['pg'])
        and re.fullmatch('[0-9a-f]{64}', record['history']),
        '迁移演练、备份或镜像证据不符',
    )


def receipt(config, mx):
    logs = {}
    for name in (
        'before.dump.sha256',
        'rehearsal.json',
        'unassigned.tsv',
        'tests.log',
        'browser.log',
        'manifest.sha256',
        'passwords.log',
        'build.log',
        'syntax.log',
    ):
        t.check_private(t.D / name, 0o600)
        logs[name] = h.sha((t.D / name).read_bytes())
    check_rehearsal()
    counts = validate_logs(
        *((t.D / name).read_text() for name in ('tests.log', 'browser.log', 'passwords.log'))
    )
    verify_image()
    syntax = (t.D / 'syntax.log').read_text().splitlines()
    h.check(syntax == changed_js(), 'JS 语法校验清单不符')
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
    h.check(
        saved.get('EVIDENCE_OK') == 1
        and saved.get('target') == TARGET
        and saved.get('base') == BASE
        and saved.get('rollback') == OLD,
        '阶段 0 版本不符',
    )
    # Recompute all fields, including test/backup checks and image verification.
    # Never rewrite the signed-off receipt or trust its script field generically.
    expected = receipt(config, mx)
    if saved.get('script') == PREVIOUS_SCRIPT:
        h.check(
            t.D.name == PREVIOUS_DIRECTORY and t.NEW == PREVIOUS_IMAGE and OLD == PREVIOUS_ROLLBACK,
            '旧版预检证据与已复核批次不符',
        )
        expected['script'] = PREVIOUS_SCRIPT
    h.check(saved == expected, '证据或受保护文件变化')
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def prepare():
    workspace()
    original = t.config()
    mx = mx_digest()
    # No live SQL or HTTP in phase zero. Check the runtime via container metadata.
    h.healthy({'CANDIDATE_IMAGE': OLD}, t.ST)
    for image in ('postgres:16-alpine', 'node:22-alpine', QA):
        h.run('docker', 'image', 'inspect', image)
    t.D = Path(tempfile.mkdtemp(dir=BACKUP, prefix=PREFIX))
    h.print('隔离记录目录', t.D)
    h.mark('校验 24h 备份')
    digest = keep_backup(t.D)
    # The pair of hard links survives rotation. Do not block the scheduled
    # backup during the long offline suites. Both deployment locks stay held.
    os.close(h.fds.pop())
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
    try:
        restore_and_verify(t.D, digest)
    except subprocess.CalledProcessError as exc:
        state = re.search(rb'(?m)^(?:ERROR|FATAL|PANIC): +([A-Z0-9]{5}):', exc.stderr or b'')
        h.print('隔离恢复或迁移失败', h.phase, 'SQLSTATE', state[1].decode() if state else 'unknown')
        raise
    workspace()
    h.check(t.config() == original, '构建期间配置变化')
    h.healthy({'CANDIDATE_IMAGE': OLD}, t.ST)
    h.check(mx_digest() == mx, 'MX 凭据变化')
    h.mark('签发候选证据')
    h.atomic(RECEIPT, json.dumps(receipt(original, mx), sort_keys=True).encode())
    t.check_private(RECEIPT, 0o600)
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


def replica_command(cmd, *, data=None, stdin=None, timeout=600):
    h.window()
    return subprocess.run(
        cmd,
        input=data,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=min(timeout, max(1, h.END - time.time())),
        check=True,
    ).stdout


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
            [
                *base,
                'psql',
                '-XqAt',
                '-v',
                'VERBOSITY=verbose',
                '-v',
                'ON_ERROR_STOP=1',
                '-v',
                'quiet=false',
                '-U',
                role,
                '-d',
                h.LIVE,
            ],
            data=data,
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
                stdin=f,
                timeout=1200,
            )
        before = migrate(query, out, rehearsal=True)
        h.mark('保存副本演练证据')
        h.atomic(
            out / 'rehearsal.json',
            json.dumps(
                dict(
                    image=t.NEW,
                    dump=digest,
                    pg=version.decode(),
                    versions=dict(staff=3, cases=2, payroll=2),
                    migration=[PAYROLL_PIN, PAYROLL_PIN],
                    history=before,
                )
            ).encode(),
        )
    finally:
        # Preserve the primary error even if removal also fails.
        failed = sys.exc_info()[0] is not None
        try:
            subprocess.run(
                ['docker', 'rm', '-fv', cid],
                timeout=60,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            h.print('隔离 PG16 清理失败，请人工检查', cid[:12])
            if not failed:
                h.mark('清理隔离 PG16')
                raise


def capacity():
    # Bound the live database by the largest database on this volume without live SQL.
    size = (
        int(
            h.run(
                'docker',
                'exec',
                'sms-platform-db',
                'sh',
                '-ec',
                'du -sk "$PGDATA"/base/* | sort -nr | head -1',
            ).split()[0]
        )
        * 1024
    )
    free = (
        int(
            h.run('docker', 'exec', 'sms-platform-db', 'sh', '-ec', 'df -Pk "$PGDATA"')
            .splitlines()[-1]
            .split()[3]
        )
        * 1024
    )
    h.check(
        size > 0 and min(free, shutil.disk_usage(BACKUP).free) > 4 * size + 2**30,
        '恢复演练或数据库副本空间不足',
    )


def frozen_oid(name):
    h.check(re.fullmatch('payroll_v1_[0-9a-f]{12}', name), '副本名称异常')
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
    failed = name.replace('payroll_v1_', 'payroll_failed_')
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


RUNTIME = b"""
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


def changed_js():
    return [p for p in h.static_files if p.endswith('.js')]


def bind_old():
    global OLD
    path = BACKUP / 'payroll-d9aa3e7.json'
    t.check_private(path, 0o600)
    old = json.loads(path.read_bytes())
    image = old.get('image', '')
    h.check(
        old.get('EVIDENCE_OK') == 1
        and old.get('target') == BASE
        and re.fullmatch('sha256:[a-f0-9]{64}', image),
        '旧版本证据异常',
    )
    items = h.inspect(*h.FOUR[:3])
    h.check(
        len(items) == 3 and all(x['State']['Running'] and x['Image'] == image for x in items),
        '三容器与旧版本证据不一致',
    )
    h.check(OLD in (None, image), '回滚镜像在操作期间变化')
    OLD = t.OLD = image


def installer(module, rev=TARGET):
    return h.ref(rev, 'deploy/install-' + module + '.sql')


def contract(module, rev=TARGET):
    key = ('CONTRACT' if module == 'cases' else module.upper() + ' CONTRACT').encode()
    return installer(module, rev).split(b'-- BEGIN ' + key)[1].split(b'-- END ' + key)[0]


def contracts(query, upgraded):
    rev = TARGET if upgraded else BASE
    for module in ('staff', 'cases', 'payroll'):
        h.mark(module + ' runtime 契约')
        query(contract(module, rev), 'sms_runtime')
    query(RUNTIME, 'sms_runtime')
    versions = query(b"""SELECT max(version) FILTER(WHERE module='staff'),
      max(version) FILTER(WHERE module='cases'),max(version) FILTER(WHERE module='payroll'),
      to_regclass('payroll_periods') IS NULL AND to_regclass('payroll_entries') IS NULL
        AND to_regclass('payroll_daily_items') IS NULL FROM module_migrations;""")
    h.check(versions.strip() == (b'3|2|2|t' if upgraded else b'3|2|1|t'), '模块版本异常或旧 payroll 表残留')


def history(query):
    # Hash ordered row digests in PostgreSQL. No PII leaves the database.
    tables = (
        'users access_grants business_access role_permissions team_config sms_billing_prices '
        'mail_billing_baseline email_config case_stages case_account_stages case_clients '
        'case_rule_versions case_import_batches case_assignments case_repayments case_import_issues '
        'payroll_daily_rates payroll_unbind_rulings payroll_adjustments '
        'staff_profiles staff_bindings staff_requests staff_review_log staff_lead_codes staff_sequences '
        'staff_invite_links staff_blacklist staff_attachments staff_documents staff_document_log '
        'staff_profile_change_requests'
    )
    statements = ["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL TIME ZONE 'UTC';"]
    for table in tables.split():
        statements.append(f"""SELECT count(*),encode(sha256(convert_to(
          coalesce(string_agg(d,'' ORDER BY d COLLATE "C"),''),'UTF8')),'hex')
          FROM (SELECT encode(sha256(convert_to(to_jsonb(r)::text,'UTF8')),'hex') d FROM {table} r) hashes;""")
    data = query(('\n'.join(statements) + '\nROLLBACK;').encode())
    h.check(
        len(data.splitlines()) == len(tables.split())
        and all(re.fullmatch(rb'[0-9]+[|][0-9a-f]{64}', row) for row in data.splitlines()),
        '历史摘要异常',
    )
    snapshot = query(b'\\set quiet false\n' + h.ref(TARGET, 'deploy/staff-snapshot.sql'))
    h.check(re.fullmatch(rb'(?:[0-9]+[|]){6}[0-9]+\n[0-9a-f]{32}\n', snapshot), '邮件与授权计费摘要异常')
    return data + snapshot


def stages(query):
    # The standalone SELECT uses integer active flags; PG16 stores booleans.
    prefix = b"""WITH users AS (SELECT id,team_creator_id,role,is_active::int AS is_active,deleted_at
                             FROM public.users)"""
    return query(prefix + b'\n' + h.ref(TARGET, 'deploy/check-payroll-stages.sql'))


def migrate(query, out, *, rehearsal):
    contracts(query, False)
    h.mark('迁移前阶段归属及历史摘要')
    unassigned = stages(query)
    h.atomic(out / 'unassigned.tsv', unassigned.replace(b'|', b'\t'))
    if unassigned:
        h.print(
            '注意：仍有在用账户的未挂甲方阶段',
            len(unassigned.splitlines()),
            '项，详见',
            out / 'unassigned.tsv',
        )
    before = history(query)
    for attempt in range(2 if rehearsal else 1):
        h.mark(f'所有者执行 install-payroll.sql 第 {attempt + 1} 次')
        query(installer('payroll'))
        contracts(query, True)
        h.mark('历史、邮件与授权计费摘要复核')
        h.check(history(query) == before, '迁移导致历史数据变化')
    return h.sha(before)


def live(data, role='sms_user'):
    return h.sql(data, role=role)


def owner(data, role='sms_user'):
    # Only the pinned payroll blob can run with writes enabled.
    if role == 'sms_user' and data == installer('payroll') and h.sha(data) == PAYROLL_PIN:
        return h.sql(data, write=True)
    return live(data, role)


def verify_payroll():
    paths = (
        h.git('ls-tree', '-r', '--name-only', TARGET, '--', 'payroll/', 'deploy/install-payroll.sql')
        .decode()
        .splitlines()
    )
    h.check('payroll/schema.py' in paths and 'deploy/install-payroll.sql' in paths, '工资文件清单缺失')
    for path in paths:
        digest = h.sha(h.ref(TARGET, path))
        h.check(h.sha(Path(path).read_bytes()) == digest, '工资工作树不符')
        h.check(
            h.run('docker', 'exec', h.APP, 'sha256sum', '/app/' + path).split()[0].decode() == digest,
            '工资镜像文件不符',
        )
    contracts(live, True)
    dbcheck(True)


def panel():
    return (
        h.run(
            'docker',
            'exec',
            h.NG,
            'curl',
            '--noproxy',
            '*',
            '-kfsS',
            '--max-time',
            '6',
            '-o',
            '/dev/null',
            '-w',
            '%{http_code}',
            'https://127.0.0.1/panel',
        )
        == b'200'
        and h.panel()
    )


def isolate(local, mx):
    h.start_web(t.NEW)
    h.run(*local, *h.UP, 'nginx')
    for name in (h.APP, h.NG, 'sms-platform-db'):
        h.check(not h.run('docker', 'port', name), '隔离阶段端口暴露')
    h.wait_for(panel)
    h.nginx()
    for path in h.static_files:
        h.check(h.https('/' + path) == h.ref(TARGET, path), '静态文件不符 ' + path)
    h.check(mx_digest() == mx, 'MX 凭据变化')
    cfg = json.loads(h.run(*h.DC, 'config', '--format', 'json'))
    env = cfg['services']['app']['environment']
    h.check(env['SMS_DB_MODE'] == 'runtime' and env['ENABLE_IN_PROCESS_WORKERS'] == '0', '隔离运行模式变化')
    h.guard['compare'](h.inspect(h.APP), env, h.guard['mount_plan'](cfg))
    verify_payroll()


def mark_open(out):
    # Durable point of no return BEFORE starting any writer, including worker/watch.
    h.atomic(out / 'writes-open', (TARGET + '\n').encode())
    fd = os.open(out, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def public(timing):
    h.run(*h.DC, *h.UP, 'nginx')
    h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and panel())
    timing.ready()


def switch(out, baseline, original, mx, online, timing):
    closed = out / 'closed.yml'
    h.atomic(closed, b'services:\n  nginx:\n    ports: !reset []\n')
    local = h.DC + ['-f', str(closed)]
    plan = json.loads(h.run(*local, 'config', '--format', 'json'))
    cfg = plan['services']
    h.check(not any(cfg[k].get('ports') for k in ('app', 'db', 'nginx')), '未能隔离端口')
    h.check(
        h.inspect(h.NG)[0]['Image']
        == h.run('docker', 'image', 'inspect', '-f', '{{.Id}}', cfg['nginx']['image']).decode().strip(),
        'Nginx 标签漂移',
    )
    name = 'payroll_v1_' + secrets.token_hex(6)
    clone = None
    stopped = down = opened = False
    try:
        h.mark('暂停 Infinity 并复核门禁')
        t.pause()
        verify_image()
        h.check(gate(900) == online and t.config() == original, '停服前摘要变化')
        bind_old()
        stopped = True
        h.mark('停止后台')
        h.system('stop', *h.SERVICES)
        h.check(
            not set(h.FOUR[1:3]).intersection(
                h.run('docker', 'ps', '--format', '{{.Names}}').decode().splitlines()
            ),
            '后台未停止',
        )
        h.check(gate(900) == online, '停后台后摘要变化')
        h.mark('关闭公网与 Web')
        down = True
        timing.stop()
        h.run(*h.DC, 'stop', '-t', '40', 'nginx', 'app')
        h.wait_for(h.sessions, 30)
        frozen = gate(600)
        h.check(frozen == online and t.config() == original, '停写点配置变化')
        h.atomic(out / 'frozen.snapshot', frozen)
        h.mark('锁定停写点历史摘要')
        frozen_history = h.sha(history(live))
        h.atomic(out / 'history.sha256', frozen_history.encode())
        h.mark('创建禁连 payroll v1 副本')
        clone = freeze(name)
        h.print('迁移前禁连副本', name)
        h.atomic(
            out / 'clone.json', json.dumps(dict(name=name, oid=clone['oid'], source=clone['source'])).encode()
        )
        h.check(migrate(owner, out, rehearsal=False) == frozen_history, '停写点历史摘要变化')
        h.mark('快进并隔离验收')
        h.git('merge', '--ff-only', TARGET)
        h.permissions()
        since = str(int(time.time()))
        isolate(local, mx)
        verify_frozen(name, clone)
        h.git('diff', '--quiet', TARGET, '--', '.', ':!ses_feedback.py')
        h.check(
            h.git('rev-parse', 'HEAD').strip() == TARGET.encode()
            and t.config() == original
            and t.guarded_snapshot() == frozen,
            '开放前版本或摘要变化',
        )
        h.check(h.sha(history(live)) == frozen_history, '开放前历史摘要变化')
        h.idle()
        h.window(300)
        h.mark('写入 writes-open，之后只允许人工处置')
        mark_open(out)
        opened = True
        h.system('start', *h.SERVICES)
        t.ready()
        items = h.inspect(*h.FOUR[:3])
        h.check(
            len(items) == 3
            and all(
                c['Image'] == t.NEW
                and c['State']['Running']
                and not c['State']['OOMKilled']
                and not c['RestartCount']
                for c in items
            ),
            '后台镜像变化',
        )
        h.guard['compare'](items, cfg['app']['environment'], h.guard['mount_plan'](plan))
        public(timing)
        h.system('start', h.TIMER)
        h.mark('正式服务与后台独占锁验收')
        t.health(t.NEW, mx)
        h.verify(TARGET, baseline)
        verify_payroll()
        t.observe(out, since)
        t.health(t.NEW, mx)
        verify_frozen(name, clone)
        h.check(h.snapshot(False) == frozen and t.config() == original, '开放后摘要变化，请人工复核')
        h.print('发布通过', TARGET, '保留禁连副本', name)
    except BaseException:
        if opened or os.path.lexists(out / 'writes-open'):
            h.print('writes-open 已存在，禁止自动回退或覆盖新数据，请人工排查', out, name)
            raise
        h.rollback = True
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        h.mark('开放写入前失败，恢复基线')
        if down:
            h.system('stop', *h.SERVICES)
            h.run(*h.DC, 'stop', '-t', '40', 'nginx', 'app')
            if clone is not None:
                restore(name, clone)
                contracts(live, False)
                h.check(h.sha(history(live)) == frozen_history, '恢复库历史摘要不符，保持停服')
                h.check(h.snapshot(False) == frozen, '恢复库摘要不一致，保持停服')
            h.check(t.config() == original, '配置已被外部修改')
            head = h.git('rev-parse', 'HEAD').decode().strip()
            h.check(head in (BASE, TARGET), '外部版本变化')
            if head == TARGET:
                h.git('reset', '--keep', BASE)
            workspace()
            h.permissions()
            h.start_web(OLD)
        if stopped:
            h.system('start', *h.SERVICES)
            t.ready()
        if down:
            public(timing)
        h.system('start', h.TIMER)
        t.health(OLD, mx)
        h.verify(BASE, baseline)
        dbcheck()
        h.snapshot(False)
        h.print('基线恢复通过', BASE)
        raise


def execution_policy(args, now):
    h.print('豁免固定窗口', args.allow_any_time, '豁免员工在线', args.allow_active_staff)
    if args.allow_any_time:
        # Keep a bounded execution deadline and all remaining-time checks.
        h.START, h.END = 0, int(now.timestamp()) + 7200
    else:
        h.START, h.END = h.maintenance_window(now)
    h.window(1500)
    # guarded_snapshot still checks pending/scheduled SMS and mail on every call.
    t.require_quiet = not args.allow_active_staff


def execute(args, timing):
    if args.execute:
        h.check(os.environ.get('TMUX') and sys.stdin.isatty(), '请在 tmux 内手动执行')
        h.run('tmux', 'display-message', '-p', '#{session_id}')
        execution_policy(args, datetime.now(timezone.utc))
    if not args.check_evidence:
        t.deployment_locks()
    workspace()
    bind_old()
    if args.prepare:
        prepare()
        return
    original = t.config()
    mx = mx_digest()
    t.health(OLD, mx)
    evidence(original, mx)
    if args.check_evidence:
        return
    h.window(1500)
    gate(900)
    contracts(live, False)
    dbcheck()
    out = Path(tempfile.mkdtemp(dir=t.D, prefix='release-'))
    h.print('记录目录', out)
    h.mark('停写前全量备份与隔离恢复验证')
    # backup-verified.sh acquires backup.lock itself. Reacquire nonblocking and
    # hold it through cutover; any competing automatic backup aborts this run.
    started = time.time_ns()
    h.run('bash', 'deploy/backup-verified.sh', timeout=1100)
    keep_backup(out, started)
    baseline = h.verify(BASE)
    t.health(OLD, mx)
    switch(out, baseline, original, mx, gate(900), timing)


def parse_args(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    for option in ('--prepare', '--check-evidence', '--execute'):
        mode.add_argument(option, action='store_true')
    parser.add_argument('--allow-any-time', action='store_true', help='仅本次豁免固定维护窗口')
    parser.add_argument('--allow-active-staff', action='store_true', help='仅本次豁免员工会话和心跳')
    args = parser.parse_args(argv)
    if not args.execute and (args.allow_any_time or args.allow_active_staff):
        parser.error('豁免参数仅适用于 --execute')
    return args


def cli(argv):
    args = parse_args(argv)
    if os.geteuid() != 0:
        sys.exit('root required')
    if Path(__file__).resolve().is_relative_to(ROOT.resolve()):
        sys.exit('请从生产工作树外运行')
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
