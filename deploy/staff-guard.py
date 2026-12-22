"""Compare resolved Compose environments in memory. Never log secrets."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo
from datetime import datetime


def require(value, reason):
    if not value:
        raise SystemExit(reason)


def window(now):
    local = now.astimezone(ZoneInfo('America/Caracas'))
    for start, end in ((0, 7), (13, 14)):
        if start <= local.hour < end:
            return tuple(int(local.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())
                         for hour in (start, end))
    raise SystemExit('仅限委内瑞拉时间 00:00–07:00 或 13:00–14:00 维护窗口内启动及切换')


def read(*cmd):
    return json.loads(subprocess.check_output(cmd))


def staged(old, has_docs):
    matches = re.findall(rb'(?m)^\s*(?:export\s+)?STAFF_DOCUMENT_KEY\s*=([^\n]*)', old)
    require(len(matches) <= 1, '证件密钥配置重复')
    if matches and matches[0].strip():
        return old
    require(not has_docs, '已有证件但密钥缺失')
    require(not matches, '请复核空的 STAFF_DOCUMENT_KEY 配置')
    return old + b'\nSTAFF_DOCUMENT_KEY=' + secrets.token_hex(32).encode() + b'\n'


LOG = '/app/logs'
TEMPLATE = '/app/templates/index.html'
SES = '/run/secrets/ses-mx-credentials'


def mount_plan(config):
    plan = {}
    for mount in config['services']['app'].get('volumes', []):
        dest = mount['target']
        require(dest not in plan, '挂载目标重复')
        source = mount.get('source')
        if dest == LOG:
            require(mount['type']=='volume' and source=='app-logs'
                    and not mount.get('read_only'), '日志卷不符合要求')
            name = config['volumes'][source]['name']
            require(name == 'sms-platform_app-logs', '日志卷名称变化')
            plan[dest] = ('volume', name, True)
        else:
            require(dest in (TEMPLATE,SES) and mount['type']=='bind'
                    and mount.get('read_only') is True, '禁止未知或可写的绑定挂载')
            path = Path(source)
            require(path.is_absolute() and path.is_file() and not path.is_symlink()
                    and path.stat().st_size > 0, '只读挂载源文件异常')
            if dest == TEMPLATE:
                require(path == Path.cwd()/'templates/index.html', '模板来源不符')
            else:
                require(not path.resolve().is_relative_to(Path.cwd()), '凭据不得放在项目目录')
            plan[dest] = ('bind',source,False)
    require(LOG in plan, '缺少日志卷')
    return plan


def check_mounts(mounts, plan):
    require(len(mounts)==len(plan) and {m['Destination'] for m in mounts}==set(plan),
            '实际挂载与 Compose 不一致')
    for mount in mounts:
        dest = mount['Destination']
        typ,source,rw = plan[dest]
        key = 'Name' if typ=='volume' else 'Source'
        require(mount['Type']==typ and mount.get(key)==source and mount.get('RW') is rw,
                '挂载类型、来源或读写权限不符 '+dest)


def compare(live, expected, plan):
    for item in live:
        env = dict(v.split('=',1) for v in item['Config']['Env'])
        names = set(expected) | {k for k in env if k.startswith(('STAFF_', 'MAIL_', 'EMAIL_', 'SES_', 'AWS_'))}
        diff = sorted(k for k in names if (expected.get(k) or '') != (env.get(k) or ''))
        require(not diff, '配置差异 '+str(diff))
        require(item['State']['Running'] and not item['State']['OOMKilled'], '容器状态异常')
        check_mounts(item['Mounts'],plan)


def main(phase, root):
    if phase == 'window':
        return window(datetime.now(ZoneInfo('UTC')))
    d = Path(root)
    env = Path('.env')
    old = (d/'.env').read_bytes()
    candidate = d/'candidate.env'
    if phase in ('apply','restore'):
        a,b = old,candidate.read_bytes()
        if phase=='restore':
            a,b = b,a
        if env.read_bytes() != b:
            require(env.read_bytes()==a, '配置被外部修改，禁止覆盖')
            with tempfile.NamedTemporaryFile(dir='.',prefix='.env.rotate-',delete=False) as f:
                f.write(b)
                f.flush()
                os.fsync(f.fileno())
            os.replace(f.name,env)
        return
    pre = phase=='pre'
    require(env.read_bytes()==(old if pre else candidate.read_bytes()), '配置摘要变化')
    config = read('docker','compose','config','--format','json')
    app = config['services']['app']
    require(config['name']=='sms-platform' and app.get('image','sms-platform-app') in
            ('sms-platform-app','sms-platform-app:latest'), '非标准 Compose 镜像')
    expected = app['environment']
    require(expected['SMS_DB_MODE']=='runtime' and expected.get('SES_MX_FEEDBACK_TOPIC')
            and expected.get('SES_FEEDBACK_TOPICS') and expected.get('MAIL_REQUIRE_PERMISSION','').lower()
            in ('1','true','yes','on'), '运行模式或 SES 保护配置不完整')
    live = read('docker','inspect','sms-platform-app','sms-work-watch')
    plan = mount_plan(config)
    compare(live,expected,plan)
    baseline = d/'mounts.json'
    encoded = json.dumps(plan,sort_keys=True)
    if pre and not baseline.exists() and not candidate.exists():
        baseline.write_text(encoded)
    require(baseline.read_text()==encoded, '挂载配置较部署前变化')
    print('日志卷及只读挂载通过',sorted(plan))
    if pre and not candidate.exists():
        candidate.write_bytes(staged(old,(d/'existing-docs').exists()))
    for extra in ([],['-f','deploy/watch-limits.yml']):
        cfg = read('docker','compose','--project-directory',os.getcwd(),'--env-file',str(candidate),
                   '-f',str(d/'compose.yml'),'-f','docker-compose.override.yml',*extra,'config','--format','json')
        require(mount_plan(cfg)==plan,'候选容器挂载配置变化')
        target = cfg['services']['app']['environment']
        key = target.get('STAFF_DOCUMENT_KEY','')
        require(re.fullmatch('[0-9a-fA-F]{64}',key) and key.lower()!=target.get('EXTENSION_KEY','').lower(),
                '缺少独立证件密钥')
        require(target == {**expected,'STAFF_DOCUMENT_KEY':key},'除证件密钥外存在配置差异')
    print('Compose 与主应用、监控、邮件配置核对通过',phase)


if __name__=='__main__':
    os.umask(0o077)
    main(*sys.argv[1:])
