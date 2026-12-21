"""One-shot 2026-12-21 15:00 Asia/Shanghai. Operator runs via python3 -IBu."""
import builtins
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path('/opt/sms-platform')
PLAN = ROOT.parent/'sms-platform-backup/staff-1b-20261221'
PRE = '96d54bb37f49b38939513a6e255567033f90ef07'
PIN = 'f34b372ef81f8e31c71c7c2e7cf143543ab693a4de2404d194846008272dd6a5'
BASE = '456e22ef71d97467ccecd80a40faa2ca45ffb42d'
TARGET = 'b23f1b0035a97d8221144228c50c9c5322855668'
START = 1797836400
END = START + 3600
APP, WORKER, WATCH, NG = FOUR = ('sms-platform-app','sms-platform-worker','sms-work-watch','sms-platform-nginx')
SERVICES = ['sms-worker.service','sms-work-watch.service']
TIMER = 'sms-infinity.timer'
DC = ['docker','compose','-f','docker-compose.yml','-f','docker-compose.override.yml']
UP = ['up','-d','--no-deps','--no-build','--pull','never','--force-recreate']
PAGES = ['static/pagoserve/contact.html','static/pagoserve/privacy.html']
LIVE = 'sms_platform'
clock = time.monotonic
started = phase_start = clock()
phase = '初始化'
fds = []
rollback = False


def print(*args,**kwargs):
    # A lost WebSSH terminal must never interrupt rollback.
    try:
        builtins.print(*args,**kwargs)
    except OSError:
        pass


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def window(reserve=0):
    check(START <= time.time() < END-reserve, '不在本次维护窗口或剩余时间不足')


def mark(label):
    global phase, phase_start
    phase, phase_start = label, clock()
    print(f'[+{phase_start-started:.1f}s] {label}',flush=True)


def progress(done):
    while not done.wait(10):
        print(f'{phase} 已用 {clock()-phase_start:.0f}s，发布累计 {clock()-started:.0f}s',flush=True)


def run(*cmd,data=None,timeout=120,stderr_only=False):
    if not rollback:
        window()
        timeout=min(timeout,max(1,END-time.time()))
    err=subprocess.STDOUT if cmd[:2]==("docker","logs") else subprocess.DEVNULL
    with subprocess.Popen(cmd,stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL if stderr_only else subprocess.PIPE,
                          stderr=subprocess.PIPE if stderr_only else err,start_new_session=True) as child:
        try:
            stdout,stderr=child.communicate(data,timeout=timeout)
        except BaseException:
            if child.poll() is None:
                os.killpg(child.pid,signal.SIGKILL)
            child.wait()
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode,cmd)
        return stderr if stderr_only else stdout


def wait_for(fn,timeout=60):
    deadline=clock()+timeout
    while clock()<deadline:
        try:
            if fn():
                return
        except subprocess.CalledProcessError:
            pass
        time.sleep(1)
    raise TimeoutError


def lock(path):
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    fds.append(fd)


def git(*args):
    return run('git',*args)


def ref(commit,name):
    return git('show',commit+':'+name)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def atomic(path,data,mode=0o600):
    path=Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fchmod(tmp.fileno(),mode)
        os.fsync(tmp.fileno())
    os.replace(tmp.name,path)


def system(*args):
    return run('systemctl',*args,timeout=180).strip()


def active(*units):
    for unit in units:
        system('is-active','--quiet',unit)


def idle():
    check(system('show','sms-verified-backup.service','-p','ActiveState','--value')==b'inactive','备份任务忙')
    check(not (PLAN.parent/'pending-db-rotation').exists(),'密钥轮换未完成')


def inspect(*names):
    return json.loads(run('docker','inspect',*names))


def sql(statement,db=LIVE,write=False,role='sms_user'):
    opts='-c lock_timeout=5000 -c statement_timeout=300000 -c timezone=UTC'
    if not write:
        opts+=' -c default_transaction_read_only=on'
    return run('docker','exec','-i','-e','PGOPTIONS='+opts,'sms-platform-db','psql','-XqAt',
               '-v','ON_ERROR_STOP=1','-v','quiet=true','-U',role,'-d',db,
               data=statement if isinstance(statement,bytes) else statement.encode(),timeout=330)


def admin(statement):
    # One psql process per database operation, always connected to postgres.
    return sql(statement+';',db='postgres',write=True)


def snapshot(quiet=True):
    script=ref(TARGET,'deploy/staff-snapshot.sql')
    data=sql(script if quiet else b'\\set quiet false\n'+script)
    check(re.fullmatch(rb'(?:\d+\|){6}\d+\n[0-9a-f]{32}\n',data),'摘要格式异常')
    print('会话/心跳/短信队列检查通过，邮箱暂停，邮件摘要' if quiet else '邮箱暂停，邮件摘要',data.splitlines()[0].decode(),
          '授权计费摘要',data.splitlines()[1].decode())
    return data


def contract(version):
    script=ref(BASE if version==1 else TARGET,'deploy/install-staff.sql')
    part=script.split(b'-- BEGIN STAFF CONTRACT')[1].split(b'-- END STAFF CONTRACT')[0]
    check(b'DO $contract$' in part,'契约缺失')
    sql(part,role='sms_runtime')
    check(sql("SELECT max(version) FROM module_migrations WHERE module='staff';").strip()==str(version).encode(),'版本异常')
    check(sql('SELECT count(*) FROM pg_index WHERE NOT indisvalid;')==b'0\n','索引异常')
    data=sql(ref('12b8d55e8234175ad78dfba77da5c1a9234a54d8','staff/legacy-cutover-check.sql'))
    check(re.fullmatch(rb'\d+\|0\|[a-f0-9]{32}\n',data),'历史档案阶段异常')
    print('STAFF CONTRACT v'+str(version),'通过')
    return data


def dbmeta(name):
    return sql(f"""SELECT datdba::regrole,datconnlimit,coalesce(datacl,acldefault('d',datdba)),
      (SELECT count(*) FROM pg_db_role_setting WHERE setdatabase=d.oid)
      FROM pg_database d WHERE datname='{name}';""",db='postgres')


def sessions():
    return sql("SELECT count(*) FROM pg_stat_activity WHERE datname='sms_platform';",db='postgres')==b'0\n'


def clone(name):
    check(re.fullmatch('staff_v1_[0-9a-f]{12}',name) and not dbmeta(name),'副本命名冲突')
    meta=dbmeta(LIVE)
    check(meta.startswith(b'sms_user|-1|') and meta.endswith(b'|0\n'),'数据库属主或独立配置需复核')
    wait_for(sessions,30)
    admin(f'CREATE DATABASE {name} WITH TEMPLATE sms_platform OWNER sms_user ALLOW_CONNECTIONS false')
    if dbmeta(name)!=meta:
        admin(f'GRANT CONNECT ON DATABASE {name} TO sms_runtime')
    check(dbmeta(name)==meta,'副本数据库权限不一致')
    return meta


def restore(name,meta):
    failed=name.replace('staff_v1_','staff_v2_')
    check(dbmeta(name)==meta and not dbmeta(failed),'回退源或目标冲突')
    wait_for(sessions,40)
    admin(f'ALTER DATABASE sms_platform RENAME TO {failed}')
    admin(f'ALTER DATABASE {name} RENAME TO sms_platform')
    admin('ALTER DATABASE sms_platform ALLOW_CONNECTIONS true')
    admin(f'ALTER DATABASE {failed} ALLOW_CONNECTIONS false')
    check(dbmeta(LIVE)==meta,'回退后权限变化')


def nginx():
    run('docker','exec',NG,'nginx','-t')
    conf=run('docker','exec',NG,'nginx','-T').decode()
    for path in ['/api/staff/apply/','/apply/']:
        block=re.search(r'location\s+\^~\s+'+path+r'\s*\{([^{}]*)\}',conf)
        check(block and re.search(r'(?m)^\s*access_log\s+off;',block[1]),'邀请路径日志保护异常')
        if path.startswith('/api'):
            check(re.search(r'(?m)^\s*client_max_body_size\s+12m;',block[1]),'上传上限异常')
    print('Nginx 12m 和两条日志保护通过')


def https(path='/panel'):
    return run('docker','exec',NG,'curl','--noproxy','*','-kfSs','--max-time','5','https://127.0.0.1'+path)


def panel():
    return b'js/app.js' in https()


def dbcheck():
    out=run('bash','deploy/check-db-modules.sh').decode()
    for token in ['邮箱全部暂停 True','无效索引数 0','档案 v2 全部字段、权限及索引契约通过',
                  '档案字段、表权限和三项索引检查 True','证件密钥格式及分机密钥区分检查 True','ROLLBACK']:
        check(token in out,'模块验收未通过')
    check(sql("""SELECT count(*)<current_setting('max_connections')::int*0.8
             FROM pg_stat_activity;""")==b't\n','数据库连接余量不足')
    print('check-db-modules.sh 通过，邮箱暂停、索引、凭据和契约正常')


def verify(version,baseline=None):
    out=run('bash','deploy/verify-release.sh',version,timeout=420).decode()
    for token in ['后台进程独占锁正常','版本、静态文件、数据库连接及登录页检查通过']:
        check(token in out,'验收未完整执行')
        print(token)
    counts=[]
    for pattern in (r'^Data Agent 授权项 [0-9]+ 归属或状态待复核 ([0-9]+)$',
                    r'^已指定国家但分机绑定待复核 ([0-9]+)$'):
        matches=re.findall(pattern,out,re.M)
        check(len(matches)==1,'待复核计数缺失或重复')
        counts.append(int(matches[0]))
    current=tuple(counts)
    print('待复核（Data Agent 授权、分机绑定）当前',current,'停服前基线',
          current if baseline is None else baseline,flush=True)
    if baseline is not None:
        check(current[0]<=baseline[0],'Data Agent 授权待复核数增加')
        check(current[1]<=baseline[1],'分机绑定待复核数增加')
    return current


def healthy(report,stage0,old=False):
    active(*SERVICES,TIMER,'sms-verified-backup.timer')
    items=inspect(*FOUR)
    image=report['OLD_IMAGE' if old else 'CANDIDATE_IMAGE']
    check(all(c['Image']==image for c in items[:3]),'三容器镜像不一致')
    check(all(c['State']['Running'] and not c['State']['OOMKilled'] and not c['RestartCount']
              for c in items),'容器重启或异常')
    cfg=json.loads(run(*DC,'config','--format','json'))
    guard=stage0['runpy'].run_path('deploy/staff-guard.py')
    env=cfg['services']['app']['environment']
    guard['compare'](items[:3],env,guard['mount_plan'](cfg))
    check(env['SMS_DB_MODE']=='runtime' and env['ENABLE_IN_PROCESS_WORKERS']=='0','运行模式变化')
    if not old:
        check(all(env.get('STAFF_OSS_'+key) for key in ('REGION','ENDPOINT','ACCESS_KEY_ID',
              'ACCESS_KEY_SECRET','BUCKET')),'OSS 配置缺失')
    return [i['Id'] for i in items]+[system('show',u,'-p','NRestarts','--value') for u in SERVICES]


def log_counts(name,logs):
    if name==NG:
        # Ignore client-controlled request metadata even on the error stream.
        severe=re.compile(rb'^(?:\d{4}/\d\d/\d\d \d\d:\d\d:\d\d |nginx: )?\[(?:emerg|alert|crit)\]',re.I)
        upstream=re.compile(rb'\bno live upstreams\b|\bupstream (?:timed out|prematurely closed|sent invalid|sent too big)'
                            rb'|\b(?:connect\(\) failed|recv\(\) failed|send\(\) failed|connection reset by peer)'
                            rb'.*\bupstream\b',re.I)
        failures=0
        for line in logs.splitlines():
            message=re.split(rb', (?:client|server|request|referrer):',line,1)[0]
            if severe.search(message) or upstream.search(message):
                failures+=1
        return [0,0,0,0,failures]
    patterns=[rb'Traceback',rb'deadlock|lock timeout|could not obtain lock|BlockingIOError',
              rb'permission denied|insufficientprivilege',rb'psycopg2\.|database error|OperationalError',
              rb'\b(?:ERROR|CRITICAL)\b|\bfailed (?:to|for)\b|\[alert\]|\[emerg\]']
    return [len(re.findall(p,logs,re.I)) for p in patterns]


def observe(report,stage0,since):
    mark('60 秒稳定性复核')
    ids=healthy(report,stage0)
    until=clock()+60
    while True:
        print(run('docker','stats','--no-stream','--format','{{.Name}} {{.CPUPerc}} {{.MemUsage}}',
                  *FOUR,'sms-platform-db',timeout=25).decode().strip())
        check(healthy(report,stage0)==ids and panel(),'观察期服务变化')
        if clock()>=until:
            break
        time.sleep(min(8,until-clock()))
    bad=0
    for name in FOUR:
        logs=run('docker','logs','--since',since,name,stderr_only=name==NG) if name in (APP,NG) else run(
            'journalctl','-u',SERVICES[0 if name==WORKER else 1],'--since','@'+since,'--no-pager','-o','cat')
        counts=log_counts(name,logs)
        print(name,'堆栈/锁/权限/数据库/运行异常',counts)
        bad+=sum(counts)
    check(not bad,'日志复核出现异常')


def approved():
    script=ref(PRE,'deploy/prepare-staff-1b.sh')
    check(sha(script)==PIN,'预检脚本摘要错误')
    run('bash','-s','--','--check-ready',data=script)
    d=Path((PLAN/'latest-run').read_text().strip())
    report=json.loads((d/'result.json').read_bytes())
    check(report['TARGET']==TARGET and report['BASE']==BASE,'阶段0版本错误')
    ns={'__name__':'stage0'}
    exec(script.decode().split("<<'STAFF_STAGE0_PY'\n")[1].split('\nSTAFF_STAGE0_PY')[0],ns)
    return d,report,ns


def clean():
    check(git('branch','--show-current').strip()==b'main' and git('rev-parse','HEAD').strip()==BASE.encode(),'生产基线错误')
    git('merge-base','--is-ancestor',BASE,TARGET)
    git('diff','--cached','--quiet')
    git('diff','--quiet','--','.',':!ses_feedback.py',*[':!'+p for p in PAGES])
    git('diff','--quiet',BASE,TARGET,'--','ses_feedback.py')
    for p in PAGES:
        check(Path(p).read_bytes() in (ref(BASE,p),ref(TARGET,p)),'官网本地修改冲突')
    for p in git('diff','--name-only','--diff-filter=A',BASE,TARGET).decode().splitlines():
        check(not os.path.lexists(p),'新增文件与本地文件冲突')


def protected(d,report,live):
    for name,h in report['PROTECTED'].items():
        if name in PAGES:
            continue
        path=Path(name)
        check(not path.is_symlink() and sha(path.read_bytes())==(
            report['CANDIDATE_ENV_SHA256'] if live and name=='.env' else h),'受保护文件变化')
    check(Path('.env').stat().st_mode & 0o777==0o600,'配置权限错误')


def config(d,report,apply):
    protected(d,report,not apply)
    data=(d/('candidate.env' if apply else '.env')).read_bytes()
    check(sha(data)==(report['CANDIDATE_ENV_SHA256'] if apply else report['PROTECTED']['.env']),'配置快照异常')
    atomic('.env',data)
    protected(d,report,apply)


def permissions():
    # Files checked out under umask 077 must still be readable by nginx.
    for name in git('ls-files','--','static/js','static/css','templates',*PAGES).decode().splitlines():
        f=Path(name)
        check(f.is_file() and not f.is_symlink(),'静态文件类型异常')
        for parent in f.parents:
            if parent!=Path('.'):
                check(not parent.is_symlink(),'静态目录软链')
                parent.chmod(0o755)
        f.chmod(0o644)


def start_web(image):
    run('docker','tag',image,'sms-platform-app:latest')
    run(*DC,*UP,'app')
    wait_for(lambda:run('docker','exec',APP,'python','-B','-c',
        "import urllib.request;assert urllib.request.urlopen('http://127.0.0.1:5000/panel',timeout=4).status==200")==b'')
    check(inspect(APP)[0]['Image']==image,'Web 镜像异常')


def gate():
    window(900)
    idle()
    active(*SERVICES,TIMER,'sms-verified-backup.timer')
    clean()
    contract(1)
    return snapshot()


def release():
    global rollback
    os.umask(0o077)
    os.chdir(ROOT)
    check(os.geteuid()==0,'需 root')
    mark('窗口、双锁与阶段0证据')
    window(900)
    lock('/run/sms-route-deploy.lock')
    lock('/run/sms-main-4h.lock')
    d,r,st=approved()
    out=Path(tempfile.mkdtemp(prefix='cutover-',dir=d))
    print('本次记录',out)
    isolated=out/'closed.yml'
    isolated.write_text('services:\n  nginx:\n    ports: !reset []\n')
    closed=DC+['-f',str(isolated)]
    cfg=json.loads(run(*closed,'config','--format','json'))
    check(not cfg['services']['nginx'].get('ports') and not cfg['services']['app'].get('ports')
          and not cfg['services']['db'].get('ports'),'临时隔离配置无效')
    check(inspect(NG)[0]['Image']==run('docker','image','inspect','-f','{{.Id}}',
          cfg['services']['nginx']['image']).decode().strip(),'Nginx 镜像标签已漂移')
    check(not run('docker','port','sms-platform-db') and not run('docker','port',APP),'数据库或应用对外暴露')
    st['production'](d/'src')
    guard_files=['deploy/staff-guard.py','deploy/install-staff.sql','docker-compose.yml']
    for name in guard_files:
        check((d/'src'/name).read_bytes()==ref(TARGET,name),'预检目录变化')
    oss=dict(line.split('=',1) for line in (d/'candidate.env').read_text().splitlines()
             if line.startswith('STAFF_OSS_'))
    check(len(oss)==5,'候选参数集合异常')
    mx=st['configs'](d,d/'src',oss)
    check(all(i['Image']==r['OLD_IMAGE'] for i in inspect(APP,WORKER,WATCH)),'基线镜像变化')
    gate()
    mark('停写前最新备份与隔离恢复验证')
    daily=PLAN.parent/'daily'
    existing=set(daily.glob('*.dump.sha256'))
    run('bash','deploy/backup-verified.sh',timeout=1100)
    lock(daily/'backup.lock')
    new=set(daily.glob('*.dump.sha256'))-existing
    check(len(new)==1,'未识别唯一新增备份')
    checksum=new.pop()
    dump=checksum.with_suffix('')
    check(st['sha'](dump)==checksum.read_text().split()[0],'备份校验失败')
    os.link(dump,out/'before.dump')
    (out/'before.dump.sha256').write_text(st['sha'](dump)+'  before.dump\n')
    mark('复核门禁')
    check(approved()[:2]==(d,r),'阶段0证据已变化')
    check(st['configs'](d,d/'src',oss)==mx,'MX 挂载变化')
    mark('停服前只读采集待复核基线')
    baseline=verify(BASE)
    window(900)
    (out/'online.snapshot').write_bytes(gate())
    name='staff_v1_'+secrets.token_hex(6)
    (out/'rollback-db').write_text(name+'\n')
    frozen=meta=None
    web_down=services_down=edited=migrating=opened=False
    since=None
    global outage, recovered
    try:
        mark('暂停 Infinity 并等待本轮完成')
        system('stop',TIMER)
        wait_for(lambda:system('show','sms-infinity.service','-p','ActiveState','--value') in (b'inactive',b'failed'),720)
        window(900)
        snapshot()
        mark('停止后台及监控')
        services_down=True
        system('stop',*SERVICES)
        check(not {WORKER,WATCH}.intersection(run('docker','ps','--format','{{.Names}}').decode().splitlines()),'后台未停止')
        window(900)
        mark('关闭公网入口并停写')
        web_down=True
        outage=clock()
        run(*DC,'stop','-t','40','nginx','app',timeout=110)
        wait_for(sessions,30)
        frozen=snapshot()
        (out/'frozen.snapshot').write_bytes(frozen)
        mark('保留停写点 v1 数据库')
        profiles=contract(1)
        meta=clone(name)
        check(snapshot()==frozen,'副本建立期间摘要变化')
        window(720)
        mark('v2 迁移及完整摘要比对')
        migrating=True
        sql(ref(TARGET,'deploy/install-staff.sql'),write=True)
        check(contract(2)==profiles,"历史档案摘要变化")
        after=snapshot()
        (out/'v2.snapshot').write_bytes(after)
        check(after==frozen,'迁移后摘要变化')
        mark('快进、配置原子替换及隔离启动')
        clean()
        protected(d,r,False)
        edited=True
        git('restore','--source',BASE,'--worktree','--',*PAGES)
        git('merge','--ff-only',TARGET)
        permissions()
        config(d,r,True)
        since=str(int(time.time()))
        start_web(r['CANDIDATE_IMAGE'])
        cfg=json.loads(run(*DC,'config','--format','json'))
        guard=st['runpy'].run_path('deploy/staff-guard.py')
        env=cfg['services']['app']['environment']
        check(all(env.get(key)==v for key,v in oss.items()),'未正确加载 OSS 配置')
        guard['compare'](inspect(APP),env,guard['mount_plan'](cfg))
        run('docker','exec','-i',APP,'sha256sum','-c','-',data=(d/'manifest.sha256').read_bytes())
        run(*closed,*UP,'nginx')
        check(not run('docker','port',NG),'公网端口未隔离')
        wait_for(panel)
        nginx()
        dbcheck()
        for f in git('ls-tree','-r','--name-only',TARGET,'--','static/js','static/css',*PAGES).decode().splitlines():
            check(https('/'+Path(f).stem if f in PAGES else '/'+f)==ref(TARGET,f),'静态内容不符')
        check(snapshot()==frozen,'开放前授权、计费或邮件变化')
        check(run('docker','exec',APP,'sha256sum',st['SES'])==mx,'MX 凭据变化')
        window(600)
        mark('开放写入，启动后台、监控与公网入口')
        # The worker can dispatch messages immediately. Never rewind past here.
        atomic(out/'writes-open',b'v2\n')
        opened=True
        system('start',*SERVICES)
        wait_for(lambda:all(i['State']['Running'] for i in inspect(WORKER,WATCH)))
        run(*DC,*UP,'nginx')
        wait_for(panel)
        check(run('docker','port',NG,'443/tcp').strip(),'HTTPS 未发布')
        recovered=clock()
        nginx()
        system('start',TIMER)
        mark('正式验收')
        check(git('rev-parse','HEAD').strip()==TARGET.encode(),'上线版本异常')
        healthy(r,st)
        print('三容器镜像一致',r['CANDIDATE_IMAGE'],'runtime，进程内任务关闭，OSS 与挂载一致')
        verify(TARGET,baseline)
        dbcheck()
        observe(r,st,since)
        protected(d,r,True)
        check(run('docker','exec',APP,'sha256sum',st['SES'])==mx,'MX 凭据变化')
        check(snapshot(False)==frozen,'发布后授权、计费或邮件摘要变化，需人工复核')
        print('发布通过，保留禁连 v1 副本',name)
    except BaseException as exc:
        print('失败阶段',phase,type(exc).__name__)
        for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,signal.SIG_IGN)
        if opened:
            # Background dispatch may already have persisted v2 records.
            rollback=True
            mark('开放后恢复服务，仅使用 v2')
            def reopen():
                if recovered is None:
                    run(*DC,*UP,'nginx')
                    wait_for(panel)
            for action in (lambda:system('start',*SERVICES),reopen,
                           lambda:system('start',TIMER)):
                try:
                    action()
                except Exception:
                    print('需现场检查 v2 服务')
            print('已越过写入边界，禁止恢复 v1。保留 v2 和审计记录。')
            raise
        rollback=True
        mark('自动回退')
        if web_down:
            run(*DC,'stop','-t','40','nginx','app')
            if migrating:
                restore(name,meta)
                check(contract(1)==profiles,"历史档案回退摘要变化")
                check(snapshot(False)==frozen,'回退摘要异常')
            if edited:
                if git('rev-parse','HEAD').strip()==TARGET.encode():
                    git('status','--short','--untracked-files=no')  # refresh index stat data after chmod
                    git('reset','--keep',BASE)
                check(git('rev-parse','HEAD').strip()==BASE.encode(),'回退版本异常')
                permissions()
                for p in PAGES:
                    check(sha((d/p).read_bytes())==r['PROTECTED'][p],'页面备份异常')
                    atomic(p,(d/p).read_bytes(),0o644)
                if Path('.env').read_bytes()!=(d/'.env').read_bytes():
                    config(d,r,False)
            protected(d,r,False)
            start_web(r['OLD_IMAGE'])
            run(*DC,*UP,'nginx')
            wait_for(panel)
            recovered=clock()
        if services_down:
            system('start',*SERVICES)
            wait_for(lambda:all(i['State']['Running'] for i in inspect(WORKER,WATCH)))
        system('start',TIMER)
        healthy(r,st,True)
        verify(BASE,baseline)
        print('已恢复 456e22e')
        raise


def abort(*_):
    raise InterruptedError


outage=recovered=None
if __name__=='__main__':
    for sig in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,abort)
    done=threading.Event()
    threading.Thread(target=progress,args=(done,),daemon=True).start()
    try:
        release()
    except BaseException as exc:
        print('STOP',phase,str(exc) if type(exc) is RuntimeError else type(exc).__name__)
        sys.exit(1)
    finally:
        done.set()
        print('Web 中断秒数',0 if outage is None else round((recovered or clock())-outage,1),
              '尚未确认恢复' if outage and not recovered else '', '发布总秒数',round(clock()-started,1))
