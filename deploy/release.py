"""Manual release engine. Run an approved copy outside the checkout with python3 -IBu."""
import argparse, builtins, fcntl, hashlib, hmac, io, json, os, re, runpy, secrets, shutil, signal
import subprocess, sys, tarfile, tempfile, threading, time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

ROOT = Path('/opt/sms-platform')
APP, WORKER, WATCH, NG = FOUR = ('sms-platform-app','sms-platform-worker','sms-work-watch','sms-platform-nginx')
SERVICES = ['sms-worker.service','sms-work-watch.service']
TIMER = 'sms-infinity.timer'
DC = ['docker','compose','-f','docker-compose.yml','-f','docker-compose.override.yml']
UP = ['up','-d','--no-deps','--no-build','--pull','never','--force-recreate']
LIVE = 'sms_platform'
LIVE_DB_STATS = None
clock = time.monotonic
started = phase_start = clock()
phase = '初始化'
fds = []
rollback = False
SES='c54f607b42670f96f73d411b47c74e4aef2f02553209949c93741a9cb3494b08'
MX='/run/secrets/ses-mx-credentials'
STATIC_PROBES = {f'static/js/{name}.js' for name in '''
    access app core/bridge core/download labels mobile pages/reports pages/users pages/voice staff/application
    staff/capture staff/documents staff/preview staff/roster staff/workbench language staff/insights staff/schedule
    pages/payroll pages/cases'''.split()} | {'static/css/staff.css','static/css/style.css'}

RETIRED = (
    'deploy/release-e3d31e1.py', 'tests/test_release_e3d31e1.py',
    'deploy/release-18c3061.py', 'tests/test_release_18c3061.py',
)
BACKUP = ROOT.parent / 'sms-platform-backup'
MX_SOURCE = Path('/etc/sms-platform/ses-mx-credentials')
QA = 'sms-local:staff-browser-qa'

NG_TEMPLATE = 'nginx/templates/default.conf.template'
MODULES = ('staff', 'cases', 'payroll', 'desktop')
START, END = 0, float('inf')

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

def atomic(path,data,mode=0o600,*,exclusive=False):
    path=Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fchmod(tmp.fileno(),mode)
        os.fsync(tmp.fileno())
    if exclusive:
        try:
            os.link(tmp.name,path)
        finally:
            os.unlink(tmp.name)
    else:
        os.replace(tmp.name,path)

def system(*args):
    return run('systemctl',*args,timeout=180).strip()

def active(*units):
    for unit in units:
        system('is-active','--quiet',unit)

def idle():
    check(system('show','sms-verified-backup.service','-p','ActiveState','--value')==b'inactive','备份任务忙')
    check(not (BACKUP/'pending-db-rotation').exists(),'密钥轮换未完成')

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

def dbmeta(name):
    return sql(f"""SELECT datdba::regrole,datconnlimit,coalesce(datacl,acldefault('d',datdba)),
      (SELECT count(*) FROM pg_db_role_setting WHERE setdatabase=d.oid)
      FROM pg_database d WHERE datname='{name}';""",db='postgres')

def sessions():
    return sql("SELECT count(*) FROM pg_stat_activity WHERE datname='sms_platform';",db='postgres')==b'0\n'

def nginx():
    run('docker','exec',NG,'nginx','-t')

def https(path='/panel'):
    return run('docker','exec',NG,'curl','--noproxy','*','-kfSs','--max-time','5','https://127.0.0.1'+path)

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

def permissions():
    # Files checked out under umask 077 must still be readable by nginx.
    for name in git('ls-files','--','static','templates','nginx/templates').decode().splitlines():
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

def abort(*_):
    raise InterruptedError

# Receipts use the historical canonical JSON encoding. Never publish a key with the evidence.
def check_private(path, mode):
    st = path.lstat()
    check(st.st_uid == os.geteuid() and not path.is_symlink() and
            (path.is_dir() if mode == 0o700 else path.is_file()) and
            st.st_mode & 0o7777 == mode, '证据类型、属主或权限异常')

def seal(payload, key, *, create=False):
    # Separate root-only local trust anchor, outside the evidence bundle.
    if create and not os.path.lexists(key):
        with key.open('xb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(secrets.token_bytes(32))
            f.flush()
            os.fsync(f.fileno())
    check_private(key, 0o600)
    secret = key.read_bytes()
    check(len(secret) == 32, '证据密钥异常')
    return hmac.digest(secret, json.dumps(payload, sort_keys=True).encode(), 'sha256').hex()

def sign(payload, path):
    return dict(payload, signature=seal(payload, BACKUP / ('.'+path.stem+'.key'), create=True))

def read_signed(path):
    check_private(path, 0o600)
    data = json.loads(path.read_bytes())
    check(isinstance(data, dict), '证据格式异常')
    signature = data.pop('signature', '')
    check(isinstance(signature,str) and re.fullmatch('[0-9a-f]{64}',signature)
            and hmac.compare_digest(signature,seal(data, BACKUP / ('.'+path.stem+'.key'))), '证据签名无效')
    return data

def consume_evidence(out):
    # One attempt per signed rehearsal, even if the attempt later rolls back.
    with (D / 'switch-used').open('xb') as marker:
        marker.write(out.name.encode())
        marker.flush()
        os.fsync(marker.fileno())
    fd = os.open(D, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def keep_backup(out, since=None):
    daily = BACKUP / 'daily'
    idle()
    lock(daily / 'backup.lock')
    idle()
    check(
        system('show', 'sms-verified-backup.service', '-p', 'Result', '--value') == b'success',
        '备份服务异常',
    )
    marker = max(daily.glob('*.dump.sha256'), key=lambda p: p.lstat().st_mtime_ns, default=None)
    check(marker is not None, '缺少备份')
    if since is not None:
        check(marker.stat().st_mtime_ns >= since, '未找到本次全量备份')
    dump = marker.with_suffix('')
    for path in (marker, dump):
        check_private(path, 0o600)
        st = path.stat()
        check(st.st_size and 0 <= time.time() - st.st_mtime <= 24 * 3600, '备份为空、过期或时间异常')
    digest = run('sha256sum', dump, timeout=300)
    check(marker.read_bytes() == digest, '备份摘要或路径不符')
    os.link(dump, out / 'before.dump')
    os.link(marker, out / 'before.dump.sha256')
    print('备份验证及硬链接留存通过', dump.name)
    return digest.split()[0].decode()

def tags():
    suffix = D.name.removeprefix(PREFIX)
    return 'sms-local:' + PREFIX + suffix, f'sms-local:rollback-{BASE[:7]}-{suffix}'

def mx_digest(offline=False):
    # Compare the current bind source with the running mount as well as the receipt.
    src = MX_SOURCE
    check(src.is_file() and not src.is_symlink() and src.stat().st_size, 'MX 凭据源异常')
    if offline:
        # No exec in any production container during preparation.
        return (sha(src.read_bytes()) + '  ' + MX + '\n').encode()
    digest = run('docker', 'exec', APP, 'sha256sum', MX)
    check(digest.split()[0].decode() == sha(src.read_bytes()), 'MX 凭据源与挂载不符')
    return digest

def dbcheck(upgraded=False):
    out = run('bash', 'deploy/check-db-modules.sh').decode().splitlines()
    check_output(out, upgraded, LIVE_DB_STATS[1])
    check(
        sql("SELECT count(*)<current_setting('max_connections')::int*0.8 FROM pg_stat_activity;") == b't\n',
        '数据库连接余量不足',
    )
    verify_live_stats()
    print('check-db-modules.sh 通过')

def check_output(out, upgraded=True, expected_deadlocks=0):
    v=versions(TARGET if upgraded else BASE)
    stats=[line for line in out if '死锁次数' in line]
    counts=re.search(r'\(\d+, \d+, \d+, (\d+)\)$',stats[0]) if len(stats)==1 else None
    check(type(expected_deadlocks) is int and counts and int(counts[1])==expected_deadlocks,'数据库死锁统计异常')
    required={'邮箱全部暂停 True','无效索引数 0','证件密钥格式及分机密钥区分检查 True','ROLLBACK',
              f"档案 v{v['staff']} 全部字段、权限及索引契约通过",
              f"工资逐日明细账 v{v['payroll']} 字段、外键、索引与最小权限检查通过",
              f"分案与回款 v{v['cases']} 权限、规则冻结及去重索引检查通过"}
    if v.get('desktop'):
        required.add(f"专用浏览器 desktop v{v['desktop']} 字段、外键、索引与最小权限检查通过")
    check(any(re.fullmatch(r'档案字段、表权限和.+索引检查 True',line) for line in out),'档案索引检查未通过')
    check(required<=set(out),'模块验收缺少 '+str(required-set(out)))
    check(any(re.fullmatch(r"只读、PG版本、运行账户匹配、非超级用户 \('on', '16[0-9]{4}', True, True\)",x)
              for x in out),'PG16 runtime 只读身份异常')

# Resolve the scope once from immutable objects. Recheck the host overlay at each gate.

def workspace():
    check(git('branch','--show-current').strip()==b'main' and git('rev-parse','HEAD').decode().strip()==BASE,'生产基线变化')
    git('diff','--cached','--quiet')
    git('diff','--quiet',BASE,'--','.',':!ses_feedback.py')
    check(set(git('ls-files','--others','--exclude-standard','-z').split(b'\0')) <=
          {b'',b'.env',b'docker-compose.override.yml'},'未跟踪文件')
    for path in ('.env','docker-compose.override.yml'):
        check_private(Path(path),0o600)
    for p in ('deploy/staff-guard.py','deploy/backup-verified.sh','deploy/verify-release.sh','deploy/check-db-modules.sh'):
        check(not Path(p).is_symlink() and Path(p).read_bytes()==ref(BASE,p),'发布依赖变化 '+p)

def config():
    names = ['.env','docker-compose.override.yml','ses_feedback.py']
    for path in names:
        check(Path(path).is_file() and not Path(path).is_symlink(),'配置类型异常')
    data={n:Path(n).read_bytes() for n in names}
    check(sha(data['ses_feedback.py'])==SES,'SES 补丁变化')
    return data

@lru_cache(None)
def installer(module, rev):
    return ref(rev, 'deploy/install-'+module+'.sql')

def versions(rev):
    result={}
    for m in MODULES:
        # The initial desktop migration has no installer on the old baseline.
        if m == 'desktop' and rev == BASE and not git('ls-tree','--name-only',rev,'--','deploy/install-desktop.sql'):
            result[m]=0
            continue
        sql_text=installer(m,rev).decode()
        found=re.findall(r"(?im)^\s*INSERT\s+INTO\s+module_migrations\s*\(\s*module\s*,\s*version\b[^)]*\)\s*VALUES\s*\(\s*'"+m+r"'\s*,\s*(\d+)\b",sql_text)
        check(found,'缺少迁移登记 '+m)
        result[m]=max(map(int,found))
    return result

def contract(module,rev):
    key=('CONTRACT' if module=='cases' else module.upper()+' CONTRACT').encode()
    blocks=re.findall(rb'(?ms)^-- BEGIN '+key+rb'\r?\n(.+?)^-- END '+key+rb'\s*$',installer(module,rev))
    check(len(blocks)==1 and blocks[0].strip(),'契约块缺失或重复')
    return blocks[0]

@lru_cache(None)
def tracked(rev):
    paths=set(git('ls-tree','-rz','--name-only',rev).decode().split('\0')[:-1])
    check(all(re.fullmatch(r'[\w./+@-]+',p) and not p.startswith('-') for p in paths),'不支持的路径')
    check(not {'.env','docker-compose.override.yml'}.intersection(paths),'禁止归档宿主配置')
    return paths

def retired():
    return sorted(p for p in (tracked(BASE)|set(RETIRED))-tracked(TARGET) if image_path(p))

def fast_infra(path):
    name=Path(path).name
    return (path.startswith(('deploy/','.github/')) or path in {'gunicorn.conf.py','.env.example'}
            or name in {'pyproject.toml','package.json','package-lock.json','pnpm-lock.yaml',
                        'yarn.lock','poetry.lock','uv.lock','Pipfile','Pipfile.lock'}
            or name.endswith(('.Dockerfile','.gradle','.gradle.kts'))
            or name.startswith('Dockerfile')
            or (name.startswith(('compose','docker-compose')) and name.endswith(('.yml','.yaml')))
            or (name.startswith('requirements') and name.endswith(('.txt','.in'))))

def validate_scope(options):
    check(BASE!=TARGET,'目标与基线相同')
    git('merge-base','--is-ancestor',BASE,TARGET)
    changes=set(git('diff','--no-renames','--name-only','-z',BASE,TARGET).decode().split('\0')[:-1])
    rebuild=changes & {'Dockerfile','docker-compose.yml','requirements.txt'}
    check(not rebuild,'需重建基础镜像或人工更新 Compose，禁止离线叠加发布 '+str(sorted(rebuild)))
    infra={'ses_feedback.py','.dockerignore','deploy/staff-guard.py'}
    recipes={p for p in changes if p.startswith('deploy/') and p.endswith('.Dockerfile')}
    check(all(p.count('/')==1 for p in recipes),'不支持嵌套构建文件')
    check(options['allow_infra'] or not (changes & infra or recipes),'基础设施未授权')
    check(options['allow_nginx'] or not any(p.startswith('nginx/') for p in changes),'Nginx 未授权')
    check(options['allow_delete'] or not git('diff','--no-renames','--diff-filter=D','--name-only',BASE,TARGET),'删除未授权')
    before,after=versions(BASE),versions(TARGET)
    sql_paths={p for p in changes if p.lower().endswith('.sql')}
    if options.get('fast_code'):
        check(not any(options[k] for k in ('allow_infra','allow_nginx','allow_delete','migrate')),
              '快速发布禁止范围豁免或迁移')
        check(not MIGRATIONS and not sql_paths and before==after,'快速发布禁止迁移或 SQL 变更')
        check(not any(map(fast_infra,changes)),'快速发布禁止部署或基础设施变更')
        check(all(contract(m,BASE)==contract(m,TARGET) for m in MODULES),'快速发布禁止契约变化')
        return changes
    if not MIGRATIONS:
        check(not sql_paths,'纯代码发布禁止 SQL 变更')
    else:
        # A dependent module may update its read-only contract without installing DDL.
        check(sql_paths <= {f'deploy/install-{m}.sql' for m in MODULES},'存在非模块 SQL 变更')
        check({f'deploy/install-{m}.sql' for m in MIGRATIONS} <= sql_paths,'已声明的迁移缺少 SQL 变更')
    for m in after:
        check(after[m]>=before[m] and (after[m]==before[m] or m in MIGRATIONS),'模块版本异常 '+m)
        if before[m]:
            contract(m,BASE)
        contract(m,TARGET)
    return changes

def matching_receipts(path, image):
    for p in ([Path(path).absolute()] if path else BACKUP.glob('*.json')):
        try:
            check(p.parent.resolve()==BACKUP.resolve() and p.suffix=='.json','收据路径异常')
            d=read_signed(p)
        except (OSError,ValueError,RuntimeError):
            if path: raise
            continue
        if type(d.get('EVIDENCE_OK')) is int and d['EVIDENCE_OK']==1 and d.get('target')==BASE and d.get('image')==image:
            yield p

def base_receipt(path, image):
    matches=list(matching_receipts(path,image))
    check(len(matches)==1,'没有唯一有效基线收据，请显式指定 --base-receipt')
    return matches[0]

def check_running_image():
    items=inspect(*FOUR[:3])
    check(len(items)==3 and all(x['Image']==OLD and x['State']['Running'] and not x['State']['OOMKilled']
          and not x['RestartCount'] for x in items),'运行镜像或容器异常')

def bind_old():
    check_running_image()
    base_receipt(PREVIOUS, OLD)
    check(sha(PREVIOUS.read_bytes())==PREVIOUS_HASH,'基线收据变化')

def read_live_stats():
    raw=live(b"""SELECT datid,deadlocks,
        coalesce(to_char(stats_reset AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),''),
        to_char(pg_postmaster_start_time() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
        FROM pg_stat_database WHERE datname=current_database() AND current_database()='sms_platform'
        AND current_user='sms_runtime' AND current_setting('transaction_read_only')='on';""",'sms_runtime')
    oid,count,reset,started=raw.decode().strip().split('|')
    check(oid.isdigit() and count.isdigit() and started,'数据库统计缺失')
    return oid,int(count),reset,started

def anchor_live_stats():
    global LIVE_DB_STATS
    stats=read_live_stats()
    check(stats[1]==OPTIONS['baseline_deadlocks'],'线上死锁次数与签名基线不符')
    LIVE_DB_STATS=stats

def verify_live_stats():
    check(LIVE_DB_STATS is not None and read_live_stats()==LIVE_DB_STATS,'数据库身份、死锁、统计重置或启动时间变化')

def anchor_rollback_stats():
    global LIVE_DB_STATS
    oid, count, reset, started = read_live_stats()
    previous = LIVE_DB_STATS
    check(previous is not None and oid == previous[0] and count >= previous[1]
          and reset == previous[2] and started == previous[3],
          '回滚时数据库身份、死锁计数、统计重置或启动时间异常，保持停服')
    if count > previous[1]:
        print('警告：NEW 期间新增死锁次数', count - previous[1], 'OLD 回滚基线', count)
        LIVE_DB_STATS = (oid, count, reset, started)

def anchor_restored_stats(clone):
    global LIVE_DB_STATS
    # Only the verified frozen clone can replace the original database identity.
    stats=read_live_stats()
    check(stats==(clone['oid'],0,'',LIVE_DB_STATS[3]),'恢复库身份、死锁或统计异常，保持停服')
    LIVE_DB_STATS=stats

def runtime_sql(expected_deadlocks):
    check(type(expected_deadlocks) is int and expected_deadlocks>=0,'死锁基线无效')
    return f"""
DO $runtime$
BEGIN
 IF current_user <> 'sms_runtime' OR current_setting('transaction_read_only') <> 'on'
    OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname='sms_runtime' AND rolcanlogin
       AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
    OR has_database_privilege('sms_runtime',current_database(),'CREATE')
    OR has_schema_privilege('sms_runtime','public','CREATE')
    OR NOT EXISTS (SELECT FROM pg_stat_database WHERE datname=current_database() AND deadlocks={expected_deadlocks})
    OR EXISTS (SELECT FROM pg_index WHERE NOT indisvalid OR NOT indisready)
    OR has_table_privilege('sms_runtime','users','DELETE,TRUNCATE')
 THEN RAISE EXCEPTION 'Invalid runtime or indexes'; END IF;
END $runtime$;
""".encode()

NO_WAITERS = b"SELECT NOT EXISTS (SELECT FROM pg_locks WHERE NOT granted);"
OFFLINE_LOCKS = "offline_ungranted_locks=0"

def check_offline_output(lines):
    check_output(lines, True, expected_deadlocks=0)
    check(lines.count(OFFLINE_LOCKS)==1,'隔离副本锁等待检查缺失')

def offline_modules(cid, out):
    script=ref(TARGET,'deploy/check-db-modules.sh')
    marker=b'''"${runner[@]}" -B - <<'PY'\n'''
    check(script.count(marker)==1 and script.endswith(b'\nPY\n)\n')
          and re.fullmatch('[0-9a-f]{64}',cid),'隔离核查入口异常')
    body=script.split(marker)[1].removesuffix(b'PY\n)\n')

    url = 'postgresql://sms_runtime@127.0.0.1:5432/sms_platform'
    data = replica_command([
        'docker', 'run', '--rm', '--pull=never', '-i', '--read-only', '--network', 'container:' + cid,
        '-w', '/app', '-e', 'TEST_POSTGRES_URL=' + url,
        '-e', 'STAFF_DOCUMENT_KEY=' + secrets.token_hex(32), '-e', 'EXTENSION_KEY=' + secrets.token_hex(32),
        '--entrypoint', 'sh', NEW, '-ec', 'export DATABASE_URL="$TEST_POSTGRES_URL"; exec python3 -B -',
    ], data=body)
    result=replica_command(['docker','exec','-i',cid,'psql','-XqAt','-v','ON_ERROR_STOP=1',
                            '-U','sms_runtime','-d',LIVE],
                           data=b'SET default_transaction_read_only=on;\n'+runtime_sql(0)+NO_WAITERS)
    check(result.strip()==b't','隔离副本存在未授予锁')
    data+=b'\n'+OFFLINE_LOCKS.encode()+b'\n'
    check_offline_output(data.decode().splitlines())
    atomic(out / 'modules.log', data)

def mail_snapshot(query):
    snapshot = query(b'\\set quiet false\n' + ref(TARGET, 'deploy/staff-snapshot.sql'), 'sms_runtime')
    check(re.fullmatch(rb'[0-9]+[|][0-9]+[|]0[|](?:[0-9]+[|]){3}[0-9]+\n[0-9a-f]{32}\n', snapshot),
            '邮件与授权计费摘要异常')
    return snapshot

def live(data, role='sms_user'):
    return sql(data, role=role)

def owner(data, role='sms_user'):
    # Only the declared installer can run with writes enabled.
    if role == 'sms_user' and isinstance(data, bytes) and any(
        sha(data) == SQL_PINS[m] and data == installer(m, TARGET) for m in MIGRATIONS
    ):
        return sql(data, write=True)
    return live(data, role)

def contracts(query, upgraded, *, rehearsal=False):
    rev=TARGET if upgraded else BASE
    v=versions(rev)
    for m in MODULES:
        if v.get(m):
            query(contract(m,rev),'sms_runtime')
    query(runtime_sql(0 if rehearsal else LIVE_DB_STATS[1]),'sms_runtime')
    if rehearsal:
        check(query(NO_WAITERS,'sms_runtime').strip()==b't','演练库存在未授予锁')
    rows=query(b"SELECT module,version FROM module_migrations ORDER BY module,version;",'sms_runtime').decode().splitlines()
    check(rows==[f'{m}|{i}' for m in sorted(v) for i in range(1,v[m]+1)],'模块版本异常')
    check(query(b"""SELECT to_regclass('payroll_periods') IS NULL AND to_regclass('payroll_entries') IS NULL
        AND to_regclass('payroll_daily_items') IS NULL;""",'sms_runtime').strip()==b't','旧工资表残留')

    if not rehearsal:
        verify_live_stats()

# Pin names, order and the least-privileged reader before any DDL.
def capture_schema(query):
    rows=query(b"""SELECT c.relname,has_table_privilege(current_user,c.oid,'SELECT'),
        string_agg(a.attname,',' ORDER BY a.attnum)
        FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
        WHERE c.relnamespace='public'::regnamespace AND c.relkind='r' AND a.attnum>0 AND NOT a.attisdropped
        GROUP BY c.oid,c.relname ORDER BY c.relname COLLATE "C";""",'sms_runtime')
    schema={}
    for row in rows.decode().splitlines():
        name,readable,cols=row.split('|')
        check(readable in ('t','f') and all(re.fullmatch(r'[a-zA-Z_]\w*',x) for x in [name,*cols.split(',')]),'字段异常')
        schema[name]=('sms_runtime' if readable=='t' else 'sms_user',cols.split(','))
    check({'users','module_migrations','email_records','sms_records'}<=schema.keys(),'历史表缺失')
    return schema

def excluded():
    before,after=versions(BASE),versions(TARGET)
    return {m:before[m] for m in MIGRATIONS if after[m]>before[m]}

def history(query, pre_schema, excluded_migrations):
    result=[]
    for role in ('sms_runtime','sms_user'):
        group=[n for n in sorted(pre_schema) if pre_schema[n][0]==role]
        if not group: continue
        statements=["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL TIME ZONE 'UTC';"]
        for name in group:
            cols=','.join(f'r."{c}"' for c in pre_schema[name][1])
            where=''
            if name=='module_migrations' and excluded_migrations:
                where=' WHERE NOT ('+' OR '.join(f"(module='{m}' AND version>{v})" for m,v in excluded_migrations.items())+')'
            statements.append(f"""SELECT count(*),encode(sha256(coalesce(string_agg(d,''::bytea ORDER BY d),
                ''::bytea)),'hex') FROM (SELECT sha256(record_send(ROW({cols}))) d FROM public."{name}" r{where}) hashes;""")
        rows=query(('\n'.join(statements)+'\nROLLBACK;').encode(),role).splitlines()
        check(len(rows)==len(group) and all(re.fullmatch(rb'\d+\|[0-9a-f]{64}',x) for x in rows),'历史摘要异常')
        result.extend(f'{role}|{name}|'.encode()+row for name,row in zip(group,rows))
    return b'\n'.join(result)+b'\n'+mail_snapshot(query)

def migrate(query, *, rehearsal, baseline=None):
    contracts(query,False,rehearsal=rehearsal)
    if baseline is None:
        schema=capture_schema(query)
        before=history(query,schema,{})
    else:
        schema,before=baseline
    stamp=None
    for _ in range(2 if rehearsal and MIGRATIONS else 1):
        for m in MIGRATIONS:
            data=installer(m,TARGET)
            check(sha(data)==SQL_PINS[m],'迁移摘要异常')
            query(data)
        contracts(query,True,rehearsal=rehearsal)
        post=capture_schema(query)
        check(schema.keys()<=post.keys() and (MIGRATIONS or schema.keys()==post.keys()),'表集合异常')
        for n in post.keys()-schema.keys():
            ok=query(f"""SELECT NOT EXISTS (SELECT 1 FROM public."{n}") AND
              NOT has_table_privilege('sms_runtime','public."{n}"','DELETE,TRUNCATE,REFERENCES,TRIGGER')
              AND NOT has_any_column_privilege('sms_runtime','public."{n}"','REFERENCES');""".encode(),'sms_user')
            check(ok.strip()==b't','新增表非空或越权')
        current=query(b'SELECT module,version,applied_at FROM module_migrations ORDER BY module,version;','sms_runtime')
        check(current and stamp in (None,current),'迁移登记不幂等')
        stamp=current
        check(history(query,schema,excluded())==before,'迁移导致历史数据变化')
    return sha(before)

def capacity():
    volumes=[Path(v['Source']) for v in inspect('sms-platform-db')[0]['Mounts']
             if v['Destination']=='/var/lib/postgresql/data']
    check(len(volumes)==1,'PG 数据卷异常')
    dirs=list((volumes[0]/'base').glob('[0-9]*'))
    check(dirs,'PG 数据目录异常')
    size=max(int(x.split()[0]) for x in run('du','-sk',*dirs).splitlines())*1024
    check(size>0 and min(shutil.disk_usage(p).free for p in [*volumes,BACKUP])>4*size+2**30,'数据库副本空间不足')

def frozen_oid(name):
    check(re.fullmatch('pre_'+TARGET[:7]+'_[0-9a-f]{12}',name),'副本名称异常')
    return sql(f"SELECT oid FROM pg_database WHERE datname='{name}' AND NOT datallowconn;",db='postgres').strip().decode()

def live_oid():
    oid=sql("SELECT oid FROM pg_database WHERE datname='sms_platform' AND datallowconn;",db='postgres').strip().decode()
    check(oid.isdigit(),'生产数据库身份异常')
    return oid

def verify_frozen(name, clone):
    check(clone['source'].isdigit() and clone['oid'].isdigit() and clone['source'] != clone['oid'],
            '副本 OID 异常')
    check(live_oid() == clone['source'], '生产库身份变化')
    check(frozen_oid(name) == clone['oid'] and dbmeta(name) == clone['meta'], '禁连副本身份或权限变化')

def freeze(name):
    capacity()
    check(not frozen_oid(name) and not dbmeta(name), '副本已存在')
    meta = dbmeta(LIVE)
    check(meta.startswith(b'sms_user|-1|') and meta.endswith(b'|0\n'), '数据库属主或独立配置需复核')
    wait_for(sessions, 30)
    admin(f'CREATE DATABASE {name} WITH TEMPLATE sms_platform OWNER sms_user ALLOW_CONNECTIONS false')
    if dbmeta(name) != meta:
        admin(f'GRANT CONNECT ON DATABASE {name} TO sms_runtime')
    oid = frozen_oid(name)
    check(oid.isdigit(), '未能锁定禁连副本')
    clone = dict(oid=oid, meta=meta, source=live_oid())
    verify_frozen(name, clone)
    return clone

def restore(name, clone):
    verify_frozen(name, clone)
    failed = name.replace('pre_', 'failed_', 1)
    check(not dbmeta(failed), '失败库命名冲突')
    mark('隔离失败库，恢复停写点数据库')
    wait_for(sessions, 40)
    # Both catalog renames commit together. No runtime is started on a failed restore.
    admin(f"""BEGIN;
        ALTER DATABASE sms_platform ALLOW_CONNECTIONS false;
        ALTER DATABASE sms_platform RENAME TO {failed};
        ALTER DATABASE {name} RENAME TO sms_platform;
        ALTER DATABASE sms_platform ALLOW_CONNECTIONS true;
        COMMIT""")
    check(sql(f"SELECT oid FROM pg_database WHERE datname='{failed}' AND NOT datallowconn;",
                  db='postgres').strip().decode() == clone['source'], '失败库禁连或身份异常')
    check(dbmeta(LIVE) == clone['meta'] and live_oid() == clone['oid'], '恢复库身份或权限异常')
    print('已恢复停写点数据库，保留禁连失败库供人工核对新增写入', failed)

# This module has a CLI, not a unittest class. Run against a fresh throwaway SQLite
# fixture on loopback in the networkless Chromium runner, never the live service.
VOICE_SMOKE = """
import sys, threading, secrets
from werkzeug.serving import make_server
import voice_test_util as fixture, test_voice_browser
a = fixture.setup_db()
password = secrets.token_hex(16)
with a.app.app_context():
    db = a.get_db()
    db.execute("UPDATE users SET password_hash=? WHERE role='admin'", (a.hash_password(password),))
    db.commit()
with make_server('127.0.0.1', 0, a.app, threaded=True) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sys.argv = ['test_voice_browser', '--url', 'http://127.0.0.1:%d' % server.server_port, '--password', password]
    try:
        sys.exit(test_voice_browser.main())
    finally:
        server.shutdown()
        fixture.teardown_db()
"""

CORE = """test_release_engine test_module_boundaries test_timezone_audit test_work_watch test_watch_accuracy test_watch_performance
test_user_archive test_agent_scope_regression test_filter_consistency test_voice_methods test_voice_reports_audit test_team_clock""".split()
PASSWORD = 'test_password_delivery_policy'
SKIPS = {'PostgreSQL snapshot only','requires PostgreSQL','checkout test requires git'}

def suites():
    names={Path(p).stem for p in tracked(TARGET) if re.fullmatch(r'tests/test_[^/]+\.py',p)}
    return {'passwords':[PASSWORD],
            'tests':sorted({n for n in names if n.endswith('policy') and n!=PASSWORD}|set(CORE)),
            'browser':sorted({n for n in names if n.endswith('browser') and n!='test_voice_browser'} |
                             {'test_user_filters','test_agent_sort','test_language_regression'})}

REPORTER = r"""
import sys, unittest, json
nonce,*modules=sys.argv[1:]
sys.argv=sys.argv[:1]
class Result(unittest.TextTestResult):
    def startTestRun(self):
        self.passed=[]
    def addSuccess(self,test):
        super().addSuccess(test)
        self.passed.append(test.id())
def ids(suite):
    for test in suite:
        if isinstance(test,unittest.TestSuite):
            yield from ids(test)
        else:
            yield test.id()
suite=unittest.defaultTestLoader.loadTestsFromNames(modules)
cases=list(ids(suite))
result=unittest.TextTestRunner(resultclass=Result,verbosity=2).run(suite)
report=dict(tests_run=result.testsRun,passed=result.passed,cases=cases,
    failures=[t.id() for t,_ in result.failures+result.expectedFailures],
    errors=[t.id() for t,_ in result.errors],skipped=[[t.id(),s] for t,s in result.skipped],
    unexpected_successes=[t.id() for t in result.unexpectedSuccesses])
sys.stdout.flush()
sys.stderr.flush()
print('\n__RELEASE_REPORT_'+nonce+'__:'+json.dumps(report),flush=True)
sys.exit(not result.wasSuccessful())
"""

def validate_report(log,nonce,kind,modules):
    prefix='__RELEASE_REPORT_'+nonce+'__:'
    lines=[s for s in log.splitlines() if s.startswith('__RELEASE_REPORT_')]
    check(len(lines)==1 and lines[0].startswith(prefix),'报告缺失、重复或 nonce 不符')
    try:
        r=json.loads(lines[0][len(prefix):])
    except ValueError as err:
        raise RuntimeError('JSON 报告异常') from err
    check(isinstance(r,dict) and {'cases','tests_run','passed','skipped','failures','errors','unexpected_successes'}<=r.keys(),'报告字段缺失')
    check(all(r[k]==[] for k in ('errors','failures','unexpected_successes')),'单测失败')
    passed,skips,cases=r['passed'],r['skipped'],r['cases']
    check(isinstance(passed,list) and isinstance(skips,list) and type(r['tests_run']) is int
          and r['tests_run']==len(cases)==len(set(cases))>0
          and sorted(cases)==sorted(passed+[i for i,_ in skips]),'用例统计异常')
    check(not skips or (kind=='tests' and len(skips)<=3 and all(s in SKIPS for _,s in skips)),'跳过异常')
    check(set(modules)=={i.split('.')[0] for i in passed},'必跑模块缺失')
    engines={'test_postgres','test_sqlite'}
    pairs={i.rsplit('.',1)[0] for i in cases if i.split('.')[-1] in engines}
    # These PostgreSQL-only classes explicitly disable their inherited SQLite stub.
    pg_only={'test_filter_consistency.SnapshotTest':'PostgreSQL snapshot only',
             'test_voice_reports_audit.VoiceAudit':'requires PostgreSQL'}
    for cls,reason in pg_only.items():
        if [cls+'.test_sqlite',reason] in skips and cls+'.test_postgres' in passed:
            pairs.discard(cls)
    if kind=='passwords':
        pairs.update(PASSWORD+'.'+c for c in ('Delivery','StaffPasswords'))
        check(len(passed)>=4,'改密专项不完整')
    for cls in pairs:
        check(all(cls+'.'+e in passed for e in engines),'双引擎未通过 '+cls)
    if kind=='browser':
        check(log.splitlines().count('VOICE_SMOKE_OK=1')==1 and re.search(r'(?m)^=> [1-9]\d* passed, 0 failed$',log),'Voice smoke 失败')
    return dict(total=len(cases),passed=len(passed),skipped=skips)

def validate_js(log):
    counts={}
    for k in ('tests','pass','fail','cancelled','skipped','todo'):
        rows=re.findall(r'(?m)^# '+k+r' (\d+)$',log)
        check(len(rows)==1,'Node 汇总异常 '+k)
        counts[k]=int(rows[0])
    check(counts['tests']==counts['pass']>0 and not any(counts[k] for k in ('fail','cancelled','skipped','todo'))
          and not re.search(r'(?m)^not ok\b',log),'JS 测试失败')
    return counts['pass']

DOCKER=['docker','run','--rm','--pull=never']
OFFLINE=[*DOCKER,'--network','none']
ENV=['-e','APP_ENVIRONMENT=test','-e','ENABLE_IN_PROCESS_WORKERS=0','-e','AWS_EC2_METADATA_DISABLED=true','-e','PYTHONPATH=.:tests']
NODE='node:22-alpine'

@contextmanager
def postgres(image,*args,user='postgres'):
    cid=run(*OFFLINE,'-d','-e','POSTGRES_HOST_AUTH_METHOD=trust','-e','POSTGRES_USER='+user,*args,image).decode().strip()
    check(re.fullmatch('[0-9a-f]{64}',cid),'临时 PG 标识异常')
    try:
        cfg=inspect(cid)[0]['HostConfig']
        check(cfg['NetworkMode']=='none' and not cfg['Binds'] and not cfg['PortBindings'],'副本隔离异常')
        wait_for(lambda: run('docker','exec',cid,'pg_isready','-h','127.0.0.1','-U',user) is not None,90)
        yield cid
    finally:
        subprocess.run(['docker','rm','-fv',cid],timeout=60,check=True,stdout=subprocess.DEVNULL)

def logged(name,*cmd,data=None):
    mark(name)
    path=D/(name+'.log')
    with path.open('xb') as log:
        subprocess.run(cmd,input=data,stdout=log,stderr=subprocess.STDOUT,timeout=1800,check=True)
    return path.read_text()

def sources(suffix):
    return sorted(p for p in tracked(TARGET) if p.endswith(suffix))

def qa_syntax():
    js=sources('.js')
    syntax=logged('syntax',*OFFLINE,'--read-only','-v',f'{D}/src:/src:ro','-w','/src',NODE,'sh','-ec',
                  'for f do node --input-type=module --check < "$f"; echo "$f"; done','syntax',*js)
    check(syntax.splitlines()==js,'JS 语法清单')
    py=sources('.py')
    compiled=logged('python-syntax',*OFFLINE,'--read-only','-w','/app','--entrypoint','python3',NEW,'-IB','-c',
                    'import sys\nfor p in sys.argv[1:]:\n compile(open(p,"rb").read(),p,"exec")\n print(p)',*py)
    check(compiled.splitlines()==py,'Python 语法清单')

def qa(nonce):
    archive=run(*OFFLINE,'--read-only','-i','-w','/app','--entrypoint','tar',NEW,'-cf','-','--null','-T','-',
                data=b''.join(p.encode()+b'\0' for p in sorted(image_files())),timeout=300)
    qa_syntax()
    validate_js(logged('js-tests',*OFFLINE,'-i','-w','/qa',NODE,'sh','-ec','tar -xf - && node --test tests/*.js',data=archive))
    for kind,modules in suites().items():
        args=[REPORTER,nonce,*modules]
        if kind=='browser':
            log=logged(kind,*OFFLINE,'--cpus','1','--memory','4g','--shm-size','1g','-i',*ENV,'-w','/qa',
                       '--entrypoint','sh',QA,'-ec','tar -xf -; python3 -B -c "$1"; echo VOICE_SMOKE_OK=1; shift; exec python3 -Bu -c "$@"',
                       'qa',VOICE_SMOKE,*args,data=archive)
        else:
            with postgres('postgres:16-alpine','--memory','1536m','--cpus','0.6','--tmpfs','/var/lib/postgresql/data:rw,size=1024m') as cid:
                log=logged(kind,*DOCKER,'--network','container:'+cid,'--memory','768m','--cpus','1',*ENV,
                           '-w','/app','-e','TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5432/postgres',
                           '--entrypoint','python3',NEW,'-Bu','-c',*args)
        validate_report(log,nonce,kind,modules)

@lru_cache(None)
def target_files():
    files = {}
    with tarfile.open(fileobj=io.BytesIO(git('archive', TARGET))) as archive:
        for item in archive:
            if item.isdir():
                continue
            check(item.isfile(), '目标存在特殊文件')
            files[item.name] = sha(archive.extractfile(item).read())
    check(files.keys()==tracked(TARGET),'Git 归档缺失')
    if 'ses_feedback.py' in CHANGES:
        check(files.get('ses_feedback.py')==SES,'SES 目标与宿主补丁不一致，禁止覆盖')
    files['ses_feedback.py'] = SES
    return files

def image_path(path):
    return path != '.dockerignore' and not path.startswith('.github/')

def image_files():
    return {p:digest for p,digest in target_files().items() if image_path(p)}

def manifest():
    return ''.join(f'{digest}  {name}\n' for name,digest in sorted(image_files().items())).encode()

def verify_image():
    for tag, image in zip(tags(), (NEW, OLD)):
        check(run('docker','image','inspect','-f','{{.Id}}',tag).decode().strip()==image,'镜像标签变化')
    if retired():
        run('docker','run','--rm','--read-only','--network','none','--pull=never',
          '-w','/app','--entrypoint','sh',NEW,'-ec',
          'for f do test ! -e "$f" && test ! -L "$f" || exit 1; done','retired',*retired())
    data = manifest()
    check((D / 'manifest.sha256').read_bytes() == data, '目标清单变化')
    run(*OFFLINE,'--read-only','-i','-w','/app','--entrypoint','sha256sum',NEW,'-c','-',data=data)

def replica_command(cmd,*,data=None,stdin=None):
    return subprocess.run(cmd,input=data,stdin=stdin,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          timeout=1200,check=True).stdout

def rehearse(digest):
    image=inspect('sms-platform-db')[0]['Image']
    with postgres(image,'--memory','896m','--cpus','0.75','--shm-size','128m','--log-driver','none',
                  '-e','POSTGRES_DB='+LIVE,user='sms_user') as cid:
        base=['docker','exec','-i',cid]
        def query(data,role='sms_user'):
            if role=='sms_runtime':
                data=b'SET default_transaction_read_only=on;\n'+data
            return replica_command([*base,'psql','-XqAt','-v','ON_ERROR_STOP=1','-v','quiet=false',
                                    '-U',role,'-d',LIVE],data=data)
        pg=query(b'SHOW server_version_num;').decode().strip()
        check(re.fullmatch('16[0-9]{4}',pg),'要求 PG16')
        query(b'CREATE ROLE sms_runtime LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;')
        with (D/'before.dump').open('rb') as dump:
            replica_command([*base,'pg_restore','--exit-on-error','-U','sms_user','-d',LIVE],stdin=dump)
        fingerprint=migrate(query,rehearsal=True)
        offline_modules(cid,D)
        record=dict(image=NEW,dump=digest,pg=pg,versions=versions(TARGET),baseline=versions(BASE),
                    migration=[SQL_PINS[m] for m in MIGRATIONS]*2,history=fingerprint,mail_billing=sha(mail_snapshot(query)))
        atomic(D/'rehearsal.json',json.dumps(record,sort_keys=True).encode())

def receipt(original,mx,nonce):
    check_private(D,0o700)
    check(not os.path.lexists(D/'switch-used'),'已消费证据')
    verify_image()
    fast=OPTIONS['fast_code']
    names=['manifest.sha256','syntax.log','python-syntax.log','build.log']
    if not fast:
        names.extend(['js-tests.log','tests.log','passwords.log','browser.log','modules.log',
                      'rehearsal.json','before.dump.sha256','before.dump'])
    files={}
    for name in names:
        p=D/name
        check_private(p,0o600)
        files[name]=run('sha256sum',p,timeout=300).split()[0].decode()
    for name,ext in [('syntax.log','.js'),('python-syntax.log','.py')]:
        check((D/name).read_text().splitlines()==sources(ext),'语法清单变化')
    if fast:
        check(not MIGRATIONS and versions(BASE)==versions(TARGET),'快速发布不能迁移')
        tests={'mode':'fast_code','ci_run_id':OPTIONS['ci_run_id']}
        r=None
    else:
        dump=D/'before.dump'
        check(0<=time.time()-dump.stat().st_mtime<=86400 and
              (D/'before.dump.sha256').read_text().split()[0]==files['before.dump'],'备份过期或变化')
        tests={'js':validate_js((D/'js-tests.log').read_text())}
        for kind,modules in suites().items():
            tests[kind]=validate_report((D/(kind+'.log')).read_text(),nonce,kind,modules)
        check_offline_output((D/'modules.log').read_text().splitlines())
        r=json.loads((D/'rehearsal.json').read_bytes())
        check(r['image']==NEW and r['versions']==versions(TARGET) and r['baseline']==versions(BASE)
              and r['dump']==files['before.dump'] and r['migration']==[SQL_PINS[m] for m in MIGRATIONS]*2
              and re.fullmatch('16[0-9]{4}',r['pg']) and all(re.fullmatch('[a-f0-9]{64}',r[k]) for k in ('history','mail_billing')),
              '演练证据异常')
    return dict(EVIDENCE_OK=1,base=BASE,target=TARGET,script=sha(Path(__file__).read_bytes()),image=NEW,
                rollback=OLD,previous=PREVIOUS.name,previous_hash=PREVIOUS_HASH,options=OPTIONS,sql=SQL_PINS,
                directory=D.name,tests=tests,nonce=nonce,files=files,rehearsal=r,mx=sha(mx),ses=SES,
                protected={k:sha(v) for k,v in original.items()})

def evidence(original,mx,reuse=False):
    global D,NEW
    saved=read_signed(RECEIPT)
    check(re.fullmatch(PREFIX+'[a-z0-9_]{8}',saved['directory']) and
          re.fullmatch('sha256:[a-f0-9]{64}',saved['image']) and saved['image']!=OLD,'候选清单异常')
    D,NEW=BACKUP/saved['directory'],saved['image']
    check_private(D,0o700)
    check(not os.path.lexists(D/'switch-used'),'禁止重放')
    check(type(saved.get('EVIDENCE_OK')) is int and saved['EVIDENCE_OK']==1
          and saved.get('script')==sha(Path(__file__).read_bytes()),'证据标志或发布引擎摘要不符')
    validate_options(saved.get('options'))
    if reuse:
        check(saved['target']==TARGET and saved['base']==BASE and saved['rollback']==OLD and saved['options']==OPTIONS
              and saved['ses']==SES,'复用候选不符')
        verify_image()
    else:
        check(saved==receipt(original,mx,saved['nonce']),'签名证据或配置变化')
    if not reuse: print('签名及候选证据复验通过',TARGET,NEW,D)

def prepare(reuse):
    global D,NEW
    fast=OPTIONS['fast_code']
    for image in ((NODE,) if fast else ('postgres:16-alpine',NODE,QA)):
        run('docker','image','inspect',image)
    capacity()
    original,mx=config(),mx_digest(True)
    running=healthy(OLD)
    ports()
    # No exec against production during preparation. Verify the common immutable image.
    overlay=run(*OFFLINE,'--read-only','--entrypoint','sha256sum',OLD,'/app/ses_feedback.py')
    check(overlay.split()[0].decode()==SES,'基线镜像 SES 与宿主不一致')
    if reuse: evidence(original,mx,True)
    D=Path(tempfile.mkdtemp(dir=BACKUP,prefix=PREFIX))
    print('演练目录',D)
    if not fast:
        digest=keep_backup(D)
        os.close(fds.pop())
    src=D/'src'
    src.mkdir()
    target_files()  # Reject special archive entries before extraction.
    run('tar','-x','-C',src,data=git('archive',TARGET))
    if 'ses_feedback.py' not in CHANGES:
        (src/'ses_feedback.py').write_bytes(original['ses_feedback.py'])
    tag,rollback_tag=tags()
    run('docker','tag',OLD,rollback_tag)
    if reuse:
        run('docker','tag',NEW,tag)
        atomic(D/'build.log',NEW.encode())
    else:
        recipe=f'FROM {rollback_tag}\nWORKDIR /app\nCOPY . /app/\n'
        if retired(): recipe+='RUN '+json.dumps(['rm','-f','--',*retired()])+'\n'
        logged('build','docker','build','--network','none','--pull=false','-t',tag,'-f','-',src,data=recipe.encode())
        NEW=run('docker','image','inspect','-f','{{.Id}}',tag).decode().strip()
    check(re.fullmatch('sha256:[0-9a-f]{64}',NEW) and OLD!=NEW,'镜像异常')
    atomic(D/'manifest.sha256',manifest())
    verify_image()
    nonce=secrets.token_hex(24)
    if fast:
        qa_syntax()
    else:
        qa(nonce)
        rehearse(digest)
    payload=receipt(original,mx,nonce)
    workspace()
    bind_old()
    ports()
    check(config()==original and healthy(OLD)==running and mx_digest(True)==mx,'演练期间线上状态变化')
    atomic(RECEIPT,json.dumps(sign(payload,RECEIPT),sort_keys=True).encode())
    check(read_signed(RECEIPT)==payload,'收据回读不符')
    print('EVIDENCE_OK=1',TARGET,NEW,D,RECEIPT,payload['tests'])

def guarded_snapshot():
    # staff-snapshot.sql quiet=true checks sessions, heartbeat, pending and 15-minute SMS queue.
    if OPTIONS.get('allow_active_switch'):
        sms_idle=sql("""SELECT NOT EXISTS (SELECT FROM sms_records WHERE status='pending'
            OR (status='scheduled' AND (scheduled_at IS NULL OR scheduled_at<=now()+interval '15 minutes')));""")
        check(sms_idle==b't\n','存在待发或15分钟内定时短信')
        print('已授权跳过员工会话和心跳检查，短信队列空闲')
        return snapshot(False)
    return snapshot(True)

def verify_after_open(original, frozen):
    post_snap = snapshot(False)
    check(git('rev-parse', 'HEAD').strip() == TARGET.encode() and config() == original
          and post_snap.splitlines()[0] == frozen.splitlines()[0], '开放后版本或摘要变化')
    if post_snap != frozen:
        check(OPTIONS['allow_active_switch'], '开放后版本或摘要变化')
        print('警告：业务时段开放流量后账号或权限摘要变化，保留已上线版本，请复核')

def health(image,mx,isolated=False):
    healthy(image,isolated)
    check(mx_digest()==mx,'MX 凭据变化')
    for name in FOUR[:3]:
        check(run('docker','exec',name,'sha256sum',MX)==mx,'MX 挂载变化')
        check(run('docker','exec',name,'sha256sum','/app/ses_feedback.py').split()[0].decode()==SES,'SES 补丁变化')
    ports(isolated)
    check(panel(),'HTTPS')
    nginx()

def ready():
    wait_for(lambda:all(c['State']['Running'] for c in inspect(WORKER,WATCH)))

def pause():
    system('stop',TIMER)
    wait_for(lambda:system('show','sms-infinity.service','-p','ActiveState','--value') in (b'inactive',b'failed'),480)

class WebTiming:
    """Monotonic stop-to-HTTPS intervals. A failed closed switch stays one interval."""
    def __init__(self):
        self.start = None
        self.intervals = []

    def stop(self):
        if self.start is None:
            self.start = clock()

    def ready(self):
        elapsed = clock() - self.start
        self.intervals.append(elapsed)
        self.start = None
        print('Web 第',len(self.intervals),'段中断秒数',round(elapsed,1))

    def total(self):
        pending = 0 if self.start is None else clock() - self.start
        return sum(self.intervals) + pending

# Do not retain raw SQL, messages, URL parameters, file paths or provider responses.
_HEADER = re.compile(rb'^\s*(?:\[\d[\dT :,./+\-Z]*\]\s*|\d{4}-\d\d-\d\d[ T][\d:,.\-+Z]+\s+)?'
                     rb'(?:\[\d+\]\s*)?\[?(ERROR|CRITICAL|FATAL|WARNING|INFO|DEBUG|alert|emerg|ALERT|EMERG)\b\]?\s*')
_FATAL = re.compile(rb'^(?:Worker failed to boot\b|Booting worker\b.*\bfailed\b|WORKER TIMEOUT\b)',re.I)
_PROXY = re.compile(rb'^(?:\d{4}/\d\d/\d\d \d\d:\d\d:\d\d |nginx: )?\[(?:emerg|alert|crit)\]|'
                    rb'\bno live upstreams\b|\bupstream (?:timed out|prematurely closed|sent invalid|sent too big)|'
                    rb'\b(?:connect\(\) failed|recv\(\) failed|send\(\) failed|connection reset by peer).*\bupstream\b',re.I)
_STRICT = [rb'Traceback',rb'deadlock|lock timeout|could not obtain lock|BlockingIOError',
           rb'permission denied|insufficientprivilege',rb'psycopg2\.|database error|OperationalError']

def classify(name,logs):
    if name==NG:
        errors=sum(bool(_PROXY.search(re.split(rb', (?:client|server|request|referrer):',line,1)[0]))
                   for line in logs.splitlines())
        return {'upstream':errors} if errors else {}
    counts=[len(re.findall(p,logs,re.I)) for p in _STRICT]
    levels=[]
    for line in logs.splitlines():
        match=_HEADER.match(line)
        level=match[1].decode().upper() if match else ''
        if _FATAL.match(line[match.end():] if match else line.lstrip()):
            levels.append('worker-fatal')
        elif level in ('ERROR','CRITICAL','FATAL','ALERT','EMERG'):
            levels.append(level)
    if not (any(counts) or levels): return {}
    states=re.findall(rb'\bSQLSTATE[ :=]+(57014|40P01|55P03|42501|42P01|42703|23505|25P02|40001)\b',logs)
    return dict(counts=counts,errors=len(levels),events=levels[:32],sqlstates=sorted({x.decode() for x in states}))

def healthy(image,isolated=False):
    active(*SERVICES)
    if not isolated: active(TIMER,'sms-verified-backup.timer')
    items=inspect(*FOUR[:3],NG)
    check(all(c['Image']==image for c in items[:3]) and all(c['State']['Running'] and
          not c['State']['OOMKilled'] and not c['RestartCount'] for c in items),'容器状态异常')
    cfg=json.loads(run(*DC,'config','--format','json'))
    env=cfg['services']['app']['environment']
    guard['compare'](items[:3],env,guard['mount_plan'](cfg))
    check(env['SMS_DB_MODE']=='runtime' and env['ENABLE_IN_PROCESS_WORKERS']=='0','运行模式变化')
    check(env.get('SES_MX_FEEDBACK_TOPIC') and env.get('SES_FEEDBACK_TOPICS')
          and env.get('MAIL_REQUIRE_PERMISSION','').lower() in ('1','on','true','yes'),'邮件保护配置异常')
    check(env.get('STAFF_OSS_REGION')=='na-south-1' and
          env.get('STAFF_OSS_ENDPOINT','').removeprefix('https://').rstrip('/')=='oss-na-south-1-internal.aliyuncs.com','OSS 地域异常')
    check(all(env.get('STAFF_OSS_'+k) for k in ('REGION','ENDPOINT','ACCESS_KEY_ID','ACCESS_KEY_SECRET','BUCKET')),'OSS 配置缺失')
    return [i['Id'] for i in items]+[system('show',u,'-p','NRestarts','--value') for u in SERVICES]

def observe(out,since):
    mark('60 秒稳定性复核')
    failures={}
    failed=True
    try:
        ids=healthy(NEW)
        until=clock()+60
        while True:
            check(healthy(NEW)==ids and panel(),'观察期服务变化')
            if clock()>=until: break
            time.sleep(min(8,max(0,until-clock())))
        failed=False
    finally:
        timeout=5 if failed else 120
        for name in FOUR:
            try:
                logs=run('docker','logs','--since',since,name,stderr_only=name==NG,timeout=timeout) if name in (APP,NG) else run(
                    'journalctl','-u',SERVICES[0 if name==WORKER else 1],'--since','@'+since,'--no-pager','-o','cat',timeout=timeout)
                if summary:=classify(name,logs):
                    failures[name]=summary
                    atomic(out/'errors.json',json.dumps(dict(target=TARGET,services=failures)).encode())
            except BaseException:
                if not failed: raise
                print('观察期异常，无法补采脱敏日志',name)
    check(not failures,'日志复核出现异常')
    verify_live_stats()

def gate(reserve):
    window(reserve)
    idle()
    workspace()
    ok=sql("""SELECT current_database()='sms_platform' AND current_user='sms_user'
      AND current_setting('server_version_num')::int BETWEEN 160000 AND 169999
      AND pg_get_userbyid(datdba)=current_user AND NOT EXISTS(SELECT FROM pg_index WHERE NOT indisvalid)
      FROM pg_database WHERE datname=current_database();""")
    check(ok==b't\n','数据库版本、属主或索引异常')
    check(sql("""SELECT NOT EXISTS (SELECT FROM pg_locks WHERE NOT granted
              AND waitstart < clock_timestamp() - interval '5 seconds');""").strip()==b't','存在超过 5 秒的锁等待')
    verify_live_stats()
    return guarded_snapshot()

def panel():
    return run('docker','exec',NG,'curl','--noproxy','*','-kfSs','--max-time','6',
               '-o','/dev/null','-w','%{http_code}','https://127.0.0.1/panel')==b'200' and b'js/app.js' in https()

def isolated(image,mx,revision):
    health(image,mx,True)
    contracts(live,revision==TARGET)
    dbcheck(revision==TARGET)
    verify_https(revision)

def check_rendered(conf, revision, domain):
    # Compare the actual server block loaded by nginx, including the baseline on rollback.
    check(revision in (BASE, TARGET) and re.fullmatch(r'[a-zA-Z0-9.-]+', domain), 'Nginx 域名异常')
    check({'~*^[^:]+:/apply/ 0;', '~*^[^:]+:/api/staff/apply/ 0;'} <=
          {line.strip() for line in conf.splitlines()},'邀请日志过滤异常')
    template = ref(revision, NG_TEMPLATE).decode()
    expected = template.replace('${DOMAIN}', domain).replace('$DOMAIN', domain)
    marker = '# configuration file /etc/nginx/conf.d/default.conf:\n'
    check(conf.count(marker) == 1 and
            conf.split(marker)[1].split('\n# configuration file ')[0].strip() == expected.strip(),
            'Nginx 实际渲染与版本不符')
    for path,size in (('/apply/',None),('/api/staff/apply/','12m'),('/api/staff/capture/','2112k')):
        blocks=re.findall(r'(?m)^\s*location\s+\^~\s+'+path+r'\s*\{([^{}]*)\}',conf)
        check(len(blocks)==1 and re.search(r'(?m)^\s*access_log\s+off;',blocks[0]),'日志保护异常 '+path)
        if size:
            check(re.search(r'(?m)^\s*client_max_body_size\s+'+size+';',blocks[0]),'上传限制异常 '+path)
    check('client_body_buffer_size 2112k;' in blocks[0] and
          '~*^[^:]+:/(api/staff/)?capture/ 0;' in {line.strip() for line in conf.splitlines()},'实拍缓冲或日志异常')

def verify_https(revision):
    check(Path(NG_TEMPLATE).read_bytes() == ref(revision, NG_TEMPLATE), '本地 Nginx 模板变化')
    nginx()
    domain = run('docker', 'exec', NG, 'printenv', 'DOMAIN').decode().strip()
    check_rendered(run('docker', 'exec', NG, 'nginx', '-T').decode(), revision, domain)
    check(panel(), 'HTTPS /panel 异常')
    for url, mode in [('/panel', 'panel'), ('/empleado', 'employee')]:
        data = run('docker', 'exec', NG, 'curl', '--noproxy', '*', '-kfSs', '--max-time', '6',
                     '-w', '\n%{http_code}', 'https://127.0.0.1' + url)
        check(data.endswith(b'\n200') and b'js/app.js' in data and
                f'data-portal="{mode}"'.encode() in data, '登录入口隔离异常 ' + url)
    for path in sorted(probes()):
        if path not in tracked(revision):
            code = run('docker', 'exec', NG, 'curl', '--noproxy', '*', '-ksS', '--max-time', '6',
                         '-o', '/dev/null', '-w', '%{http_code}', 'https://127.0.0.1/' + path)
            check(code == b'404', '静态资源未移除')
            continue
        check(https('/' + path) == ref(revision, path), '静态文件不符 ' + path)
    print('HTTPS 静态资源、双登录入口及 capture 保护通过', revision[:7])

def isolate(image, mx, revision, proxy, nginx):
    global NG
    # Use a disposable listener with the same mounts and no published ports.
    # Production nginx stays stopped, preserving its ID and port bindings.
    networks = inspect(APP)[0]['NetworkSettings']['Networks']
    check(len(networks) == 1 and not {'host', 'none', 'bridge'}.intersection(networks), '应用网络异常')
    original = NG
    run('docker', 'run', '--rm', '--pull=never', '-d', '--name', proxy,
          '--network', next(iter(networks)), '--volumes-from', original + ':ro',
          '-e', 'DOMAIN=' + nginx['environment']['DOMAIN'], '-e', 'NGINX_ENVSUBST_FILTER=^DOMAIN$',
          nginx['image'])
    try:
        NG = proxy
        wait_for(panel)
        isolated(image, mx, revision)
        verify_live_stats()
    finally:
        NG = original
        end_maintenance(proxy)

def maintenance(out, cfg, image, name):
    # Standalone TLS responder with no upstream, application mounts or access log.
    domain = cfg['environment']['DOMAIN']
    check(re.fullmatch('[A-Za-z0-9.-]+', domain) and '..' not in domain, '维护页域名无效')
    config = out / 'maintenance.conf'
    atomic(config, f"""events {{}}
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
    run('docker', 'run', '--pull=never', '--rm', '-d', '--name', name,
          '-p', '80:80', '-p', '443:443', '-v', '/etc/letsencrypt:/etc/letsencrypt:ro',
          '-v', f'{config}:/maintenance.conf:ro', '--entrypoint', 'nginx', image,
          '-c', '/maintenance.conf', '-g', 'daemon off;')
    wait_for(lambda: run('docker','exec',name,'curl','--noproxy','*','-ksS','-o','/dev/null',
                             '-w','%{http_code}','https://127.0.0.1/panel') == b'503', 15)

def end_maintenance(name):
    if name in run('docker','ps','-a','--format','{{.Names}}').decode().splitlines():
        run('docker','stop','-t','5',name)

def public(timing, revision, nginx_id):
    check(inspect(NG)[0]['Id'] == nginx_id, 'Nginx 容器身份变化')
    run('docker', 'start', nginx_id)
    wait_for(lambda: run('docker', 'port', NG, '443/tcp').strip() and panel())
    timing.ready()
    verify_https(revision)

def ports(isolated=False):
    for name in (*FOUR[:3], 'sms-platform-db'):
        check(not run('docker', 'port', name), '非预期端口暴露')
    if isolated:
        check(not run('docker','port',NG),'隔离阶段端口暴露')
        return
    bindings = inspect(NG)[0]['HostConfig']['PortBindings']
    check(set(bindings) == {'80/tcp', '443/tcp'} and all(
        entries and all(e['HostPort'] == port.split('/')[0] for e in entries)
        for port, entries in bindings.items()),
            'Nginx 端口异常')

def probes():
    return (set(STATIC_PROBES)&(tracked(BASE)|tracked(TARGET)))|{p for p in CHANGES if p.startswith('static/')}

def verify_target():
    files=image_files()
    paths=tracked(TARGET)
    for p in sorted(CHANGES):
        if p in paths:
            digest=sha(ref(TARGET,p))
            check(sha(Path(p).read_bytes())==digest,'工作树不符 '+p)
            if p in files:
                check(run('docker','exec',APP,'sha256sum','/app/'+p).split()[0].decode()==files[p]==digest,'镜像不符 '+p)
        else:
            check(not os.path.lexists(p),'已删除文件残留')
            if image_path(p):
                run('docker','exec',APP,'sh','-ec','test ! -e "$1" && test ! -L "$1"','check','/app/'+p)
    contracts(live,True)
    dbcheck(True)
    verify_live_stats()

# The optional clone is the rollback boundary. No clone means no database rename.
def switch(out, baseline, original, mx, online, timing):
    ports()
    nginx = inspect(NG)[0]
    cfg = json.loads(run(*DC, 'config', '--format', 'json'))['services']['nginx']
    nginx_image = nginx['Image']
    check(nginx_image == run('docker', 'image', 'inspect', '-f', '{{.Id}}', cfg['image']).decode().strip(),
            'Nginx 标签漂移')
    cfg = dict(cfg, image=nginx_image)
    name = 'pre_' + TARGET[:7] + '_' + secrets.token_hex(6)
    page = 'maintenance-' + name
    proxy = 'probe-' + name
    clone = None
    down = False
    opened = False
    try:
        mark('暂停 Infinity 并复核门禁')
        pause()
        verify_image()
        check(gate(900) == online and config() == original, '停服前摘要变化')
        bind_old()
        mark('切换至维护页')
        down = True
        timing.stop()
        run(*DC, 'stop', '-t', '40', 'nginx')
        maintenance(out, cfg, nginx_image, page)
        mark('停止后台')
        system('stop', *SERVICES)
        running=run('docker','ps','--format','{{.Names}}').decode().splitlines()
        check(not set(FOUR[1:3]).intersection(running),'后台未停止')

        check(gate(900) == online, '停后台后摘要变化')
        mark('停止 Web 并确认无数据库会话')
        run(*DC, 'stop', '-t', '40', 'app')
        wait_for(sessions, 30)
        frozen = gate(600)
        check(frozen == online and config() == original, '停写点配置变化')
        atomic(out / 'frozen.snapshot', frozen)
        mark('锁定停写点历史摘要')
        schema = capture_schema(live)
        before = history(live, schema, {})
        frozen_history = sha(before)
        atomic(out / 'history.sha256', frozen_history.encode())
        window(600)
        if MIGRATIONS:
            clone = freeze(name)
            atomic(out / 'clone.json', json.dumps(dict(name=name,oid=clone['oid'],source=clone['source'])).encode())
        check(migrate(owner, rehearsal=False, baseline=(schema,before)) == frozen_history, '停写点历史摘要变化')
        mark('快进并隔离验收')
        git('merge', '--ff-only', TARGET)
        permissions()
        since = str(int(time.time()))
        start_web(NEW)
        verify_target()
        if clone: verify_frozen(name, clone)
        git('diff', '--quiet', TARGET, '--', '.', ':!ses_feedback.py')
        check(git('rev-parse', 'HEAD').strip() == TARGET.encode() and config() == original
                and guarded_snapshot() == frozen, '开放前版本或摘要变化')
        check(sha(history(live, schema, excluded())) == frozen_history, '开放前历史摘要变化')
        idle()
        window(300)
        atomic(out / 'writers-starting', (TARGET + '\n').encode())
        system('start', *SERVICES)
        ready()
        isolate(NEW, mx, TARGET, proxy, cfg)
        if clone: verify_frozen(name, clone)
        check(guarded_snapshot() == frozen and config() == original, '开放流量前摘要变化')
        mark('开放公网入口')
        end_maintenance(page)
        public(timing, TARGET, nginx['Id'])
        opened = True
        system('start', TIMER)
        ports()
        health(NEW, mx)
        verify(TARGET, baseline)
        verify_target()
        observe(out, since)
        health(NEW, mx)
        verify_https(TARGET)
        if clone: verify_frozen(name, clone)
        ports()
        verify_after_open(original, frozen)
        verify_live_stats()
        print('发布通过', TARGET, '保留禁连副本', name if clone else '无迁移')
    except BaseException:
        global rollback
        rollback = True
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        print('发布失败阶段', phase)
        mark('发布失败，停写恢复基线')
        if down:
            timing.stop()
            run(*DC, 'stop', '-t', '40', 'nginx')
            pause()
            system('stop', *SERVICES)
            run(*DC, 'stop', '-t', '40', 'app')
            end_maintenance(proxy)
            if clone is not None:
                # Restore the pre-DDL clone even if the installer response was lost.
                wait_for(sessions, 40)
                restore(name, clone)
                anchor_restored_stats(clone)
                contracts(live, False)
                check(sha(history(live, schema, {})) == frozen_history, '恢复库历史摘要不符，保持停服')
                check(snapshot(False) == frozen, '恢复库摘要不一致，保持停服')
            else:
                wait_for(sessions, 40)
                anchor_rollback_stats()
            check(config() == original, '配置已被外部修改')
            head = git('rev-parse', 'HEAD').decode().strip()
            check(head in (BASE, TARGET), '外部版本变化')
            if head == TARGET:
                git('status', '--short', '--untracked-files=no')
                git('reset', '--keep', BASE)
            workspace()
            permissions()
            start_web(OLD)
            system('start', *SERVICES)
            ready()
            isolate(OLD, mx, BASE, proxy, cfg)
            end_maintenance(page)
            public(timing, BASE, nginx['Id'])
        system('start', TIMER)
        health(OLD, mx)
        verify(BASE, baseline)
        dbcheck()
        ports()
        bind_old()
        contracts(live, False)
        restored=snapshot(False)
        if clone is not None or not opened:
            check(restored==online,'恢复后邮件或授权计费摘要变化')
        elif restored!=online:
            print('警告：纯代码发布开放流量后摘要变化，保留线上写入，请复核')
        print('基线恢复通过', BASE)
        raise

# CLI options are signed during preparation. Later modes accept only a receipt.
def parse_args(argv):
    p=argparse.ArgumentParser(allow_abbrev=False)
    modes=p.add_mutually_exclusive_group(required=True)
    modes.add_argument('--prepare',action='store_true')
    modes.add_argument('--switch',action='store_true')
    modes.add_argument('--check-only','--check-evidence',action='store_true')
    modes.add_argument('--bootstrap-baseline',action='store_true')
    p.add_argument('--fast-code',action='store_true')
    p.add_argument('--ci-run-id')
    for name in ('target','base-receipt','receipt','migrate'):
        p.add_argument('--'+name)
    for name in ('reuse-candidate','allow-active-switch','allow-infra','allow-nginx','allow-delete'):
        p.add_argument('--'+name,action='store_true')
    p.add_argument('--baseline-deadlocks')
    a=p.parse_args(argv)
    prepare_only=(a.target is not None or a.base_receipt is not None or a.migrate is not None
                  or a.reuse_candidate or a.allow_active_switch or a.allow_infra or a.allow_nginx or a.allow_delete
                  or a.fast_code or a.ci_run_id is not None)
    if a.prepare or a.bootstrap_baseline:
        if a.baseline_deadlocks is not None and not re.fullmatch('[0-9]+',a.baseline_deadlocks):
            p.error('--baseline-deadlocks requires a non-negative integer')
        a.baseline_deadlocks=int(a.baseline_deadlocks or 0)
    if a.bootstrap_baseline:
        if prepare_only or a.receipt is not None: p.error('only --baseline-deadlocks is accepted')
    elif a.prepare:
        if not a.target or a.receipt is not None: p.error('--prepare requires --target and no --receipt')
        if a.ci_run_id is not None and not (a.fast_code and re.fullmatch('[1-9][0-9]*',a.ci_run_id)):
            p.error('--ci-run-id requires --fast-code and a positive decimal ID')
        if a.fast_code and (a.migrate is not None or a.allow_infra or a.allow_nginx or a.allow_delete):
            p.error('--fast-code forbids migrations and scope overrides')
        mods=[] if a.migrate is None else a.migrate.split(',')
        if not set(mods)<=set(MODULES) or len(set(mods))!=len(mods): p.error('invalid --migrate')
        a.migrate=[m for m in MODULES if m in mods]
    elif not a.receipt or a.baseline_deadlocks is not None or prepare_only:
        p.error('only --receipt is accepted and required')
    return a

def runtime(args):
    check(sys.flags.isolated and sys.flags.dont_write_bytecode and os.geteuid()==0,'root python3 -IBu required')
    check(not Path(__file__).resolve().is_relative_to(ROOT.resolve()),'请在工作树外运行')
    os.umask(0o077)
    os.environ.update(GIT_NO_REPLACE_OBJECTS='1',GIT_OPTIONAL_LOCKS='0')
    for key in ('GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE','GIT_OBJECT_DIRECTORY','GIT_ALTERNATE_OBJECT_DIRECTORIES','DOCKER_HOST','DOCKER_CONTEXT'):
        os.environ.pop(key,None)
    os.chdir(ROOT)
    if args.switch:
        check(os.environ.get('TMUX') and sys.stdin.isatty() and os.ttyname(sys.stdin.fileno()).encode() in
              run('tmux','list-panes','-a','-F','#{pane_tty}').splitlines(),'必须在交互 tmux 内运行')
    if args.switch or args.prepare or args.bootstrap_baseline:
        for name in ('sms-route-deploy','sms-main-4h'):
            lock('/run/'+name+'.lock')

def validate_options(options):
    flags={'allow_infra','allow_delete','allow_nginx'}
    check(isinstance(options,dict) and options.keys()==flags|{'allow_active_switch','migrate','baseline_deadlocks','fast_code','ci_run_id'}
          and type(options['allow_active_switch']) is bool
          and type(options['fast_code']) is bool
          and (options['ci_run_id'] is None or (options['fast_code'] and isinstance(options['ci_run_id'],str)
               and re.fullmatch('[1-9][0-9]*',options['ci_run_id'])))
          and (not options['fast_code'] or not (options['migrate'] or any(options[k] for k in flags)))
          and type(options['baseline_deadlocks']) is int and options['baseline_deadlocks']>=0
          and all(type(options[k]) is bool for k in flags)
          and isinstance(options['migrate'],list)
          and options['migrate']==[m for m in MODULES if m in options['migrate']],'收据发布选项异常')

def initialize(args):
    global BASE, TARGET, MIGRATIONS, PREFIX, RECEIPT, PREVIOUS, PREVIOUS_HASH
    global OPTIONS, SQL_PINS, CHANGES, SES, OLD, guard, START, END
    BASE=git('rev-parse','HEAD').decode().strip()
    workspace()
    guard=runpy.run_path('deploy/staff-guard.py')
    if args.prepare:
        TARGET=git('rev-parse','--verify','--end-of-options',args.target+'^{commit}').decode().strip()
        OPTIONS={k:getattr(args,k) for k in ('allow_infra','allow_delete','allow_nginx','allow_active_switch',
                                            'migrate','baseline_deadlocks','fast_code','ci_run_id')}
        validate_options(OPTIONS)
        previous=args.base_receipt
        RECEIPT=BACKUP/f'release-{TARGET[:7]}.json'
    else:
        RECEIPT=Path(args.receipt).absolute()
        check(RECEIPT.parent.resolve()==BACKUP.resolve(),'收据路径异常')
        saved=read_signed(RECEIPT)
        TARGET,OPTIONS=saved['target'],saved.get('options')
        validate_options(OPTIONS)
        check(isinstance(saved.get('previous'),str) and re.fullmatch(r'[^/\\\x00]+\.json',saved['previous']),
              '前序收据必须是纯文件名')
        check(saved['base']==BASE and RECEIPT.name==f'release-{TARGET[:7]}.json','基线或收据错误')
        previous=BACKUP/saved['previous']
    if args.switch:
        if OPTIONS['allow_active_switch']:
            now_ts=int(time.time())
            START,END=now_ts,now_ts+3600
        else:
            START,END=guard['window'](datetime.now(timezone.utc))
        window(1500)
    check(re.fullmatch('[a-f0-9]{40}',TARGET),'目标无效')
    PREFIX='release-'+TARGET[:7]+'-'
    MIGRATIONS=tuple(m for m in MODULES if m in OPTIONS['migrate'])
    CHANGES=validate_scope(OPTIONS)
    check(not any(os.path.lexists(p) for p in tracked(TARGET)-tracked(BASE)),'新增文件与本地文件冲突')
    SQL_PINS={m:sha(installer(m,TARGET)) for m in MODULES}
    if 'ses_feedback.py' in CHANGES:
        SES=sha(ref(TARGET,'ses_feedback.py'))
        check(SES==sha(Path('ses_feedback.py').read_bytes()),'SES 变更须与宿主一致，禁止静默覆盖')
    OLD=inspect(APP)[0]['Image']
    check(re.fullmatch('sha256:[0-9a-f]{64}',OLD),'线上镜像异常')
    PREVIOUS=base_receipt(previous,OLD)
    check(PREVIOUS.resolve()!=RECEIPT.resolve(),'收据路径冲突')
    PREVIOUS_HASH=sha(PREVIOUS.read_bytes())
    bind_old()

def bootstrap_baseline(args):
    global BASE, TARGET, OLD, CHANGES, OPTIONS, guard
    BASE=git('rev-parse','HEAD').decode().strip()
    check(re.fullmatch('[0-9a-f]{40}',BASE),'生产基线异常')
    workspace()
    guard=runpy.run_path('deploy/staff-guard.py')
    TARGET,CHANGES=BASE,set()
    OPTIONS=dict(baseline_deadlocks=args.baseline_deadlocks)
    OLD=inspect(APP)[0]['Image']
    check(re.fullmatch('sha256:[0-9a-f]{64}',OLD),'线上镜像异常')
    check_running_image()
    out_path=BACKUP/f'baseline-{BASE[:7]}.json'
    check(not any(matching_receipts(None,OLD)),'已存在有效基线收据，无需重建')
    check(not os.path.lexists(out_path),'禁止覆盖基线收据')
    base_manifest=manifest()
    run(*OFFLINE,'--read-only','-i','-w','/app','--entrypoint','sha256sum',OLD,'-c','-',data=base_manifest)
    original,mx=config(),mx_digest()
    health(OLD,mx)
    ports()
    verify_https(BASE)
    anchor_live_stats()
    contracts(live,False)
    dbcheck(False)
    snap=snapshot(False)
    workspace()
    check_running_image()
    check(config()==original and mx_digest()==mx,'重建期间配置变化')
    verify_live_stats()
    payload=dict(EVIDENCE_OK=1,bootstrap=True,base=BASE,target=BASE,image=OLD,
                 script=sha(Path(__file__).read_bytes()),manifest=sha(base_manifest),
                 mx=sha(mx),ses=SES,baseline_deadlocks=args.baseline_deadlocks,
                 snapshot=sha(snap),versions=versions(BASE),
                 protected={k:sha(v) for k,v in original.items()})
    atomic(out_path,json.dumps(sign(payload,out_path),sort_keys=True).encode(),exclusive=True)
    check(read_signed(out_path)==payload,'基线收据回读不符')
    print('BASELINE_OK=1',BASE,OLD,out_path)

def execute(args,timing):
    runtime(args)
    if args.bootstrap_baseline: return bootstrap_baseline(args)
    initialize(args)
    if args.prepare: return prepare(args.reuse_candidate)
    anchor_live_stats()
    original,mx=config(),mx_digest()
    health(OLD,mx)
    snapshot(False)
    ports()
    verify_https(BASE)
    bound=sha(RECEIPT.read_bytes())
    evidence(original,mx)
    contracts(live,False)
    dbcheck()
    if args.check_only:
        print('EVIDENCE_OK=1',TARGET,NEW,D)
        return
    window(1500)
    gate(900)
    out=Path(tempfile.mkdtemp(dir=D,prefix='release-'))
    print('记录目录',out)
    capacity()
    started_ns=time.time_ns()
    run('bash','deploy/backup-verified.sh',timeout=1100)
    keep_backup(out,started_ns)
    baseline=verify(BASE)
    health(OLD,mx)
    online=gate(900)
    window(900)
    check(sha(RECEIPT.read_bytes())==bound and config()==original,'停服前收据或配置变化')
    consume_evidence(out)
    switch(out,baseline,original,mx,online,timing)

def main():
    timing=WebTiming()
    done=threading.Event()
    for sig in (signal.SIGHUP,signal.SIGINT,signal.SIGTERM):
        signal.signal(sig,abort)
    threading.Thread(target=progress,args=(done,),daemon=True).start()
    try:
        execute(parse_args(sys.argv[1:]),timing)
    except Exception as exc:
        if isinstance(exc,subprocess.CalledProcessError):
            print('失败程序',Path(exc.cmd[0]).name,'退出码',exc.returncode)
        print('STOP',phase,str(exc) if type(exc) is RuntimeError else type(exc).__name__)
        sys.exit(1)
    finally:
        done.set()
        print('Web 中断秒数',round(timing.total(),1),'尚未恢复' if timing.start is not None else '', '总秒数',round(clock()-started,1))

if __name__=='__main__':
    main()
