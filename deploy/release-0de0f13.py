"""Manual staff v5 -> v6 and payroll v2 -> v3. Run outside the checkout with python3 -IBu."""

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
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

BASE = 'faee55ef11ddc549b613a0204e3eb5147510dff8'
PREVIOUS_RELEASE = '0a472a0b2b28a40d5ab414698b092438778d43dd'
TARGET = '0de0f13e7ce1ad82ba45dec2212d8020c57df267'
PAYROLL_TARGET = 'a1e0073dbe1497d64a7f1e739b561dc2ea6e0c12'
BASE_SCRIPT = '1f80efa556d245a245574c0ee91855cec4a4b6816a461bb1dd343231e59d19e6'
PAYROLL_PIN = '509ee3484cc93ec95d75364ffc3f2da09807c4a3def713e522d959a4a68b63ea'
STAFF_PIN = '9e66859d8f2fca50eb60f9643c7b4deecae27d5aee992e3d62a6f387145b7215'
SQL_PINS = {
    'staff': STAFF_PIN,
    'cases': '53e8bec3fbd4f33ab670dcf11224e67bf9b4c2209958ad14a74025b86128bf45',
    'payroll': PAYROLL_PIN,
}
NG_TEMPLATE = 'nginx/templates/default.conf.template'
NG_PIN = 'f33a56486c6e0436c06609eb77cbde6ba8bd01000508b8898c2ce3693776bd57'
PAYROLL_RELEASE = 'fa41c790f0e594e19b68a2d2c2349fbf3120c8f3'
STAFF_TARGET = '9aeea7d318cd1d5631d5b343685d50704d111ea9'
CHAIN = (
    (PREVIOUS_RELEASE, (
        'A\tdeploy/release-faee55e.py',
        'A\ttests/test_release_faee55e.py',
    )),
    (PAYROLL_TARGET, (
        'M\tAGENTS.md',
        'M\tDATA_SPEC.md',
        'M\tMODULES.md',
        'M\tdeploy/check-db-modules.sh',
        'M\tdeploy/install-payroll.sql',
        'M\tdeploy/verify-release.sh',
        'M\tpayroll/calc.py',
        'M\tpayroll/reports.py',
        'M\tpayroll/routes.py',
        'M\tpayroll/schema.py',
        'M\tstatic/js/labels.js',
        'M\tstatic/js/pages/payroll.js',
        'M\ttests/test_payroll.js',
        'M\ttests/test_payroll_browser.py',
        'M\ttests/test_payroll_policy.py',
    )),
    (PAYROLL_RELEASE, (
        'A\tdeploy/release-a1e0073.py',
        'A\ttests/test_release_a1e0073.py',
    )),
    (STAFF_TARGET, (
        'M\tAGENTS.md',
        'M\tDATA_SPEC.md',
        'M\tauth/routes.py',
        'M\tcases/schema.py',
        'M\tdeploy/check-db-modules.sh',
        'M\tdeploy/install-cases.sql',
        'M\tdeploy/install-payroll.sql',
        'M\tdeploy/install-staff.sql',
        'M\tdeploy/verify-release.sh',
        'M\tpayroll/schema.py',
        'M\tstaff/attachments.py',
        'M\tstaff/capture.py',
        'A\tstaff/changes.py',
        'M\tstaff/portal.py',
        'A\tstaff/profile.py',
        'M\tstaff/retention.py',
        'M\tstaff/schema.py',
        'M\tstatic/css/staff.css',
        'M\tstatic/js/labels.js',
        'M\tstatic/js/staff/preview.js',
        'M\tstatic/js/staff/roster.js',
        'M\ttests/test_module_boundaries.py',
        'M\ttests/test_staff_onboarding_browser.py',
        'M\ttests/test_staff_onboarding_policy.py',
    )),
    (TARGET, (
        'M\tstaff/portal.py',
        'M\tstatic/js/staff/preview.js',
        'M\tstatic/js/staff/roster.js',
        'M\ttests/test_staff_onboarding_browser.py',
        'M\ttests/test_staff_onboarding_policy.py',
    )),
)
STATIC = ('static/css/staff.css', 'static/js/labels.js', 'static/js/pages/payroll.js',
          'static/js/staff/preview.js', 'static/js/staff/roster.js')
PYTHON_FILES = tuple(sorted({entry.split('\t')[1] for _, entries in CHAIN
                             for entry in entries if entry.endswith('.py')}))
MIGRATIONS = ('staff', 'payroll')
TEMPLATES = ('templates/capture.html', 'templates/index.html')
# Keep the obsolete tools absent from the inherited image.
RETIRED = (
    'deploy/release-e3d31e1.py', 'tests/test_release_e3d31e1.py',
    'deploy/release-18c3061.py', 'tests/test_release_18c3061.py',
)
OLD = None  # Bound once per run to the verified production receipt and running trio.
ROOT = Path('/opt/sms-platform')
BACKUP = ROOT.parent / 'sms-platform-backup'
PREFIX = 'staff-v6-payroll-v3-0de0f13-'
RECEIPT = BACKUP / 'staff-v6-payroll-v3-0de0f13.json'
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


def validate_scope(guard):
    def paths(*filters):
        return set(h.git('diff', '--name-only', '--no-renames', BASE, TARGET, '--', *filters).decode().splitlines())

    start = BASE
    for end, expected in CHAIN:
        h.check(h.git('rev-list', '--parents', '-1', end).split() == [end.encode(), start.encode()],
                '发布提交链不符 ' + end[:7])
        changes = h.git('diff', '--name-status', '--no-renames', start, end).decode().splitlines()
        h.check(sorted(changes) == sorted(expected), '完整发布清单不符 ' + end[:7])
        start = end
    h.check(start == TARGET, '发布链终点异常')
    h.check(h.sha(h.ref(PREVIOUS_RELEASE, 'deploy/release-faee55e.py')) == BASE_SCRIPT, '基线脚本摘要不符')
    h.check(paths(':(icase)*.sql') == {f'deploy/install-{m}.sql' for m in SQL_PINS}, '非预期 SQL 差异')
    for module, pin in SQL_PINS.items():
        h.check(h.sha(installer(module)) == pin, module + ' SQL 摘要异常')
    h.check(not paths('nginx/') and h.sha(h.ref(TARGET, NG_TEMPLATE)) == NG_PIN,
            'Nginx 模板差异或摘要异常')
    h.check(paths(':(glob)**/*.py') == set(PYTHON_FILES), 'Python 文件清单不符')
    h.check(paths('static/') == set(STATIC), '静态资源清单不符')
    h.check(not paths('templates/'), '模板清单不符')
    h.git('diff', '--quiet', BASE, TARGET, '--', 'Dockerfile', 'docker-compose.yml', 'requirements.txt',
          'ses_feedback.py', '.dockerignore', 'deploy/*.Dockerfile', 'deploy/staff-guard.py')
    h.check(h.ref(BASE, 'deploy/staff-guard.py') == guard, '基线维护策略不同')
    deleted = h.git('diff', '--name-only', '--no-renames', '--diff-filter=D', BASE, TARGET)
    h.check(not deleted, '非预期删除文件')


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


def dbcheck(upgraded=False):
    out = h.run('bash', 'deploy/check-db-modules.sh').decode().splitlines()
    check_output(out, upgraded)
    h.check(
        h.sql("SELECT count(*)<current_setting('max_connections')::int*0.8 FROM pg_stat_activity;") == b't\n',
        '数据库连接余量不足',
    )
    h.print('check-db-modules.sh 通过')


def check_output(out, upgraded):
    for token in (
        '邮箱全部暂停 True',
        '无效索引数 0',
        f'工资逐日明细账 v{3 if upgraded else 2} 字段、外键、索引与最小权限检查通过',
        '分案与回款 v2 权限、规则冻结及去重索引检查通过',
        f'档案 v{6 if upgraded else 5} 全部字段、权限及索引契约通过',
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
    return 'sms-local:' + PREFIX + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'


def javascript():
    files = h.git('ls-tree', '-r', '--name-only', TARGET).decode().splitlines()
    return sorted(p for p in files if p.endswith('.js'))


def bind_old():
    global OLD
    path = BACKUP / 'code-faee55e.json'
    old = read_signed(path)
    image = old.get('image', '')
    h.check(
        type(old.get('EVIDENCE_OK')) is int and old['EVIDENCE_OK'] == 1
        and old.get('target') == BASE and old.get('script') == BASE_SCRIPT
        and isinstance(image, str)
        and re.fullmatch('sha256:[0-9a-f]{64}', image),
        '旧版本证据异常',
    )
    items = h.inspect(*h.FOUR[:3])
    h.check(
        len(items) == 3 and all(x['State']['Running'] and not x['State']['OOMKilled']
                               and not x['RestartCount'] and x['Image'] == image for x in items),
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
        and re.findall(r'(?m)^Ran (\d+) tests ', logs) == ['222'],
        'Python 回归或跳过项异常',
    )
    return expected


def validate_logs(logs, browser, passwords):
    lines = logs.rstrip().splitlines()
    h.check(
        all(lines.count(x) == 1 for x in ('# tests 47', '# pass 47', '# fail 0', '# skipped 0'))
        and 'monthly denominator and protected salary survive employee filters and empty groups' in logs
        and 'clearing a suggestion survives probes and drafts, selecting it again restores it' in logs
        and 'only missing columns of this import scope require override and a notice' in logs
        and 'stage catalog orders each client and deduplicates active team codes' in logs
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
        'test_staff_onboarding_policy.StaffV5Upgrade',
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
        'test_payroll_policy.LeadPay',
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
        'test_staff_attachments_policy.CaptureRetention',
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
    h.print('JS 47，Python 222（预期跳过', len(expected), '），改密专项 4，Chromium 18 通过')

    return dict(
        js=47,
        python_total=222,
        python_passed=222 - len(expected),
        python_skips=expected,
        passwords=4,
        chromium=18,
    )


def check_rehearsal():
    dump = t.D / 'before.dump'
    t.check_private(dump, 0o600)
    digest = h.run('sha256sum', dump, timeout=300).split()[0].decode()
    record = json.loads((t.D / 'rehearsal.json').read_bytes())
    h.check(0 <= time.time() - dump.stat().st_mtime <= 86400, '演练备份过期')
    h.check(
        record['image'] == t.NEW
        and type(record['semimonthly']) is int and record['semimonthly'] >= 0
        and record['versions'] == dict(staff=6, cases=2, payroll=3)
        and record['baseline'] == dict(staff=5, cases=2, payroll=2)
        and re.fullmatch(r'[0-9a-f]{64}', record['mail_billing'])
        and record['dump'] == digest == (t.D / 'before.dump.sha256').read_text().split()[0]
        and record['migration'] == [STAFF_PIN, PAYROLL_PIN] * 2
        and re.fullmatch('16[0-9]{4}', record['pg'])
        and re.fullmatch('[0-9a-f]{64}', record['history']),
        '迁移演练、备份或镜像证据不符',
    )
    return record


def receipt(config, mx):
    logs = {}
    for name in (
        'before.dump.sha256',
        'rehearsal.json',
        'modules.log',
        'tests.log',
        'browser.log',
        'manifest.sha256',
        'passwords.log',
        'build.log',
        'syntax.log',
        'python-syntax.log',
    ):
        t.check_private(t.D / name, 0o600)
        logs[name] = h.sha((t.D / name).read_bytes())
    rehearsal = check_rehearsal()
    check_output((t.D / 'modules.log').read_text().splitlines(), True)
    counts = validate_logs(
        *((t.D / name).read_text() for name in ('tests.log', 'browser.log', 'passwords.log'))
    )
    verify_image()
    syntax = (t.D / 'syntax.log').read_text().splitlines()
    syntax += (t.D / 'python-syntax.log').read_text().splitlines()
    h.check(syntax == [*javascript(), *PYTHON_FILES], 'JS 语法校验清单不符')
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
        sql=SQL_PINS,
        static={path: h.sha(h.ref(TARGET, path)) for path in STATIC},
        rehearsal=rehearsal,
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
    h.check(not os.path.lexists(t.D / 'switch-used'), '已使用的切服证据，禁止重放')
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
    capacity()
    original = t.config()
    mx = mx_digest(offline=True)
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
        *javascript(),
    )
    # Compile in memory in the exact candidate image, without imports or bytecode writes.
    logged(
        'python-syntax.log', 'docker', 'run', '--rm', '--pull=never', '--network', 'none',
        '--read-only', '-w', '/app', '--entrypoint', 'python3', t.NEW, '-IB', '-c',
        'import sys\nfor p in sys.argv[1:]:\n compile(open(p,"rb").read(),p,"exec")\n print(p)',
        *PYTHON_FILES,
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
    try:
        restore_and_verify(t.D, digest)
    except subprocess.CalledProcessError as exc:
        state = re.search(rb'(?m)^(?:ERROR|FATAL|PANIC): +([A-Z0-9]{5}):', exc.stderr or b'')
        h.print('隔离恢复或迁移失败', h.phase, 'SQLSTATE', state[1].decode() if state else 'unknown')
        raise
    workspace()
    bind_old()
    h.check(t.config() == original, '构建期间配置变化')
    h.healthy({'CANDIDATE_IMAGE': OLD}, t.ST)
    h.check(mx_digest(offline=True) == mx, 'MX 凭据变化')
    h.mark('签发候选证据')
    payload = sign(receipt(original, mx), RECEIPT)
    h.atomic(RECEIPT, json.dumps(payload, sort_keys=True).encode())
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
    # Inspect the volume from the host without exec or SQL against the live DB.
    db = h.inspect('sms-platform-db')[0]
    volumes = [Path(v['Source']) for v in db['Mounts'] if v['Destination'] == '/var/lib/postgresql/data']
    h.check(len(volumes) == 1, 'PG 数据卷异常')
    capacity(volumes[0])
    image = db['Image']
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
        if role == 'sms_runtime' or data.startswith(b'BEGIN ISOLATION LEVEL'):
            data = b'SET default_transaction_read_only=on;\n' + data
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
        h.mark('断网副本 check-db-modules.sh')
        offline_modules(cid, out)
        h.mark('保存副本演练证据')
        h.atomic(
            out / 'rehearsal.json',
            json.dumps(
                dict(
                    image=t.NEW,
                    dump=digest,
                    pg=version.decode(),
                    versions=dict(staff=6, cases=2, payroll=3),
                    migration=[STAFF_PIN, PAYROLL_PIN] * 2,
                    history=before,
                    baseline=dict(staff=5, cases=2, payroll=2),
                    mail_billing=h.sha(mail_snapshot(query)),
                    semimonthly=semimonthly(query),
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


def capacity(volume=None):
    # Only the host filesystem is read during rehearsal.
    if volume is None:
        volume = next(Path(v['Source']) for v in h.inspect('sms-platform-db')[0]['Mounts']
                      if v['Destination'] == '/var/lib/postgresql/data')
    dirs = list((volume / 'base').glob('[0-9]*'))
    h.check(dirs, 'PG 数据目录异常')
    size = max(int(line.split()[0]) for line in h.run('du', '-sk', *dirs).splitlines()) * 1024
    free = min(shutil.disk_usage(volume).free, shutil.disk_usage(BACKUP).free)
    h.check(size > 0 and free > 4 * size + 2**30, '恢复演练或数据库副本空间不足')


def frozen_oid(name):
    h.check(re.fullmatch('staff_v5_payroll_v2_[0-9a-f]{12}', name), '副本名称异常')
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
    h.check(clone['source'].isdigit() and clone['oid'].isdigit() and clone['source'] != clone['oid'],
            '副本 OID 异常')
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
    failed = name.replace('staff_v5_payroll_v2_', 'staff_v6_payroll_v3_failed_')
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
    h.check(h.sql(f"SELECT oid FROM pg_database WHERE datname='{failed}' AND NOT datallowconn;",
                  db='postgres').strip().decode() == clone['source'], '失败库禁连或身份异常')
    h.check(h.dbmeta(h.LIVE) == clone['meta'] and live_oid() == clone['oid'], '恢复库身份或权限异常')
    h.print('已恢复停写点数据库，保留禁连失败库供人工核对新增写入', failed)


RUNTIME = b"""
DO $runtime$
BEGIN
 IF current_user <> 'sms_runtime' OR current_setting('transaction_read_only') <> 'on'
    OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname='sms_runtime' AND rolcanlogin
       AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
    OR has_database_privilege('sms_runtime',current_database(),'CREATE')
    OR has_schema_privilege('sms_runtime','public','CREATE')
    OR EXISTS (SELECT FROM pg_index WHERE NOT indisvalid OR NOT indisready)
    OR has_table_privilege('sms_runtime','users','DELETE,TRUNCATE')
 THEN RAISE EXCEPTION 'Invalid runtime or indexes'; END IF;
END $runtime$;
"""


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
        AND to_regclass('payroll_daily_items') IS NULL FROM module_migrations;""", 'sms_runtime')
    h.check(versions.strip() == (b'6|2|3|t' if upgraded else b'5|2|2|t'), '模块版本异常或旧 payroll 表残留')
    if not upgraded:
        h.check(query(b'''SELECT to_regclass('public.payroll_lead_daily_marks') IS NULL
            AND to_regclass('public.staff_profile_corrections') IS NULL
            AND to_regclass('public.staff_change_attachments') IS NULL
            AND NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='public.staff_profile_change_requests'::regclass
              AND attname IN ('correction_id','identity_hash','identity_ciphertext','previous_meta_json','request_kind')
              AND NOT attisdropped)
            AND NOT EXISTS (
            SELECT FROM pg_attribute WHERE attrelid='public.payroll_lead_configs'::regclass
            AND attname='pay_mode' AND NOT attisdropped);''', 'sms_runtime').strip() == b't', '基线存在意外 v6/v3 结构')


def offline_modules(cid, out):
    # Run the exact target checker with its production checkout/compose launcher
    # replaced by a disposable network namespace and synthetic key pair.
    script = h.ref(TARGET, 'deploy/check-db-modules.sh')
    launcher = b'cd /opt/sms-platform\ngit rev-parse --short HEAD\ndocker compose exec -T app '
    h.check(script.count(launcher) == 1 and re.fullmatch('[0-9a-f]{64}', cid), '隔离核查入口异常')
    command = b"""docker run --rm --pull=never -i --read-only --network "container:$1" \
        -e DATABASE_URL=postgresql://sms_runtime@127.0.0.1:5432/sms_platform \
        -e STAFF_DOCUMENT_KEY="$2" -e EXTENSION_KEY="$3" "$4" """
    data = replica_command(['bash', '-s', '--', cid, secrets.token_hex(32), secrets.token_hex(32), t.NEW],
                           data=script.replace(launcher, command))
    check_output(data.decode().splitlines(), True)
    h.atomic(out / 'modules.log', data)


def mail_snapshot(query):
    snapshot = query(b'\\set quiet false\n' + h.ref(TARGET, 'deploy/staff-snapshot.sql'), 'sms_runtime')
    h.check(re.fullmatch(rb'[0-9]+[|][0-9]+[|]0[|](?:[0-9]+[|]){3}[0-9]+\n[0-9a-f]{32}\n', snapshot),
            '邮件与授权计费摘要异常')
    return snapshot


def history(query):
    # Audit logs may be INSERT-only for runtime. Do not skip them or grant access.
    catalog = query(b"""SELECT relname,has_table_privilege(current_user,oid,'SELECT')
        FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r'
        AND relname NOT IN ('payroll_lead_daily_marks','staff_change_attachments','staff_profile_corrections')
        ORDER BY relname COLLATE "C";""", 'sms_runtime').decode().splitlines()
    tables = {}
    for line in catalog:
        h.check(re.fullmatch('[a-zA-Z_][a-zA-Z0-9_]*[|][tf]', line), '表名或权限异常')
        tables[line[:-2]] = 'sms_runtime' if line.endswith('|t') else 'sms_user'
    h.check({'users','payroll_lead_configs','staff_capture_tokens','module_migrations','staff_profiles',
             'staff_bindings','payroll_daily_rates','staff_handover_log','staff_profile_change_requests',
             'case_assignments','email_records','sms_records'} <= set(tables), '历史表缺失')
    h.check(all(tables[k] == 'sms_runtime' for k in ('staff_profile_change_requests','payroll_lead_configs')),
            '原表读取权限异常')
    projection = {
        'staff_profile_change_requests': 'ROW(id,profile_id,team_id,requested_by,status,changes_json,previous_json,'
            'note,reviewed_by,review_note,created_at,reviewed_at,photo_object_key,photo_mime,photo_size_bytes,'
            'photo_sha256,photo_captured_at)',
        'payroll_lead_configs': 'ROW(team_id,lead_id,country,cycle_type,effective_from,'
            'daily_points_target_hundredths,period_base_micros,updated_by,updated_at)',
    }
    result = []
    for role in ('sms_runtime', 'sms_user'):
        group = [table for table in tables if tables[table] == role]
        if not group:
            continue
        statements = ["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL TIME ZONE 'UTC';"]
        for table in group:
            where = (" WHERE NOT ((module='payroll' AND version=3) OR (module='staff' AND version=6))"
                     if table == 'module_migrations' else '')
            row = projection.get(table, 'r')
            statements.append(f"""SELECT count(*),encode(sha256(coalesce(string_agg(d,''::bytea ORDER BY d),
                ''::bytea)),'hex') FROM (SELECT sha256(record_send({row})) d FROM public."{table}" r{where}) hashes;""")
        rows = query(('\n'.join(statements) + '\nROLLBACK;').encode(), role).splitlines()
        h.check(len(rows) == len(group) and all(re.fullmatch(rb'[0-9]+[|][0-9a-f]{64}', x) for x in rows),
                '历史摘要异常')
        result.extend(f'{role}|{name}|'.encode() + row for name, row in zip(group, rows))
    return b'\n'.join(result) + b'\n' + mail_snapshot(query)


def semimonthly(query):
    count = query(b"SELECT count(*) FROM payroll_lead_configs WHERE cycle_type='semimonthly';", 'sms_runtime').strip()
    h.check(count.isdigit(), '半月配置计数异常')
    return int(count)


def migrate(query, out, *, rehearsal, baseline=None):
    contracts(query, False)
    before = history(query) if rehearsal else baseline
    h.check(bool(before), '缺少停写点历史摘要')
    count = semimonthly(query)
    h.print('既有 semimonthly 组长配置数（上线后核对月薪基数）', count)
    stamp = None
    for attempt in range(2 if rehearsal else 1):
        for module in MIGRATIONS:
            h.mark(f'所有者执行 install-{module}.sql 第 {attempt + 1} 次')
            data = installer(module)
            h.check(h.sha(data) == SQL_PINS[module], '迁移摘要异常')
            query(data)
        contracts(query, True)
        added = query(b"""SELECT (SELECT count(*) FROM payroll_lead_daily_marks) +
            (SELECT count(*) FROM payroll_lead_configs WHERE pay_mode IS DISTINCT FROM 'points') +
            (SELECT count(*) FROM public.staff_profile_corrections) +
            (SELECT count(*) FROM public.staff_change_attachments) +
            (SELECT count(*) FROM public.staff_profile_change_requests
             WHERE request_kind IS DISTINCT FROM 'self_change' OR previous_meta_json IS DISTINCT FROM '{}'
                OR correction_id IS NOT NULL OR identity_ciphertext IS NOT NULL OR identity_hash IS NOT NULL);""",
                      'sms_runtime')
        h.check(added.strip() == b'0', '新增表非空或旧行默认值异常')
        current = query(b"""SELECT module,version,applied_at FROM module_migrations
            WHERE (module,version) IN (('staff',6),('payroll',3)) ORDER BY module;""", 'sms_runtime')
        h.check(re.fullmatch(rb'payroll[|]3[|][^\n]+\nstaff[|]6[|][^\n]+\n?', current)
                and stamp in (None, current), 'v6/v3 迁移登记异常')
        stamp = current
        h.check(semimonthly(query) == count, '半月配置数变化')
        h.mark('历史、邮件与授权计费摘要复核')
        h.check(history(query) == before, '迁移导致历史数据变化')
    return h.sha(before)


def live(data, role='sms_user'):
    return h.sql(data, role=role)


def owner(data, role='sms_user'):
    # Only these two immutable blobs can run with writes enabled.
    if role == 'sms_user' and isinstance(data, bytes) and any(
        h.sha(data) == SQL_PINS[m] and data == installer(m) for m in MIGRATIONS
    ):
        return h.sql(data, write=True)
    return live(data, role)


def verify_target():
    for path in (*PYTHON_FILES, *TEMPLATES, *STATIC, *(f'deploy/install-{m}.sql' for m in SQL_PINS)):
        digest = h.sha(h.ref(TARGET, path))
        h.check(h.sha(Path(path).read_bytes()) == digest, '目标工作树不符')
        h.check(
            h.run('docker', 'exec', h.APP, 'sha256sum', '/app/' + path).split()[0].decode() == digest,
            '目标镜像文件不符',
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


def isolated(image, mx, revision):
    # The timer and public listener must still be off here; t.health requires both on.
    h.active(*h.SERVICES)
    items = h.inspect(*h.FOUR[:3], h.NG)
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
    for name in (*h.FOUR[:3], h.NG, 'sms-platform-db'):
        h.check(not h.run('docker', 'port', name), '隔离阶段端口暴露')
    contracts(live, revision == TARGET)
    dbcheck(revision == TARGET)
    verify_https(revision)


def check_rendered(conf, revision, domain):
    # Compare the actual server block loaded by nginx, including the baseline on rollback.
    h.check(revision in (BASE, TARGET) and re.fullmatch(r'[a-zA-Z0-9.-]+', domain), 'Nginx 域名异常')
    template = h.ref(revision, NG_TEMPLATE).decode()
    expected = template.replace('${DOMAIN}', domain).replace('$DOMAIN', domain)
    marker = '# configuration file /etc/nginx/conf.d/default.conf:\n'
    h.check(conf.count(marker) == 1 and
            conf.split(marker)[1].split('\n# configuration file ')[0].strip() == expected.strip(),
            'Nginx 实际渲染与版本不符')
    blocks = re.findall(r'(?m)^\s*location\s+\^~\s+/api/staff/capture/\s*\{([^{}]*)\}', conf)
    required = {'client_max_body_size 2112k;', 'client_body_buffer_size 2112k;', 'access_log off;'}
    h.check(len(blocks) == 1 and required <= {x.strip() for x in blocks[0].splitlines()},
            '核验照上传上限、缓冲或日志保护异常')
    h.check('~*^[^:]+:/(api/staff/)?capture/ 0;' in {line.strip() for line in conf.splitlines()},
            '核验照日志过滤异常')


def verify_https(revision):
    h.check(h.sha(Path(NG_TEMPLATE).read_bytes()) == NG_PIN, '本地 Nginx 模板变化')
    h.nginx()
    domain = h.run('docker', 'exec', h.NG, 'printenv', 'DOMAIN').decode().strip()
    check_rendered(h.run('docker', 'exec', h.NG, 'nginx', '-T').decode(), revision, domain)
    h.check(panel(), 'HTTPS /panel 异常')
    for url, mode in [('/panel', 'panel'), ('/empleado', 'employee')]:
        data = h.run('docker', 'exec', h.NG, 'curl', '--noproxy', '*', '-kfSs', '--max-time', '6',
                     '-w', '\n%{http_code}', 'https://127.0.0.1' + url)
        h.check(data.endswith(b'\n200') and b'js/app.js' in data and
                f'data-portal="{mode}"'.encode() in data, '登录入口隔离异常 ' + url)
    for path in STATIC:
        h.check(h.https('/' + path) == h.ref(revision, path), '静态文件不符 ' + path)
    h.print('HTTPS 静态资源、双登录入口及 capture 保护通过', revision[:7])


def isolate(image, mx, revision, proxy, nginx):
    # Use a disposable listener with the same mounts and no published ports.
    # Production nginx stays stopped, preserving its ID and port bindings.
    networks = h.inspect(h.APP)[0]['NetworkSettings']['Networks']
    h.check(len(networks) == 1 and not {'host', 'none', 'bridge'}.intersection(networks), '应用网络异常')
    original = h.NG
    h.run('docker', 'run', '--rm', '--pull=never', '-d', '--name', proxy,
          '--network', next(iter(networks)), '--volumes-from', original + ':ro',
          '-e', 'DOMAIN=' + nginx['environment']['DOMAIN'], '-e', 'NGINX_ENVSUBST_FILTER=^DOMAIN$',
          nginx['image'])
    try:
        h.NG = proxy
        h.wait_for(panel)
        isolated(image, mx, revision)
    finally:
        h.NG = original
        end_maintenance(proxy)


def maintenance(out, cfg, image, name):
    # Standalone TLS responder with no upstream, application mounts or access log.
    domain = cfg['environment']['DOMAIN']
    h.check(re.fullmatch('[A-Za-z0-9.-]+', domain) and '..' not in domain, '维护页域名无效')
    config = out / 'maintenance.conf'
    h.atomic(config, f"""events {{}}
http {{
    access_log off;
    server {{
        listen 80;
        listen 443 ssl;
        ssl_certificate /etc/letsencrypt/live/{domain}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{domain}/privkey.pem;
        add_header Retry-After 180 always;
        add_header Cache-Control no-store always;
        default_type text/html;
        return 503 '<!doctype html><meta charset="utf-8"><h1>Mantenimiento</h1>Intente nuevamente en unos minutos.';
    }}
}}
""".encode())
    h.run('docker', 'run', '--pull=never', '--rm', '-d', '--name', name,
          '-p', '80:80', '-p', '443:443', '-v', '/etc/letsencrypt:/etc/letsencrypt:ro',
          '-v', f'{config}:/maintenance.conf:ro', '--entrypoint', 'nginx', image,
          '-c', '/maintenance.conf', '-g', 'daemon off;')
    h.wait_for(lambda: h.run('docker','exec',name,'curl','--noproxy','*','-ksS','-o','/dev/null',
                             '-w','%{http_code}','https://127.0.0.1/panel') == b'503', 15)


def end_maintenance(name):
    if name in h.run('docker','ps','-a','--format','{{.Names}}').decode().splitlines():
        h.run('docker','stop','-t','5',name)


def public(timing, revision, nginx_id):
    h.check(h.inspect(h.NG)[0]['Id'] == nginx_id, 'Nginx 容器身份变化')
    h.run('docker', 'start', nginx_id)
    h.wait_for(lambda: h.run('docker', 'port', h.NG, '443/tcp').strip() and panel())
    timing.ready()
    verify_https(revision)


def ports():
    for name in (*h.FOUR[:3], 'sms-platform-db'):
        h.check(not h.run('docker', 'port', name), '非预期端口暴露')
    bindings = h.inspect(h.NG)[0]['HostConfig']['PortBindings']
    h.check(set(bindings) == {'80/tcp', '443/tcp'} and all(
        entries and all(e['HostPort'] == port.split('/')[0] for e in entries)
        for port, entries in bindings.items()),
            'Nginx 端口异常')


def switch(out, baseline, original, mx, online, timing):
    ports()
    nginx = h.inspect(h.NG)[0]
    cfg = json.loads(h.run(*h.DC, 'config', '--format', 'json'))['services']['nginx']
    nginx_image = nginx['Image']
    h.check(nginx_image == h.run('docker', 'image', 'inspect', '-f', '{{.Id}}', cfg['image']).decode().strip(),
            'Nginx 标签漂移')
    cfg = dict(cfg, image=nginx_image)
    name = 'staff_v5_payroll_v2_' + secrets.token_hex(6)
    page = 'maintenance-' + name
    proxy = 'probe-' + name
    clone = None
    down = False
    try:
        h.mark('暂停 Infinity 并复核门禁')
        t.pause()
        verify_image()
        h.check(gate(900) == online and t.config() == original, '停服前摘要变化')
        bind_old()
        h.mark('切换至维护页')
        down = True
        timing.stop()
        h.run(*h.DC, 'stop', '-t', '40', 'nginx')
        maintenance(out, cfg, nginx_image, page)
        h.mark('停止后台')
        h.system('stop', *h.SERVICES)
        h.check(
            not set(h.FOUR[1:3]).intersection(
                h.run('docker', 'ps', '--format', '{{.Names}}').decode().splitlines()
            ),
            '后台未停止',
        )
        h.check(gate(900) == online, '停后台后摘要变化')
        h.mark('停止 Web 并确认无数据库会话')
        h.run(*h.DC, 'stop', '-t', '40', 'app')
        h.wait_for(h.sessions, 30)
        frozen = gate(600)
        h.check(frozen == online and t.config() == original, '停写点配置变化')
        h.atomic(out / 'frozen.snapshot', frozen)
        h.mark('锁定停写点历史摘要')
        before = history(live)
        frozen_history = h.sha(before)
        h.atomic(out / 'history.sha256', frozen_history.encode())
        h.window(600)
        h.mark('创建禁连 staff v5 / payroll v2 副本')
        clone = freeze(name)
        h.print('迁移前禁连副本', name)
        h.atomic(
            out / 'clone.json', json.dumps(dict(name=name, oid=clone['oid'], source=clone['source'])).encode()
        )
        h.check(migrate(owner, out, rehearsal=False, baseline=before) == frozen_history, '停写点历史摘要变化')
        h.mark('快进并隔离验收')
        h.git('merge', '--ff-only', TARGET)
        h.permissions()
        since = str(int(time.time()))
        h.start_web(t.NEW)
        verify_target()
        verify_frozen(name, clone)
        h.git('diff', '--quiet', TARGET, '--', '.', ':!ses_feedback.py')
        h.check(h.git('rev-parse', 'HEAD').strip() == TARGET.encode() and t.config() == original
                and t.guarded_snapshot() == frozen, '开放前版本或摘要变化')
        h.check(h.sha(history(live)) == frozen_history, '开放前历史摘要变化')
        h.idle()
        h.window(300)
        h.atomic(out / 'writers-starting', (TARGET + '\n').encode())
        h.system('start', *h.SERVICES)
        t.ready()
        isolate(t.NEW, mx, TARGET, proxy, cfg)
        verify_frozen(name, clone)
        h.check(t.guarded_snapshot() == frozen and t.config() == original, '开放流量前摘要变化')
        h.mark('开放公网入口')
        end_maintenance(page)
        public(timing, TARGET, nginx['Id'])
        h.system('start', h.TIMER)
        ports()
        t.health(t.NEW, mx)
        h.verify(TARGET, baseline)
        verify_target()
        t.observe(out, since)
        t.health(t.NEW, mx)
        verify_https(TARGET)
        verify_frozen(name, clone)
        ports()
        h.check(h.git('rev-parse', 'HEAD').strip() == TARGET.encode()
                and h.snapshot(False) == frozen and t.config() == original, '开放后版本或摘要变化')
        h.print('发布通过', TARGET, '保留禁连副本', name)
    except BaseException:
        h.rollback = True
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        h.print('发布失败阶段', h.phase)
        h.mark('发布失败，停写恢复基线')
        if down:
            timing.stop()
            h.run(*h.DC, 'stop', '-t', '40', 'nginx')
            t.pause()
            h.system('stop', *h.SERVICES)
            h.run(*h.DC, 'stop', '-t', '40', 'app')
            end_maintenance(proxy)
            if clone is not None:
                # Each installer commits independently. Even a lost response or a
                # failure between commits must restore the exact pre-DDL clone.
                h.wait_for(h.sessions, 40)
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
            h.system('start', *h.SERVICES)
            t.ready()
            isolate(OLD, mx, BASE, proxy, cfg)
            end_maintenance(page)
            public(timing, BASE, nginx['Id'])
        h.system('start', h.TIMER)
        t.health(OLD, mx)
        h.verify(BASE, baseline)
        dbcheck()
        ports()
        bind_old()
        contracts(live, False)
        h.check(h.snapshot(False) == online, '恢复后邮件或授权计费摘要变化')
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
    if args.switch:
        h.check(os.environ.get('TMUX') and sys.stdin.isatty(), '请在 tmux 内手动执行')
        tty = os.ttyname(sys.stdin.fileno())
        h.check(tty.encode() in h.run('tmux', 'list-panes', '-a', '-F', '#{pane_tty}').splitlines(),
                '当前终端不属于 tmux')
        execution_policy(args, datetime.now(timezone.utc))
    if args.switch or args.prepare:
        t.deployment_locks()
    workspace()
    bind_old()
    if args.prepare:
        prepare()
        return
    original = t.config()
    mx = mx_digest()
    t.health(OLD, mx)
    h.snapshot(False)  # Read-only live mail guard, including --check-evidence.
    ports()
    verify_https(BASE)
    evidence(original, mx)
    if args.check_evidence or args.check_only:
        contracts(live, False)
        dbcheck()
        return
    h.window(1500)
    gate(900)
    contracts(live, False)
    dbcheck()
    out = Path(tempfile.mkdtemp(dir=t.D, prefix='release-'))
    h.print('记录目录', out)
    capacity()
    h.mark('停写前全量备份与隔离恢复验证')
    # backup-verified.sh acquires backup.lock itself. Reacquire nonblocking and
    # hold it through cutover; any competing automatic backup aborts this run.
    started = time.time_ns()
    h.run('bash', 'deploy/backup-verified.sh', timeout=1100)
    keep_backup(out, started)
    baseline = h.verify(BASE)
    t.health(OLD, mx)
    online = gate(900)
    consume_evidence(out)
    switch(out, baseline, original, mx, online, timing)


def consume_evidence(out):
    # One attempt per signed rehearsal, even if the attempt later rolls back.
    with (t.D / 'switch-used').open('xb') as marker:
        marker.write(out.name.encode())
        marker.flush()
        os.fsync(marker.fileno())
    fd = os.open(t.D, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def parse_args(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    for option in ('--prepare', '--check-evidence', '--switch'):
        mode.add_argument(option, action='store_true')
    mode.add_argument('--check-only', action='store_true', help='只读复验基线和阶段 0 证据')
    parser.add_argument('--allow-any-time', '--allow-outside-window', action='store_true', help='仅本次豁免固定维护窗口')
    parser.add_argument('--allow-active-staff', action='store_true', help='仅本次豁免员工会话和心跳')
    args = parser.parse_args(argv)
    if not args.switch and (args.allow_any_time or args.allow_active_staff):
        parser.error('豁免参数仅适用于 --switch')
    return args


def cli(argv):
    args = parse_args(argv)
    if not (sys.flags.isolated and sys.flags.dont_write_bytecode):
        sys.exit('请使用 python3 -IBu')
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
