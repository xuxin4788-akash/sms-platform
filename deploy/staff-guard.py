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
from datetime import datetime, time


def require(value, reason):
    if not value:
        raise SystemExit(reason)


def window(now):
    local = now.astimezone(ZoneInfo('America/Caracas'))
    require(time(3) <= local.time() < time(4), '仅限委内瑞拉时间 03:00 至 04:00 前启动及切换')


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


def compare(live, expected):
    for item in live:
        env = dict(v.split('=',1) for v in item['Config']['Env'])
        names = set(expected) | {k for k in env if k.startswith(('STAFF_', 'MAIL_', 'EMAIL_', 'SES_', 'AWS_'))}
        diff = sorted(k for k in names if (expected.get(k) or '') != (env.get(k) or ''))
        require(not diff, '配置差异 '+str(diff))
        require(item['State']['Running'] and not item['State']['OOMKilled'], '容器状态异常')
        require([m['Destination'] for m in item['Mounts']] == ['/app/logs'], '检测到额外挂载，停止以保护本地配置')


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
    compare(live,expected)
    if pre and not candidate.exists():
        candidate.write_bytes(staged(old,(d/'existing-docs').exists()))
    for extra in ([],['-f','deploy/watch-limits.yml']):
        cfg = read('docker','compose','--project-directory',os.getcwd(),'--env-file',str(candidate),
                   '-f',str(d/'compose.yml'),'-f','docker-compose.override.yml',*extra,'config','--format','json')
        target = cfg['services']['app']['environment']
        key = target.get('STAFF_DOCUMENT_KEY','')
        require(re.fullmatch('[0-9a-fA-F]{64}',key) and key.lower()!=target.get('EXTENSION_KEY','').lower(),
                '缺少独立证件密钥')
        require(target == {**expected,'STAFF_DOCUMENT_KEY':key},'除证件密钥外存在配置差异')
    print('Compose 与主应用、监控、邮件配置核对通过',phase)


if __name__=='__main__':
    os.umask(0o077)
    main(*sys.argv[1:])
