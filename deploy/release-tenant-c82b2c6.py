"""Code-only v2 release. Prepare offline, then check evidence separately."""
import argparse
import runpy
from pathlib import Path
import hashlib
import os
import subprocess
import signal
import sys
import threading
import tempfile
import time
import types
import json
import re

ROOT=Path('/opt/sms-platform')
B='b23f1b0035a97d8221144228c50c9c5322855668'
T='c82b2c600b622eeeef393d0b2ce028b2859da243'
BACKUP=Path('/opt/sms-platform-backup')
RECEIPT=BACKUP/'tenant-c82b2c6.json'
D=None
OLD='sha256:9b44d5d378cdd23b3d64334abeb9affef9ac6264db7a8d9e861d756bbb0bc90e'
NEW='UNBOUND'
PIN='051b8b4f2d7b24ca8046399dabec7ffd439be9f454e339f0fd17434a1f6e5bbc'
SES='c54f607b42670f96f73d411b47c74e4aef2f02553209949c93741a9cb3494b08'
MX='/run/secrets/ses-mx-credentials'
ST={'runpy':runpy}
h=types.ModuleType('verified_helpers')
require_quiet = fresh_backup = False


def load():
    # Use the reviewed helper functions only. Never invoke the old migration entry point.
    lib=subprocess.check_output(['git','show',T+':deploy/release-staff-1b.py'],stderr=subprocess.DEVNULL)
    if hashlib.sha256(lib).hexdigest()!=PIN:
        raise SystemExit('Helper mismatch')
    exec(compile(lib,'verified_helpers','exec'),vars(h))
    h.BASE,h.TARGET=B,T
    h.START,h.END=0,int(time.time())+7200


def tags():
    suffix = D.name.removeprefix('tenant-c82b2c6-')
    return 'sms-local:tenant-c82b2c6-'+suffix, 'sms-local:rollback-b23f1b0-'+suffix


def receipt():
    return dict(target=T, base=B, image=NEW, rollback=OLD, directory=D.name,
                logs={name:h.sha((D/name).read_bytes()) for name in ('tests.log','browser.log')})


def bind_candidate():
    global D, NEW
    check_private(RECEIPT, 0o600)
    saved = json.loads(RECEIPT.read_bytes())
    h.check(re.fullmatch(r'tenant-c82b2c6-[a-z0-9_]{8}',saved['directory'])
            and re.fullmatch(r'sha256:[0-9a-f]{64}',saved['image'])
            and saved['image'] != OLD, '候选清单无效')
    D, NEW = BACKUP/saved['directory'], saved['image']
    h.PLAN = D
    check_private(D, 0o700)
    for name in ('tests.log','browser.log'):
        check_private(D/name, 0o600)
    h.check(saved == receipt(), '候选版本或测试日志变化')


def check_private(path, mode):
    st = path.lstat()
    h.check(st.st_uid == os.geteuid() and not path.is_symlink() and
            (path.is_dir() if mode == 0o700 else path.is_file()) and
            st.st_mode & 0o7777 == mode, '证据类型、属主或权限异常')


def prepare():
    global D, NEW
    deployment_locks()
    h.clean()
    code_only()
    original = config()
    for name in h.FOUR[:3]:
        h.check(h.run('docker','inspect','-f','{{.Image}} {{.State.Running}}',name).strip()
                == (OLD+' true').encode(), '原容器镜像或状态异常')
    for image in ('postgres:16-alpine','node:22-alpine','sms-local:staff-browser-qa'):
        h.run('docker','image','inspect',image)
    D = Path(tempfile.mkdtemp(dir=BACKUP,prefix='tenant-c82b2c6-'))
    h.PLAN = D
    h.print('隔离记录目录',D)
    src = D/'src'
    src.mkdir()
    h.run('tar','-x','-C',src,data=h.git('archive',T))
    (src/'ses_feedback.py').write_bytes(original['ses_feedback.py'])
    tag, rollback_tag = tags()
    h.run('docker','tag',OLD,rollback_tag)

    def logged(name,*cmd,data=None):
        h.mark(name)
        with (D/name).open('xb') as log:
            subprocess.run(cmd,input=data,stdout=log,stderr=subprocess.STDOUT,
                           timeout=min(1800,h.END-time.time()),check=True)

    logged('build.log','docker','build','--network','none','--pull=false','-t',tag,'-f','-',src,
           data=f'FROM {rollback_tag}\nWORKDIR /app\nCOPY . /app/\n'.encode())
    NEW = h.run('docker','image','inspect','-f','{{.Id}}',tag).decode().strip()
    logged('tests.log','bash',src/'deploy/test-mail-image.sh',NEW,'--staff')
    logged('browser.log','docker','run','--rm','--pull=never','--network','none',
           '--cpus','1','--memory','1280m','--shm-size','256m','-v',f'{src}:/source:ro',
           '--entrypoint','sh','sms-local:staff-browser-qa','-ec',
           'mkdir /qa && cp -a /source/. /qa/ && cd /qa && exec env -i '
           'PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp APP_ENVIRONMENT=test '
           'ENABLE_IN_PROCESS_WORKERS=0 PYTHONPATH=.:tests AWS_EC2_METADATA_DISABLED=true '
           'python3 -B -m unittest discover -v -s tests -p "test_*browser.py"')
    h.check(config() == original,'构建期间配置变化')
    evidence()
    h.atomic(RECEIPT,json.dumps(receipt(),sort_keys=True).encode())
    h.print('准备完成，未切服',NEW)


def deployment_locks():
    for name in ('sms-route-deploy','sms-main-4h'):
        h.lock('/run/'+name+'.lock')


def code_only():
    h.git('diff','--quiet',B,T,'--','deploy/*.sql','docker-compose.yml','Dockerfile',
          'requirements.txt','nginx','ses_feedback.py')
    h.git('diff','--quiet','--diff-filter=D',B,T)


def keep_backup(out):
    daily = BACKUP/'daily'
    h.idle()
    if fresh_backup:
        h.mark('最新隔离备份及恢复验证')
        previous = set(daily.glob('*.dump.sha256'))
        h.run('bash','deploy/backup-verified.sh',timeout=1100)
    h.lock(daily/'backup.lock')
    h.idle()
    markers = set(daily.glob('*.dump.sha256'))
    h.check(bool(markers),'缺少已验证备份')
    marker = max(markers,key=lambda p:p.lstat().st_mtime_ns)
    if fresh_backup:
        h.check(markers-previous == {marker},'现场备份缺失或不唯一')
    dump = marker.with_suffix('')
    for path in (marker,dump):
        check_private(path,0o600)
        st = path.stat()
        h.check(st.st_size > 0 and 0 <= time.time()-st.st_mtime <= 86400,
                '备份为空、过期或时间异常')
    digest = h.run('sha256sum',dump,timeout=300)
    h.check(marker.read_bytes() == digest,'备份摘要或路径不符')
    os.link(dump,out/'before.dump')
    os.link(marker,out/'before.dump.sha256')
    h.print('备份验证及硬链接留存通过',dump.name)


def require_case(lines, mod, engine):
    # Warnings on stderr may interrupt unittest's verbose progress line.
    method = 'test_' + engine
    prefix = f'{method} ({mod}.{method}) ...'
    starts = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    h.check(len(starts) == 1, '测试缺失或重复 '+prefix)
    i = starts[0]
    block = [lines[i]]
    for line in lines[i+1:]:
        if re.match(r'^(?:test\w*\s+\(|-{6,}|={6,})', line):
            break
        block.append(line)
    ok = block[0].rstrip() == prefix+' ok' or any(line.strip() == 'ok' for line in block[1:])
    h.check(ok and not re.search(r'\b(?:skipped|FAIL|ERROR)\b', '\n'.join(block)), '测试未通过 '+prefix)


def evidence():
    logs=(D/'tests.log').read_text().rstrip().splitlines()
    browser=(D/'browser.log').read_text().rstrip().splitlines()
    h.check(all(x in logs for x in ['# pass 20','# fail 0','# skipped 0']) and logs[-1]=='OK (skipped=3)' and any(x.startswith('Ran 174 tests ') for x in logs),'PG/JS')
    skips=sorted(x.split(' ... skipped ')[1] for x in logs if ' ... skipped ' in x)
    h.check(skips==sorted(map(repr,['PostgreSQL snapshot only','requires PostgreSQL','checkout test requires git'])),'Unexpected skips')
    h.check(browser and browser[-1]=='OK' and any(x.startswith('Ran 13 tests ') for x in browser),'Browser')
    for mod in ('test_staff_onboarding_policy.TenantIsolation','test_staff_attachments_policy.AttachmentPolicy','test_contact_page_policy.ContactPage','test_watch_accuracy.WatchAccuracyTest'):
        for engine in ('postgres','sqlite'):
            require_case(logs,mod,engine)
    for tag,img in zip(tags(),(NEW,OLD)):
        h.check(h.run('docker','image','inspect','-f','{{.Id}}',tag).decode().strip()==img,'Image drift')
    files=h.git('diff','--name-only',B,T).decode().splitlines()
    for name in files:
        h.check((D/'src'/name).read_bytes()==h.ref(T,name),'浏览器测试源码发生变化')
    h.check(h.sha((D/'src/ses_feedback.py').read_bytes())==SES,'浏览器测试补丁变化')
    manifest=''.join(h.sha(h.ref(T,f))+'  '+f+'\n' for f in files)
    manifest+=h.sha(Path('ses_feedback.py').read_bytes())+'  ses_feedback.py\n'
    h.run('docker','run','--rm','--read-only','--network','none','--pull=never','-i','-w','/app','--entrypoint','sha256sum',NEW,'-c','-',data=manifest.encode())
    h.print('JS 20, Python 171 + 3 expected skips, browser 13, image OK')


def config():
    names=['.env','docker-compose.override.yml','ses_feedback.py']
    for name in names:
        p=Path(name)
        h.check(p.is_file() and not p.is_symlink() and (name==names[-1] or p.stat().st_mode&0o777==0o600),'配置类型或权限异常')
    data={name:Path(name).read_bytes() for name in names}
    h.check(h.sha(data[names[-1]])==SES,'SES 补丁变化')
    return data


def gate(reserve=900):
    h.window(reserve)
    h.idle()
    h.clean()
    code_only()
    h.check(h.sql("SELECT count(*) FROM pg_index WHERE NOT indisvalid;")==b'0\n','索引异常')
    h.check(h.system('show','sms-verified-backup.service','-p','Result','--value')==b'success','备份服务异常')
    people = h.sql("SELECT count(*) FROM users WHERE deleted_at IS NULL AND role IN ('hr_recruiter','trainer');").strip()
    # The standalone script runs before checkout. Pin staff/tenant-cutover-count.sql
    # by Git blob ID so fetching the release script also fetches the read-only query.
    count_sql = h.git('cat-file','blob','22e6cc698a3c9378e4830b2621478408591d7817')
    profiles = h.sql(count_sql).strip()
    h.check(people.isdigit() and profiles.isdigit(), '档案计数无效')
    h.print('RH/培训账号、员工档案', int(people), int(profiles))
    h.check(h.sql("SELECT max(version) FROM module_migrations WHERE module='staff';")==b'2\n','需要现有 v2')
    return guarded_snapshot()


def guarded_snapshot():
    counts=h.sql("""SELECT
        (SELECT count(*) FROM users WHERE role='team_member' AND is_active AND deleted_at IS NULL
        AND coalesce(session_token,'')<>'' AND (nullif(last_login_at,'') IS NULL OR
        last_login_at::timestamp >= date_trunc('day',now() AT TIME ZONE 'America/Caracas')+interval '6 hours')),
        (SELECT count(*) FROM work_presence WHERE exit_ms IS NULL AND beat>=extract(epoch FROM now()-interval '5 minutes')*1000),
        count(*) FILTER(WHERE status='pending'),
        count(*) FILTER(WHERE status='scheduled' AND (scheduled_at IS NULL OR scheduled_at<=now()+interval '15 minutes'))
        FROM sms_records WHERE status IN ('pending','scheduled');""").strip()
    h.print('有效会话/心跳/待发/15分钟定时',counts.decode())
    h.check(re.fullmatch(rb'[0-9]+[|][0-9]+[|]0[|]0',counts),'短信队列非空或计数异常')
    if not require_quiet:
        return h.snapshot(False)
    h.check(counts==b'0|0|0|0','员工会话或心跳活跃')
    return h.snapshot()


def health(image,mx):
    report={'CANDIDATE_IMAGE':image}
    h.healthy(report,ST)
    env=json.loads(h.run(*h.DC,'config','--format','json'))['services']['app']['environment']
    h.check(env.get('SES_MX_FEEDBACK_TOPIC') and env.get('SES_FEEDBACK_TOPICS')
            and env.get('MAIL_REQUIRE_PERMISSION','').lower() in ('1','on','true','yes'),'邮件保护配置异常')
    h.check(env.get('STAFF_OSS_REGION')=='na-south-1' and
            env.get('STAFF_OSS_ENDPOINT','').removeprefix('https://').rstrip('/')=='oss-na-south-1-internal.aliyuncs.com','OSS 地域异常')
    h.check(not h.run('docker','port',h.APP) and not h.run('docker','port','sms-platform-db'),'应用或数据库端口暴露')
    for name in h.FOUR[:3]:
        h.check(h.run('docker','exec',name,'sha256sum',MX)==mx,'MX 凭据变化')
        h.check(h.run('docker','exec',name,'sha256sum','/app/ses_feedback.py').split()[0].decode()==SES,'SES 补丁变化')
    h.check(h.run('docker','port',h.NG,'443/tcp').strip() and h.panel(),'HTTPS')
    h.nginx()
    h.print('三容器同镜像、零重启/OOM、runtime、独立后台、OSS 和 SES 保护通过',image)


def ready():
    h.wait_for(lambda:all(c['State']['Running'] for c in h.inspect(h.WORKER,h.WATCH)))


def pause():
    h.system('stop',h.TIMER)
    h.wait_for(lambda:h.system('show','sms-infinity.service','-p','ActiveState','--value') in (b'inactive',b'failed'),480)


class WebTiming:
    """Monotonic stop-to-HTTPS intervals. A failed closed switch stays one interval."""
    def __init__(self):
        self.start = None
        self.intervals = []

    def stop(self):
        if self.start is None:
            self.start = h.clock()

    def ready(self):
        elapsed = h.clock() - self.start
        self.intervals.append(elapsed)
        self.start = None
        h.print('Web 第',len(self.intervals),'段中断秒数',round(elapsed,1))

    def total(self):
        pending = 0 if self.start is None else h.clock() - self.start
        return sum(self.intervals) + pending


def error_summary(logs):
    # Never copy free-form log text, SQL, query strings, exception messages or
    # arbitrary paths. Even a forged traceback can only select known labels.
    frames = []
    for match in re.finditer(
        rb'File "/app/(app|worker|work_watch|business_policy|watch/core|staff/onboarding|staff/workflow|staff/attachments|(?:contacts|users|auth|reports|staff|sms|voice|mailer|watch|settings)/routes|database/core)\.py", line ([1-9][0-9]{0,3}), in ',
        logs,
    ):
        frames.append([match[1].decode()+'.py',int(match[2])])
        if len(frames) == 32:
            break
    tags = ('QueryCanceled','statement timeout','OperationalError','IntegrityError',
            'UndefinedColumn','UndefinedTable','InsufficientPrivilege','DeadlockDetected',
            'LockNotAvailable','InFailedSqlTransaction','connection reset','Traceback')
    # Only explicit SQLSTATE markers count. Do not infer a code from a message.
    codes = ('57014','40P01','55P03','42501','42P01','42703','23505','25P02','40001')
    states = [code for code in codes
              if re.search(rb'\bSQLSTATE[ :=]+'+code.encode()+rb'\b', logs)]
    return dict(frames=frames, tags=[t for t in tags if t.encode() in logs],
                sqlstates=states, contacts_get=b'/api/contacts [GET]' in logs)


# Match severity only in Flask/Gunicorn/Python log headers. Request metadata
# and provider response bodies can contain arbitrary text, including "error".
_HEADER = re.compile(
    rb'^\s*(?:\[\d[\dT :,./+\-Z]*\]\s*|\d{4}-\d\d-\d\d[ T][\d:,.\-+Z]+\s+)?'
    rb'(?:\[\d+\]\s*)?'
    rb'(?:\[(ERROR|CRITICAL|FATAL|WARNING|INFO|DEBUG|alert|emerg|ALERT|EMERG)\]'
    rb'|(ERROR|CRITICAL|FATAL|WARNING|INFO|DEBUG)(?=[:\s]|$))\s*')
_FATAL = re.compile(rb'^(?:Worker failed to boot\b|Booting worker\b.*\bfailed\b|WORKER TIMEOUT\b)', re.I)
_MODULES = {
    b'[voice-token]': 'voice-token', b'[voice-makecall]': 'voice-makecall',
    b'[voice-cdr]': 'voice-cdr', b'[voice-query-status]': 'voice-query-status',
    b'ai_assist upstream': 'ai-assist', b'Internal error id=': 'internal',
    b'Exception on /api/contacts [GET]': 'contacts', b'Exception on /api/groups [GET]': 'groups',
    b'Watch savepoint recovery failed': 'watch', b'Infinity archive refresh failed': 'infinity',
    b'Staff upload compensation failed': 'staff', b'[email-queue]': 'email-queue',
    b'[sms-dr]': 'sms-dr', b'[sms-retention]': 'sms-retention', b'[auto-clear]': 'auto-clear',
}


def classify(name, logs, original):
    counts = original(name, logs)
    events = []
    if name == h.NG:
        return counts, events
    # Keep the pinned helper's first four checks over the entire byte stream.
    counts[4] = 0
    for line in logs.splitlines():
        match = _HEADER.match(line)
        level = (match[1] or match[2]).decode().upper() if match else 'UNKNOWN'
        body = line[match.end():] if match else line.lstrip()
        fatal = _FATAL.match(body)
        if fatal or level in ('ERROR','CRITICAL','FATAL','ALERT','EMERG'):
            counts[4] += 1
            rule = 'worker-fatal' if fatal else 'severity'
        elif any(counts[:4]) and any(original(name,line)[:4]):
            rule = 'strict'
        else:
            continue
        if len(events) < 32:
            module = next((label for token,label in _MODULES.items() if token in body), 'other')
            events.append(dict(level=level, module='gunicorn' if fatal else module, rule=rule))
    return counts, events


def observe(out, since):
    # Capture the exact buffers already checked by the pinned helper. Do not
    # re-read logs after the failed container is replaced or alter the gate.
    original = h.log_counts
    failures = {}
    inspected = set()

    def capture(name, logs):
        counts, events = classify(name, logs, original)
        inspected.add(name)
        if any(counts):
            try:
                failures[name] = dict(counts=counts, events=events, **error_summary(logs))
                report = dict(target=T, since_utc=int(since), captured_utc=int(time.time()),
                              services=failures)
                h.atomic(out/'errors.json', json.dumps(report,sort_keys=True).encode(),0o600)
                h.print('已留存脱敏异常摘要 errors.json',name)
            except Exception:
                h.print('脱敏异常摘要留存失败，继续原有验收与回退')
        return counts

    h.log_counts = capture
    try:
        h.observe({'CANDIDATE_IMAGE':NEW},ST,since)
    except Exception:
        # Health/HTTPS may fail before the normal log pass. Best effort only,
        # bounded time and line count, never replace the original failure.
        for name in h.FOUR:
            if name in inspected:
                continue
            try:
                if name in (h.APP,h.NG):
                    logs = h.run('docker','logs','--tail','300','--since',since,name,
                                 stderr_only=name==h.NG,timeout=2)
                else:
                    unit = h.SERVICES[0 if name==h.WORKER else 1]
                    logs = h.run('journalctl','-u',unit,'--since','@'+since,
                                 '--no-pager','-o','cat','-n','300',timeout=2)
                capture(name,logs)
            except Exception:
                h.print('未能补采异常摘要',name)
        raise
    finally:
        h.log_counts = original


def switch(out,baseline,original,mx,online,timing):
    # Never restore or rewind a database. Both images require the same v2 schema.
    closed=out/'closed.yml'
    closed.write_text('services:\n  nginx:\n    ports: !reset []\n')
    local=h.DC+['-f',str(closed)]
    cfg=json.loads(h.run(*local,'config','--format','json'))['services']
    h.check(not any(cfg[k].get('ports') for k in ('app','db','nginx')),'未能隔离端口')
    h.check(h.inspect(h.NG)[0]['Image']==h.run('docker','image','inspect','-f','{{.Id}}',cfg['nginx']['image']).decode().strip(),'Nginx 标签漂移')
    stopped=down=False
    try:
        h.mark('暂停 Infinity 并复核门禁')
        pause()
        h.check(gate(900)==online and config()==original,'停服前摘要或配置变化')
        stopped=True
        h.system('stop',*h.SERVICES)
        h.check(not set(h.FOUR[1:3]).intersection(h.run('docker','ps','--format','{{.Names}}').decode().splitlines()),'后台未停止')
        h.check(gate(900)==online,'停后台后摘要变化')
        h.mark('关闭入口及 Web，复核停写点')
        down=True
        timing.stop()
        h.run(*h.DC,'stop','-t','40','nginx','app')
        h.wait_for(h.sessions,30)
        frozen=gate(600)
        h.check(frozen==online and config()==original,'停写摘要或配置变化')
        (out/'frozen.snapshot').write_bytes(frozen)
        h.mark('快进目标并隔离启动')
        h.git('merge','--ff-only',T)
        h.permissions()
        since=str(int(time.time()))
        h.start_web(NEW)
        h.check(h.run('docker','exec',h.APP,'sha256sum',MX)==mx,'MX 凭据变化')
        h.run(*local,*h.UP,'nginx')
        h.check(not h.run('docker','port',h.NG),'隔离失败')
        h.wait_for(h.panel)
        h.nginx()
        h.dbcheck()
        for name in h.git('diff','--name-only',B,T,'--','static').decode().splitlines():
            h.check(h.https('/'+name)==h.ref(T,name),'静态文件不符')
        h.check(guarded_snapshot()==frozen and config()==original,'开放前摘要或配置异常')
        h.window(600)
        h.mark('启动后台和公网入口')
        h.system('start',*h.SERVICES)
        ready()
        h.run(*h.DC,*h.UP,'nginx')
        h.wait_for(h.panel)
        timing.ready()
        h.system('start',h.TIMER)
        h.mark('目标版本及后台独占锁验收')
        health(NEW,mx)
        h.verify(T,baseline)
        h.dbcheck()
        observe(out,since)
        health(NEW,mx)
        h.check(h.git('rev-parse','HEAD').strip()==T.encode() and config()==original,'最终版本或配置异常')
        if h.snapshot(False)!=frozen:
            h.print('⚠️ 告警：开放写入后摘要发生变化，请人工复核邮件、授权和计费，保留当前版本')
        h.print('发布通过',T)
    except BaseException as error:
        h.rollback=True
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,signal.SIG_IGN)
        h.print('失败阶段',h.phase,type(error).__name__)
        h.mark('恢复原服务，仅回退代码和镜像')
        try:
            if down:
                h.system('stop',h.TIMER)
                h.system('stop',*h.SERVICES)
                timing.stop()
                h.run(*h.DC,'stop','-t','40','nginx','app')
                h.check(config()==original,'检测到外部配置变更')
                head=h.git('rev-parse','HEAD').decode().strip()
                h.check(head in (B,T),'外部版本变动')
                if head==T:
                    h.git('status','--short','--untracked-files=no')
                    h.git('reset','--keep',B)
                h.check(h.git('rev-parse','HEAD').strip()==B.encode(),'回退 HEAD 不匹配')
                h.permissions()
                h.start_web(OLD)
            try:
                if stopped:
                    h.system('start',*h.SERVICES)
            finally:
                if down:
                    h.run(*h.DC,*h.UP,'nginx')
                    h.wait_for(h.panel)
                    timing.ready()
        finally:
            h.system('start',h.TIMER)
        ready()
        health(OLD,mx)
        h.verify(B,baseline)
        h.dbcheck()
        h.snapshot(False)
        h.print('原版本已恢复',B)
        h.mark('已回退，发布未通过')
        raise


def main(timing):
    h.mark('双部署锁及候选证据')
    h.window(1500)
    deployment_locks()
    bind_candidate()
    original=config()
    gate(900)
    evidence()
    mx=h.run('docker','exec',h.APP,'sha256sum',MX)
    health(OLD,mx)
    out=Path(tempfile.mkdtemp(dir=D,prefix='release-'))
    h.print('记录目录',out)
    for name,data in original.items():
        h.atomic(out/name,data)
    keep_backup(out)
    h.mark('采集待复核基线')
    baseline=h.verify(B)
    h.dbcheck()
    health(OLD,mx)
    switch(out,baseline,original,mx,gate(900),timing)


def parse_args(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-evidence', action='store_true', help='仅检查配置与离线证据')
    mode.add_argument('--release', action='store_true', help='正式发布，默认执行所有门禁')
    mode.add_argument('--prepare',action='store_true',help='隔离构建及测试，不切服')
    parser.add_argument('--require-quiet',action='store_true',help='要求员工会话及心跳归零')
    parser.add_argument('--fresh-backup',action='store_true',help='发布前重新执行隔离备份')
    args = parser.parse_args(argv)
    if not args.release and (args.require_quiet or args.fresh_backup):
        parser.error('附加选项仅适用于正式发布')
    return args


def cli(argv):
    global require_quiet, fresh_backup
    args = parse_args(argv)
    if os.geteuid()!=0:
        sys.exit('root required')
    os.chdir(ROOT)
    load()
    require_quiet, fresh_backup = args.require_quiet, args.fresh_backup
    if args.check_evidence:
        h.print('只读证据自检，不执行发布')
        config()
        bind_candidate()
        evidence()
        h.print('EVIDENCE_OK=1',T,NEW,D)
        return
    if args.release:
        h.print('全天零 DDL，严格静默', require_quiet, '现场备份', fresh_backup)
    os.umask(0o077)
    timing=WebTiming()
    done=threading.Event()
    for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
        signal.signal(sig,h.abort)
    threading.Thread(target=h.progress,args=(done,),daemon=True).start()
    try:
        if args.prepare:
            prepare()
        else:
            main(timing)
    finally:
        done.set()
        if args.prepare:
            h.print('离线准备总秒数',round(h.clock()-h.started,1))
        else:
            h.print('Web 中断秒数',round(timing.total(),1),
                    '尚未确认恢复' if timing.start is not None else '', '发布总秒数',round(h.clock()-h.started,1))


if __name__=='__main__':
    try:
        cli(sys.argv[1:])
    except Exception as exc:
        if isinstance(exc,subprocess.CalledProcessError):
            print('失败程序',Path(exc.cmd[0]).name,'退出码',exc.returncode)
        print('STOP',getattr(h,'phase','初始化'),str(exc) if type(exc) is RuntimeError else type(exc).__name__)
        sys.exit(1)
