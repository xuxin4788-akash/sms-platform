"""Code-only 6ea75a3. Run outside the production checkout with python3 -IBu."""

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import secrets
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

BASE = '6e5953ad81b4f7fd47ab56ca8a0830b8a3a36dd5'
PREVIOUS_RELEASE = '1aaa60b61d48cb237243ef7060c963b1f7f2fef3'
ANALYTICS = '937aa50bef8cbc65f2d142274261de31c99404ce'
TRAINER_BASE = '5b3ff086e6d11dfc8d3bfc44b68ffff82d3d4d5e'
TRAINER_TARGET = '18c3061b97d3c9d969a2559625c7cc91657b73cf'
TRAINER_RELEASE = '8c3a67ed74360273dafd5b7a0df0084f1f424ba4'
TARGET = '6ea75a377de28faf9626b8b0952fe61c7c36347f'
BASE_IMAGE = 'sha256:f829a099cceef2e9b7fc1a2bc31394eb8aa42aeda3a49fac1155e7c8c2620178'
OLD = None  # Bound once per run to the verified production receipt and running trio.
ROOT = Path('/opt/sms-platform')
BACKUP = ROOT.parent / 'sms-platform-backup'
PREFIX = 'code-6ea75a3-'
RECEIPT = BACKUP / 'code-6ea75a3.json'
MX_SOURCE = Path('/etc/sms-platform/ses-mx-credentials')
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
    validate_scope(guard)


# Keep the obsolete tools absent from the inherited image.
RETIRED = ('deploy/release-e3d31e1.py', 'tests/test_release_e3d31e1.py')
# No asset changes. Still exercise the same JS syntax and HTTPS probes on both revisions.
STATIC_PROBES = (
    'static/css/staff.css', 'static/js/language.js', 'static/js/staff/insights.js',
    'static/js/staff/roster.js', 'static/js/staff/workbench.js',
)


def validate_scope(guard):
    h.check(not h.git('log', '--full-history', '--format=%H', BASE+'..'+TARGET,
                      '--', ':(icase)*.sql'), '提交范围中存在 SQL 变更')
    h.git('diff', '--quiet', BASE, TARGET, '--', '*.sql', 'docker-compose.yml', 'Dockerfile',
          'requirements.txt', 'nginx', 'ses_feedback.py', 'deploy/staff-guard.py')
    for start, end, expected in (
        (BASE, PREVIOUS_RELEASE, {'A\tdeploy/release-6e5953a.py', 'A\ttests/test_release_6e5953a.py'}),
        (PREVIOUS_RELEASE, ANALYTICS, {'M\tDATA_SPEC.md', 'M\tstaff/insights.py',
                                    'M\ttests/test_staff_onboarding_policy.py'}),
        (ANALYTICS, TRAINER_BASE, {'A\tdeploy/release-937aa50.py', 'A\ttests/test_release_937aa50.py'}),
        (TRAINER_BASE, TRAINER_TARGET, {'M\tDATA_SPEC.md', 'M\tstaff/attachments.py',
                                'M\ttests/test_staff_attachments_policy.py',
                                'M\ttests/test_staff_onboarding_policy.py'}),
        (TRAINER_TARGET, TRAINER_RELEASE, {'A\tdeploy/release-18c3061.py',
                                           'A\ttests/test_release_18c3061.py'}),
        (TRAINER_RELEASE, TARGET, {'M\ttests/test_staff_onboarding_browser.py'}),
    ):
        changes = h.git('diff', '--name-status', '--no-renames', start, end).decode().splitlines()
        h.check(set(changes) == expected, '发布范围不符 ' + end[:7])
        h.check(h.git('rev-list', '--parents', '-1', end).split() == [end.encode(), start.encode()],
                '发布提交链不符 ' + end[:7])
    h.git('diff', '--quiet', BASE, TARGET, '--', '.dockerignore', 'deploy/*.Dockerfile', 'static/')
    h.check(h.ref(BASE, 'deploy/staff-guard.py') == guard, '基线维护策略不同')


def workspace():
    h.check(h.git('branch', '--show-current').strip() == b'main', '生产分支必须为 main')
    head = h.git('rev-parse', 'HEAD').decode().strip()
    h.check(head == BASE, f'本次仅允许从 {BASE} 升级，实际 HEAD 为 {head}，请核对生产基线，勿重置生产版本')
    h.clean()
    h.check(h.sha(Path('deploy/staff-guard.py').read_bytes()) == GUARD_PIN, '本地维护策略变化')
    h.git('diff', '--quiet', BASE, '--', '.', ':!ses_feedback.py')
    extra = set(h.git('ls-files', '--others', '--exclude-standard', '-z').split(b'\0'))
    h.check(not extra.difference({b'', b'.env', b'docker-compose.override.yml'}),
            '存在未跟踪的非运行配置文件，请人工复核 git status --short')


def mx_digest(offline=False):
    # Compare the current bind source with the running mount as well as the receipt.
    src = MX_SOURCE
    h.check(src.is_file() and not src.is_symlink() and src.stat().st_size, 'MX 凭据源异常')
    if offline:
        # No exec in any production container during preparation.
        return (h.sha(src.read_bytes()) + '  ' + t.MX + '\n').encode()
    digest = h.run('docker', 'exec', h.APP, 'sha256sum', t.MX)
    h.check(digest.split()[0].decode() == h.sha(src.read_bytes()), 'MX 凭据源与挂载不符')
    return digest


def isolated(image, mx, revision):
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
    for name in (*h.FOUR, 'sms-platform-db'):
        h.check(not h.run('docker', 'port', name), '隔离阶段端口暴露')
    h.nginx()
    dbcheck()
    verify_static(revision)


def verify_static(revision):
    h.check(revision in (BASE,TARGET), '静态验收版本错误')
    for name in STATIC_PROBES:
        h.check(h.https('/' + name) == h.ref(revision, name), '静态文件不符 ' + name)
    h.print('隔离三容器及全部静态探测文件通过', len(STATIC_PROBES))


def dbcheck():
    out = h.run('bash', 'deploy/check-db-modules.sh').decode().splitlines()
    for token in (
        '邮箱全部暂停 True',
        '无效索引数 0',
        '工资逐日明细账 v2 字段、外键、索引与最小权限检查通过',
        '分案与回款 v2 权限、规则冻结及去重索引检查通过',
        '档案 v4 全部字段、权限及索引契约通过',
        'staff_handover_log 缺少字段 [] 缺少权限 [] 额外权限 []',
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
    return 'sms-local:' + PREFIX + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'


def syntax_files():
    return [p for p in STATIC_PROBES if p.endswith('.js')]


def bind_old():
    global OLD
    path = BACKUP / 'code-6e5953a.json'
    old = read_signed(path)
    image = old.get('image', '')
    h.check(
        type(old.get('EVIDENCE_OK')) is int and old['EVIDENCE_OK'] == 1
        and old.get('target') == BASE
        and isinstance(image, str)
        and re.fullmatch('sha256:[0-9a-f]{64}', image),
        '旧版本证据异常',
    )
    h.check(image == BASE_IMAGE, '回滚镜像与已验收的 6e5953a 不符')
    items = h.inspect(*h.FOUR[:3])
    h.check(
        len(items) == 3 and all(x['State']['Running'] and x['Image'] == image for x in items),
        '三容器与旧版本证据不一致',
    )
    h.check(OLD in (None, image), '回滚镜像在操作期间变化')
    OLD = t.OLD = image


def target_files():
    files = {}
    with tarfile.open(fileobj=io.BytesIO(h.git('archive', TARGET))) as archive:
        for item in archive:
            if item.isdir():
                continue
            h.check(item.isfile(), '目标存在特殊文件')
            files[item.name] = h.sha(archive.extractfile(item).read())
    files['ses_feedback.py'] = t.SES
    return files


def manifest():
    files = target_files()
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
    h.run('docker','run','--rm','--read-only','--network','none','--pull=never',
          '-w','/app','--entrypoint','sh',t.NEW,'-ec',
          'for f do test ! -e "$f" && test ! -L "$f" || exit 1; done','retired',*RETIRED)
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


def validate_passwords(passwords):
    # unittest writes to stderr. Buffered stdout can flush the two benchmark
    # lines after OK when Docker combines the streams into passwords.log.
    timing = r'500 reset total [0-9]+\.[0-9]{3}s, lock request through response [0-9]+\.[0-9]{3}s'
    summary = r'(?m)^Ran 4 tests in [0-9]+\.[0-9]+s\n\nOK(?:\n' + timing + r'){0,2}\n?\Z'
    h.check(re.findall(r'(?m)^Ran (\d+) tests ', passwords) == ['4']
            and re.search(summary, passwords) and ' ... skipped' not in passwords,
            '改密回归失败')
    for cls in ('Delivery', 'StaffPasswords'):
        for engine in ('postgres', 'sqlite'):
            case = f'(test_password_delivery_policy.{cls}.test_{engine}) ...'
            h.check(passwords.count(case) == 1, '缺少或重复改密专项 ' + case)


def validate_python(logs):
    lines = logs.rstrip().splitlines()
    # test_cli_policy simulates SES failure. Only its exact zero-scan
    # diagnostic is permitted, never a unittest failure or a nonzero count.
    failures = re.findall(r'(?m)^FAILED\b.*$', logs)
    h.check(not failures or (failures == ['FAILED 0'] and
            '(test_cli_policy.Maintenance.test_mail_maintenance_no_delivery) ... ok' in logs),
            'Python 失败标记异常')
    skips = sorted(x.split(' ... skipped ')[1] for x in lines if ' ... skipped ' in x)
    expected = ['PostgreSQL snapshot only', 'requires PostgreSQL']
    if len(skips) == 3:
        expected.append('checkout test requires git')
    h.check(
        skips == sorted(map(repr, expected))
        and not re.search(r'(?m)^(?:FAIL|ERROR): |^test\w+ .* \.\.\. (?:FAIL|ERROR)$', logs)
        and '(test_payroll_policy.FixedBonus.test_country_locked_commissions_and_legacy_reads) ... ok' in logs
        and lines[-1] == f'OK (skipped={len(expected)})'
        and re.findall(r'(?m)^Ran (\d+) tests ', logs) == ['216'],
        'Python 回归或跳过项异常',
    )
    return expected


def validate_logs(logs, browser, passwords):
    lines = logs.rstrip().splitlines()
    h.check(
        all(lines.count(x) == 1 for x in ('# tests 39', '# pass 39', '# fail 0', '# skipped 0'))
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
    expected = validate_python(logs)
    for case in (
        'MobileValidation.test_country_formats',
        'IdentityAndEmployeeNumbers.test_identity',
        'IdentityAndEmployeeNumbers.test_employee_numbers',
    ):
        h.check(logs.count(f'(test_staff_policy.{case}) ... ok') == 1, '员工归整回归缺失 ' + case)
    for mod in (
        'test_staff_policy.Staff',
        'test_staff_policy.Handovers',
        'test_staff_onboarding_policy.StaffV4Upgrade',
        'test_work_watch.ThreeMinuteSource',
        'test_staff_onboarding_policy.Onboarding',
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
    validate_passwords(passwords)
    h.check(browser.rstrip().endswith('\nOK') and re.findall(r'(?m)^Ran (\d+) tests ', browser) == ['18']
            and ' ... skipped ' not in browser, 'Chromium')
    for mod in (
        'test_cases_browser',
        'test_sms_browser',
        'test_work_watch_browser',
        'test_group_lead_browser',
        'test_staff_onboarding_browser',
        'test_voice_pages_browser',
        'test_user_filters',
        'test_language_regression',
    ):
        h.check('(' + mod + '.' in browser, '缺少 ' + mod)
    for case in (
        'test_payroll_browser.PayrollBrowser.test_payroll',
        'test_cases_browser.CasesBrowser.test_import',
        'test_work_watch_browser.WatchBrowser.test_shift_and_warning',
        'test_staff_onboarding_browser.ReviewBrowser.test_intake',
        'test_voice_pages_browser.VoicePages.test_lazy_routes_keep_ve_time',
    ):
        h.check(browser.count('(' + case + ') ...') == 1, 'Chromium 缺少或重复 ' + case)
    h.print('JS 39，Python 216（预期跳过', len(expected), '），改密专项 4，Chromium 18 通过')

    return dict(
        js=39,
        python_total=216,
        python_passed=216 - len(expected),
        python_skips=expected,
        passwords=4,
        chromium=18,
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
    dump = t.D / 'before.dump'
    t.check_private(dump, 0o600)
    digest = h.run('sha256sum', dump, timeout=300).split()[0]
    h.check(dump.stat().st_size and (t.D / 'before.dump.sha256').read_bytes().startswith(digest + b'  '),
            '留存备份摘要不符')
    counts = validate_logs(
        *((t.D / name).read_text() for name in ('tests.log', 'browser.log', 'passwords.log'))
    )
    verify_image()
    syntax = (t.D / 'syntax.log').read_text().splitlines()
    h.check(syntax == syntax_files(), 'JS 语法校验清单不符')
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


def seal(payload, key, *, create=False):
    # Separate root-only local trust anchor, outside the evidence bundle.
    if create and not os.path.lexists(key):
        with key.open('xb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(secrets.token_bytes(32))
            f.flush()
            os.fsync(f.fileno())
    t.check_private(key, 0o600)
    secret = key.read_bytes()
    h.check(len(secret) == 32, '证据密钥异常')
    return hmac.digest(secret, json.dumps(payload, sort_keys=True).encode(), 'sha256').hex()


def sign(payload, path):
    return dict(payload, signature=seal(payload, BACKUP / ('.'+path.stem+'.key'), create=True))


def read_signed(path):
    t.check_private(path, 0o600)
    data = json.loads(path.read_bytes())
    h.check(isinstance(data, dict), '证据格式异常')
    signature = data.pop('signature', '')
    h.check(isinstance(signature,str) and re.fullmatch('[0-9a-f]{64}',signature)
            and hmac.compare_digest(signature,seal(data, BACKUP / ('.'+path.stem+'.key'))), '证据签名无效')
    return data


def evidence(config, mx):
    saved = read_signed(RECEIPT)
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
        type(saved.get('EVIDENCE_OK')) is int and saved['EVIDENCE_OK'] == 1
        and saved.get('target') == TARGET
        and saved.get('base') == BASE
        and saved.get('rollback') == OLD,
        '阶段 0 版本不符',
    )
    # Recompute all fields, including test/backup checks and image verification.
    # Never rewrite the signed-off receipt or trust its script field generically.
    expected = receipt(config, mx)
    h.check(saved == expected, '证据或受保护文件变化')
    h.print('EVIDENCE_OK=1', TARGET, t.NEW, t.D)


def prepare():
    original = t.config()
    mx = mx_digest(offline=True)
    # No live SQL or HTTP in phase zero. Check the runtime via container metadata.
    h.healthy({'CANDIDATE_IMAGE': OLD}, t.ST)
    for image in ('postgres:16-alpine', 'node:22-alpine', QA):
        h.run('docker', 'image', 'inspect', image)
    t.D = Path(tempfile.mkdtemp(dir=BACKUP, prefix=PREFIX))
    h.print('隔离记录目录', t.D)
    h.mark('校验 24h 备份')
    keep_backup(t.D)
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
        *syntax_files(),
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
            '-Bu',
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
    bind_old()
    h.check(t.config() == original, '构建期间配置变化')
    h.healthy({'CANDIDATE_IMAGE': OLD}, t.ST)
    h.check(mx_digest(offline=True) == mx, 'MX 凭据变化')
    h.mark('签发候选证据')
    h.atomic(RECEIPT, json.dumps(sign(receipt(original, mx), RECEIPT), sort_keys=True).encode())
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
        h.wait_for(panel)
        h.check(t.guarded_snapshot() == frozen and config() == original, '启动后台前摘要或配置异常')
        h.window(600)
        h.mark('隔离启动后台、三容器与静态文件验收')
        h.system('start', *h.SERVICES)
        ready()
        isolated(NEW, mx, T)
        h.check(h.git('rev-parse', 'HEAD').strip() == T.encode(), '开放前版本变化')
        h.git('diff', '--quiet', T, '--', '.', ':!ses_feedback.py')
        h.check(t.guarded_snapshot() == frozen and config() == original, '开放前摘要或配置异常')
        h.window(600)
        h.check(panel(), '隔离 HTTPS 验收失败')
        h.mark('开放公网入口')
        h.run(*h.DC, *h.UP, 'nginx')
        h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and panel())
        timing.ready()
        h.nginx()
        h.run('docker', 'exec', h.NG, 'nginx', '-s', 'reload')
        h.wait_for(panel)
        h.system('start', h.TIMER)
        h.mark('目标版本及后台独占锁验收')
        health(NEW, mx)
        h.check(panel(), 'HTTPS 登录页异常')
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
            if stopped:
                h.system('start', *h.SERVICES)
                ready()
            if down:
                h.run(*local, *h.UP, 'nginx')
                h.wait_for(panel)
                isolated(OLD, mx, B)
                h.run(*h.DC, *h.UP, 'nginx')
                h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and panel())
                timing.ready()
        finally:
            h.system('start', h.TIMER)
        ready()
        health(OLD, mx)
        workspace()
        bind_old()
        h.verify(B, baseline)
        dbcheck()
        h.snapshot(False)
        h.print('原版本已恢复', B)
        h.mark('已回退，发布未通过')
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
        pane_id = os.environ.get('TMUX_PANE', '')
        h.check(re.fullmatch(r'%[0-9]+', pane_id), 'tmux 窗格异常')
        pane = h.run('tmux', 'display-message', '-p', '-t', pane_id, '#{pane_tty}').decode().strip()
        h.check(pane == os.ttyname(sys.stdin.fileno()), '请在当前 tmux 窗格手动执行')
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
        dbcheck()
        h.snapshot(False)
        return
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
    bind_old()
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
    if not (sys.flags.isolated and sys.dont_write_bytecode and getattr(sys.stdout, 'write_through', False)):
        sys.exit('请使用 python3 -IBu 运行')
    if os.geteuid() != 0:
        sys.exit('root required')
    if Path(__file__).resolve().is_relative_to(ROOT.resolve()):
        sys.exit('请在生产工作树外运行')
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
