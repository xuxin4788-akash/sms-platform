"""Prepare the one known production SES variable without logging any values."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

KEY = 'SES_MX_FEEDBACK_TOPIC'
LIVE = 'sms-platform-app'
WATCH = 'sms-work-watch'


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def read(*cmd):
    return json.loads(subprocess.check_output(cmd))


def digest(env):
    return hashlib.sha256(json.dumps(env,sort_keys=True).encode()).hexdigest()


def staged_env(old, topic):
    if not topic:
        return old
    require(re.fullmatch(r'[A-Za-z0-9_.:/+=,@-]{1,512}', topic), 'MX 主题格式需人工检查')
    entries = re.findall(rb'(?m)^[ \t]*(?:export[ \t]+)?SES_MX_FEEDBACK_TOPIC[ \t]*=[^\n]*', old)
    require(len(entries) <= 1, '.env 存在重复 MX 配置')
    # Never overwrite an existing value. The resolved config is compared below.
    if entries:
        return old
    return old + (b'' if old.endswith(b'\n') else b'\n') + KEY.encode()+b'='+topic.encode()+b'\n'


def verify(c, expected, overlay, topic):
    name = c['Name'].lstrip('/')
    env = dict(x.split('=', 1) for x in c['Config']['Env'])
    required = expected.copy()
    if overlay and name == LIVE:
        required[KEY] = topic
    keys = set(required) | {k for k in env if k.startswith(('AWS_', 'SES_', 'MAIL_', 'EMAIL_'))}
    diff = sorted(k for k in keys if (env.get(k) or '') != (required.get(k) or ''))
    if overlay and name == WATCH and not env.get(KEY) and KEY in diff:
        diff.remove(KEY)
    require(not diff, name+' 配置差异 '+str(diff))
    logs = False
    for m in c['Mounts']:
        dest = m['Destination']
        if dest == '/app/logs':
            logs = m['Type'] == 'volume' and m['RW']
            continue
        allowed = {'/app/'+f for f in ('app.py','mail_guard.py','ses_feedback.py','templates','static',
                                      'templates/index.html','static/js/app.js')}
        require(overlay and name == LIVE and dest in allowed and m['Type']=='bind'
                and not m['RW'] and Path(m['Source']) == Path.cwd()/dest[5:], name+' 挂载异常 '+dest)
    require(logs, name+' 缺少日志卷')


def main(d, phase, overlay):
    envfile = Path('.env')
    require(not envfile.is_symlink() and envfile.stat().st_uid == os.geteuid(), '.env 属主或类型异常')
    old = (d/'.env').read_bytes()
    staged = d/'candidate.env'
    if phase in ('apply','restore'):
        a,b = (old,staged.read_bytes()) if phase=='apply' else (staged.read_bytes(),old)
        current = envfile.read_bytes()
        if current == b:
            return
        require(current==a, '.env 已发生额外变更，停止覆盖')
        with tempfile.NamedTemporaryFile(dir='.',prefix='.env.rotate-',delete=False) as f:
            f.write(b)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name,envfile)
        return
    pre = phase=='pre'
    require(envfile.read_bytes()==(old if pre else staged.read_bytes()), '.env 文件变化')
    app = read('docker','compose','config','--format','json')['services']['app']
    require(app.get('image','sms-platform-app') in ('sms-platform-app','sms-platform-app:latest'), '非标准镜像配置')
    expected = app['environment']
    require(expected.get('SMS_DB_MODE')=='runtime','数据库模式异常')
    live,watch = read('docker','inspect',LIVE,WATCH)
    topic = dict(x.split('=',1) for x in live['Config']['Env']).get(KEY,'')
    if overlay:
        require(topic and expected.get(KEY,'') in ('',topic), '主应用 MX 主题为空或已有配置冲突')
    for c in (live,watch):
        verify(c,expected,pre and overlay,topic)
    if pre:
        candidate = staged_env(old, topic) if overlay else old
        if staged.exists():
            require(staged.read_bytes()==candidate, '预检后 MX 主题变更')
        else:
            staged.write_bytes(candidate)
            (d/'rollback.json').write_text(json.dumps({'services':{'app':{'environment':{KEY:topic} if topic else {}}}}))
        cmd=['docker','compose','--project-directory',str(Path.cwd()),'--env-file',str(staged),
             '-f',str(d/'compose.yml'),'-f','docker-compose.override.yml']
        wanted=dict(expected)
        wanted[KEY]=topic
        for extra in ([],['-f','deploy/watch-limits.yml']):
            cfg=read(*cmd,*extra,'config','--format','json')['services']['app']
            require(cfg['environment']==wanted, '目标 Compose 解析结果与主应用不符，检查 .env 同名配置')
        fingerprint = d/'expected.sha256'
        if fingerprint.exists():
            require(fingerprint.read_text()==digest(wanted),'预检后配置变化')
        else:
            fingerprint.write_text(digest(wanted))
    else:
        require(digest(expected)==(d/'expected.sha256').read_text(),'切换后配置偏离预检快照')
    print('配置核对通过',phase,'MX 主题已设置',bool(topic))


if __name__=='__main__':
    os.umask(0o077)
    main(Path(sys.argv[1]),sys.argv[2],sys.argv[3]=='overlay')
