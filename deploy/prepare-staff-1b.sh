#!/usr/bin/env bash
# 仅阶段 0，禁止使用此文件迁生产库、切换容器或注册定时任务。
# 调度前及北京时间 15:00 停服前均须调用本文件 --check-ready。
# BROWSER_OK=0 或缺失一律拒绝，必须提前补齐 Chromium + Playwright 后重新预检。
# 第 15 步只允许现有记录的额度字段变化。停写后用 quiet=true 重取完整摘要，
# 迁移前后不得忽略任何差异。--check-ready 本身不替代窗口、锁和业务门禁。
set -Eeuo pipefail
umask 077
exec python3 -I -B -u - "$@" <<'STAFF_STAGE0_PY'
"""Pinned 1B rehearsal only. No production deploy, write SQL or timer registration."""
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shutil
import subprocess as sp
import sys
import tempfile
import time
import warnings

BASE = '456e22ef71d97467ccecd80a40faa2ca45ffb42d'
TARGET = 'b23f1b0035a97d8221144228c50c9c5322855668'
ROOT = Path('/opt/sms-platform')
BACKUPS = ROOT.parent/'sms-platform-backup'
PLAN = BACKUPS/'staff-1b-20261221'
WHEN = 1797836400
APP, WORKER, WATCH = TRIO = ('sms-platform-app','sms-platform-worker','sms-work-watch')
DB = 'sms-platform-db'
NGINX = 'sms-platform-nginx'
PAGES = ('static/pagoserve/contact.html','static/pagoserve/privacy.html')
SES = '/run/secrets/ses-mx-credentials'
step = 'startup'
locks = []


def stage(name):
    global step
    step = name
    print('==', name, '==', flush=True)


def require(ok, message='检查不通过'):
    if not ok:
        raise SystemExit('STOP '+step+' / '+message)


def run(*args, data=None, file=None, log=None, timeout=120):
    result = sp.run(args, input=data, stdin=file if file else (None if data is not None else sp.DEVNULL),
                    stdout=log or sp.PIPE, stderr=sp.STDOUT if log else sp.DEVNULL,
                    timeout=timeout, check=True)
    return result.stdout or b''


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sha(path):
    h = hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1048576),b''):
            h.update(chunk)
    return h.hexdigest()


def lock(path):
    fd = os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    locks.append(fd)
    return fd


def containers(*names):
    return json.loads(run('docker','inspect',*names))


def live(sql):
    return run('docker','exec','-i','-e',
               'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=45000 -c lock_timeout=2000',
               DB,'psql','-XqAt','-v','ON_ERROR_STOP=1','-v','quiet=false',
               '-U','sms_user','-d','sms_platform',data=sql)


def pages(src):
    for name in PAGES:
        path = Path(name)
        require(path.is_file() and not path.is_symlink(),name)
        local = path.read_bytes()
        if local != run('git','show',BASE+':'+name):
            require(local==(src/name).read_bytes(),name+' 与目标不同，保留本地文件并停止')
            print(name,'本地与目标逐字节一致，正式合并前仍需处理工作区')
        served = run('docker','exec',NGINX,'curl','--noproxy','*','-kfSs','--max-time','10',
                     'https://127.0.0.1/'+path.stem)
        require(served==local,name+' HTTPS 与宿主文件不符')


def configs(d, src, oss):
    guard = runpy.run_path(str(src/'deploy/staff-guard.py'))
    def compose(env, manifest, watch=False):
        args = ['docker','compose','--project-directory',str(ROOT),'--env-file',env,
                '-f',manifest,'-f','docker-compose.override.yml']
        if watch:
            args += ['-f',src/'deploy/watch-limits.yml']
        return json.loads(run(*args,'config','--format','json'))
    old = compose('.env','docker-compose.yml')
    env = old['services']['app']['environment']
    plan = guard['mount_plan'](old)
    guard['compare'](containers(*TRIO),env,plan)
    require(SES in plan and not plan[SES][2],'MX凭据只读挂载')
    require(env['SMS_DB_MODE']=='runtime' and env['ENABLE_IN_PROCESS_WORKERS']=='0'
            and env.get('SES_MX_FEEDBACK_TOPIC') and env.get('SES_FEEDBACK_TOPICS')
            and env.get('MAIL_REQUIRE_PERMISSION','').lower() in ('1','on','true','yes')
            and re.fullmatch('[a-fA-F0-9]{64}',env['STAFF_DOCUMENT_KEY'])
            and env['STAFF_DOCUMENT_KEY'].lower()!=env['EXTENSION_KEY'].lower(),'运行模式或密钥保护')
    if oss:
        for watch in (False,True):
            cfg = compose(d/'candidate.env',src/'docker-compose.yml',watch)
            require(guard['mount_plan'](cfg)==plan and cfg['services']['app']['environment']=={**env,**oss},
                    '候选 Compose 环境或挂载差异')
    return run('docker','exec',APP,'sha256sum',SES)


def credential_input(d):
    warnings.simplefilter('error',getpass.GetPassWarning)
    with open('/dev/tty','w') as tty:
        def ask(label):
            return getpass.getpass(label+' (隐藏输入): ',stream=tty).strip()
        bucket,access,secret = ask('Bucket'),ask('AccessKey ID'),ask('AccessKey Secret')
        require(secret==ask('再次确认 Secret') and re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]',bucket)
                and re.fullmatch('[A-Za-z0-9_-]{8,128}',access)
                and re.fullmatch('[A-Za-z0-9_+/=-]{12,256}',secret),'输入不一致或格式错误')
    oss = dict(STAFF_OSS_ENDPOINT='oss-na-south-1-internal.aliyuncs.com',STAFF_OSS_REGION='na-south-1',
               STAFF_OSS_BUCKET=bucket,STAFF_OSS_ACCESS_KEY_ID=access,STAFF_OSS_ACCESS_KEY_SECRET=secret)
    original = (d/'.env').read_bytes()
    for k,v in oss.items():
        pat = rb'(?m)^[ \t]*(?:export[ \t]+)?'+k.encode()+rb'[ \t]*=[^\n]*'
        matches = re.findall(pat,original)
        require(len(matches)<=1,'OSS配置重复')
        if matches:
            require(matches[0].split(b'=',1)[1].strip().strip(b'\'"') in (b'',v.encode()),
                    '已有OSS参数不同，禁止静默替换')
            original = re.sub(pat,b'',original)
    (d/'candidate.env').write_bytes(original+b'\n'+''.join(k+'='+v+'\n' for k,v in oss.items()).encode())
    require((d/'candidate.env').stat().st_mode & 0o777 == 0o600)
    return oss


def snapshot(template):
    # One consistent transaction. Keep the full digest and separately classify quota-only drift.
    source = template.decode()
    base = source[source.index('SELECT md5('):source.index('ROLLBACK;')]
    strict = base.replace('permissions,daily_limit','permissions').replace(
        'to_jsonb(t)::text',"(to_jsonb(t)-'daily_limit'-'daily_email_limit'-'daily_sms_limit'-'global_daily_sms_limit'-'global_daily_email_limit')::text").replace(
        'to_jsonb(b)::text',"""((to_jsonb(b)-'settings') || jsonb_build_object('settings',
          coalesce(nullif(b.settings::text,'')::jsonb,'{}'::jsonb) -
          ARRAY['sms_limit','mail_limit','sms_cap','mail_cap','sms_cap_mx','sms_cap_pe','sms_cap_ar','sms_cap_co']))::text""")
    require(strict!=base and 'permissions,daily_limit' not in strict)
    return source.replace('ROLLBACK;',strict+'ROLLBACK;').encode()


def drift(before,after):
    require(len(before)==len(after)==3,'生产摘要行数异常')
    require(before[0]==after[0],'邮件历史摘要变化')
    require(before[2]==after[2],'非额度权限、计费或团队设置变化')
    if before[1]!=after[1]:
        print('NOTICE 线上额度发生变化，正式停写后须重新建立完整基线')


def production(src):
    for unit in ('sms-worker.service','sms-work-watch.service','sms-infinity.timer','sms-verified-backup.timer'):
        run('systemctl','is-active','--quiet',unit)
    for key,value in [('ActiveState',b'inactive'),('Result',b'success')]:
        require(run('systemctl','show','sms-verified-backup.service','-p',key,'--value').strip()==value,'自动备份异常')
    require(not (BACKUPS/'pending-db-rotation').exists())
    items = containers(*TRIO,DB,NGINX)
    require(all(x['State']['Running'] and not x['State']['OOMKilled'] for x in items))
    require(len({x['Image'] for x in items[:3]})==1 and items[3]['State']['Health']['Status']=='healthy')
    for c in TRIO:
        require(run('docker','exec',c,'sha256sum','/app/ses_feedback.py').split()[0].decode()==sha('ses_feedback.py'))
    run('docker','exec',NGINX,'nginx','-t')
    pages(src)
    stats = live(b"""SELECT current_setting('transaction_read_only'),current_setting('server_version_num'),
      (SELECT max(version) FROM module_migrations WHERE module='staff'),
      (SELECT count(*) FROM pg_index WHERE NOT indisvalid),
      (SELECT count(*) FROM users WHERE role IN ('hr_recruiter','trainer')),
      (SELECT count(*) FROM role_permissions WHERE role IN ('hr_recruiter','trainer')),
      (SELECT count(*) FROM pg_roles WHERE rolname='sms_runtime' AND NOT
        (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)),
      pg_database_size(current_database()),
      (SELECT count(*) FROM users WHERE role='team_member' AND is_active AND deleted_at IS NULL AND coalesce(session_token,'')<>''),
      (SELECT count(*) FROM work_presence WHERE exit_ms IS NULL AND beat>=extract(epoch FROM now()-interval '5 minutes')*1000),
      (SELECT count(*) FROM sms_records WHERE status='pending'),
      (SELECT count(*) FROM sms_records WHERE status='scheduled' AND (scheduled_at IS NULL OR scheduled_at<=now()+interval '15 minutes'));""").decode().strip().split('|')
    require(stats[0]=='on' and stats[1].startswith('16') and stats[2:7]==['1','0','0','0','1'],'PG16/v1/索引/角色冲突')
    print('阶段0仅观察：会话、心跳、待发、15分钟定时',*stats[8:])
    docker_root = run('docker','info','--format','{{.DockerRootDir}}').decode().strip()
    require(shutil.disk_usage(docker_root).free>5*int(stats[7])+2**31,'Docker盘容量不足')
    require(int(re.search(r'MemAvailable:\s+(\d+)',Path('/proc/meminfo').read_text())[1])>=2621440,'可用内存不足')
    return [(i['Id'],i['Image'],i['RestartCount']) for i in items]


def rename_pair(call):
    call('ALTER DATABASE sms_platform RENAME TO rehearsal_v2')
    try:
        call('ALTER DATABASE recovery_v1 RENAME TO sms_platform')
    except Exception:
        call('ALTER DATABASE rehearsal_v2 RENAME TO sms_platform')
        raise


def drill(image, dump, src, v1):
    stage('隔离 PG16 实际备份恢复')
    label = secrets.token_hex(12)
    cid = run('docker','run','--pull=never','--rm','-d','--network','none','--cpus','0.75',
              '--memory','896m','--shm-size','128m','--label','staff.qa='+label,
              '-e','POSTGRES_HOST_AUTH_METHOD=trust','-e','POSTGRES_USER=sms_user',
              '-e','POSTGRES_DB=sms_platform',image,'-c','shared_buffers=96MB').decode().strip()
    require(re.fullmatch('[a-f0-9]{64}',cid))
    def lab(*args,role='sms_user',**kwargs):
        cmd = ['docker','exec','-i',cid,*args]
        if role=='sms_runtime':
            cmd[3:3] = ['-e','PGOPTIONS=-c default_transaction_read_only=on']
        return run(*cmd,**kwargs)
    def query(sql,db='sms_platform',role='sms_user'):
        return lab('psql','-XqAt','-v','ON_ERROR_STOP=1','-v','quiet=false','-U',role,'-d',db,
                   data=sql,role=role,timeout=180)
    def restore(name):
        start=time.monotonic()
        with dump.open('rb') as f:
            lab('pg_restore','--exit-on-error','-U','sms_user','-d',name,file=f,timeout=1200)
        return round(time.monotonic()-start,2)
    def check(schema,version):
        contract=schema.split(b'-- BEGIN STAFF CONTRACT')[1].split(b'-- END STAFF CONTRACT')[0]
        require(b'DO $contract$' in contract)
        query(contract,role='sms_runtime')
        require(query(b"SELECT count(*) FROM pg_index WHERE NOT indisvalid;")==b'0\n')
        if version==2:
            require(query(b"SELECT count(*) FROM staff_profiles WHERE stage IS DISTINCT FROM 'confirmed';")==b'0\n')
        result=query((src/'deploy/staff-snapshot.sql').read_bytes())
        # Compare every v1 column, including ciphertext versions and review history.
        for table in ['staff_profiles','staff_bindings','staff_requests','staff_documents','staff_document_log']:
            cols='id,number,full_name,team_id,lead_id,enabled,revision,created_by,created_at' if table=='staff_profiles' else '*'
            result+=query(f"""SELECT count(*),md5(coalesce(string_agg(h,',' ORDER BY h),''))
                 FROM (SELECT md5(to_jsonb(x)::text) h FROM (SELECT {cols} FROM {table}) x) y;""".encode())
        return result
    try:
        info=containers(cid)[0]
        require(info['Config']['Labels']['staff.qa']==label and info['HostConfig']['NetworkMode']=='none'
                and not info['HostConfig']['Binds'] and not info['HostConfig']['PortBindings'])
        for _ in range(90):
            try:
                lab('pg_isready','-h','127.0.0.1','-U','sms_user','-d','sms_platform')
                break
            except sp.CalledProcessError:
                require(containers(cid)[0]['State']['Running'],'副本数据库已退出')
                time.sleep(1)
        else:
            raise TimeoutError
        query(b'CREATE ROLE sms_runtime LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;')
        seconds={'RESTORE_SECONDS':restore('sms_platform')}
        before=check(v1,1)
        stage('v2 迁移、重复安装与最小权限契约')
        v2=(src/'deploy/install-staff.sql').read_bytes()
        start=time.monotonic()
        for _ in range(2):
            query(v2)
            require(check(v2,2)==before,'历史数据或业务摘要不一致')
        seconds['MIGRATION_AND_REPEAT_SECONDS']=round(time.monotonic()-start,2)
        stage('12. 独立恢复 v1 和非事务改名')
        start=time.monotonic()
        lab('createdb','-U','sms_user','recovery_v1')
        restore('recovery_v1')
        rename_pair(lambda statement:lab('psql','-Xq','-v','ON_ERROR_STOP=1','-U','sms_user',
                                         '-d','postgres','-c',statement))
        require(check(v1,1)==before,'v1 回退摘要不一致')
        seconds['ROLLBACK_SECONDS']=round(time.monotonic()-start,2)
        print('STAFF CONTRACT v1 -> v2 -> v1 OK',seconds)
        return seconds
    finally:
        try:
            run('docker','stop','-t','15',cid)
        except sp.CalledProcessError:
            require(not run('docker','ps','-aq','--filter','id='+cid),'副本容器清理失败')


def latest_dump():
    folder=BACKUPS/'daily'
    fd=lock(folder/'backup.lock')
    try:
        check=max(folder.glob('*.dump.sha256'),key=lambda p:p.stat().st_mtime)
        path=check.with_suffix('')
        require(not check.is_symlink() and path.is_file() and not path.is_symlink()
                and 0<=time.time()-path.stat().st_mtime<=108000 and path.stat().st_size>0
                and sha(path)==check.read_text().split()[0],'备份缺失、过旧或 SHA256 不一致')
        return path
    finally:
        locks.remove(fd)
        os.close(fd)


def browser(src,d):
    stage('浏览器门禁，缺少环境则禁止签发就绪标记')
    image='sms-local:staff-browser-qa'
    try:
        image_id=run('docker','image','inspect','-f','{{.Id}}',image).decode().strip()
    except sp.CalledProcessError:
        image_id=None
    suite=['python3','-B','-m','unittest','discover','-v','-s','tests','-p','test_*browser.py']
    clean=['env','-i','PATH=/usr/local/bin:/usr/bin:/bin','HOME=/tmp','APP_ENVIRONMENT=test',
           'ENABLE_IN_PROCESS_WORKERS=0','PYTHONPATH=.:tests','AWS_EC2_METADATA_DISABLED=true']
    if image_id:
        cmd=['docker','run','--rm','--pull=never','--network','none','--cpus','1','--memory','1280m',
             '--shm-size','256m','-v',str(src)+':/source:ro','--entrypoint','sh',image_id,
             '-ec','mkdir /qa && cp -a /source/. /qa/ && cd /qa && exec "$@"','qa',*clean,*suite]
    else:
        python='/opt/staff-qa/bin/python3'
        if not Path(python).is_file():
            python=shutil.which('python3')
        if not all(shutil.which(k) for k in ('unshare','ip','chromium','setpriv')) or not python:
            return False
        try:
            run(*clean,python,'-c','import playwright.sync_api,flask,cryptography,PIL,boto3')
        except sp.CalledProcessError:
            return False
        # Copy only the archive to a disposable, unprivileged, loopback-only test directory.
        with tempfile.TemporaryDirectory(prefix='staff-browser-') as tmp:
            run('cp','-a',str(src)+'/.',tmp)
            run('chown','-R','nobody',tmp)
            run('chmod','700',tmp)
            cmd=['unshare','--net','sh','-ec','ip link set lo up && cd "$1" && shift && exec "$@"',
                 'qa',tmp,'setpriv','--reuid=nobody','--regid=65534','--clear-groups','--no-new-privs',
                 *clean,'HOME='+tmp,'TMPDIR='+tmp,python,*suite[1:]]
            return run_browser(cmd,d)
    return run_browser(cmd,d)


def run_browser(cmd,d):
    with (d/'browser.log').open('wb') as log:
        run(*cmd,log=log,timeout=1200)
    data=(d/'browser.log').read_bytes()
    count=re.search(rb'Ran (\d+) tests',data)
    require(count and int(count[1])>=13 and data.rstrip().endswith(b'\nOK')
            and b'test_staff_onboarding_browser' in data,'浏览器用例缺失、失败或跳过')
    print('Browser OK',int(count[1]))
    return True


PROBE = r"""
import json, os, sys, secrets, socket, ssl, logging
from uuid import uuid4
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError
from botocore.exceptions import ClientError
from staff import storage
logging.disable(logging.CRITICAL)
class StopRedirects(HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None
def require(ok):
    if not ok:
        raise RuntimeError
ERRORS = frozenset('SignatureDoesNotMatch AccessDenied InvalidArgument NoSuchBucket NoSuchKey InvalidAccessKeyId InvalidSecurityToken RequestTimeTooSkewed AccessForbidden InvalidRequest InvalidDigest BadDigest InvalidBucketName MalformedXML RequestTimeout InternalError ServiceUnavailable SlowDown NotImplemented AuthorizationHeaderMalformed PermanentRedirect'.split())
OLD='staff/v1/a2a9600e7d324a95ab63e4edaadb2808/resume/fa024556c4ac4d23a7aff9d82d267f9d'

def report(kind,phase,exc):
    code,status='Other',0
    if isinstance(exc.__cause__, ClientError):
        exc=exc.__cause__
    if isinstance(exc,ClientError):
        name=exc.response.get('Error',{}).get('Code')
        if name in ERRORS:
            code=name
        status=exc.response.get('ResponseMetadata',{}).get('HTTPStatusCode')
    elif isinstance(exc,HTTPError):
        status=exc.code
    if type(status) is not int or not 100<=status<=599:
        status=0
    print(kind,phase,code,'HTTP='+str(status or 'NA'),flush=True)

def absent(store,key):
    try:
        store.get(key)
    except ClientError as exc:
        if (exc.response.get('ResponseMetadata',{}).get('HTTPStatusCode')==404
                and exc.response.get('Error',{}).get('Code')=='NoSuchKey'):
            return True
        raise
    return False

def probe(store,host):
    phase='seal'
    attempted=False
    failed=False
    try:
        pid=uuid4().hex
        raw=b'%PDF-1.4\n%synthetic-'+secrets.token_hex(32).encode()+b'\n%%EOF'
        meta,sealed=storage.seal(pid,'resume','application/pdf',raw)
        key=meta[0]
        row=dict(zip(('object_key','mime','size_bytes','sha256','version'),meta),profile_id=pid,field='resume')
        require(raw not in sealed)
        phase='PUT'
        attempted=True
        store.put(key,sealed)
        phase='GET'
        require(store.get(key)==sealed)
        phase='decrypt'
        require(storage.read(row)==(raw,'application/pdf'))
        phase='anonymous'
        try:
            with build_opener(ProxyHandler({}),StopRedirects()).open('https://'+host+'/'+key,timeout=6):
                raise RuntimeError
        except HTTPError as exc:
            exc.close()
            if exc.code!=403:
                raise
    except Exception as exc:
        report('STOP',phase,exc)
        failed=True
    finally:
        if attempted:
            try:
                cleanup='DELETE1'
                store.delete(key)
                cleanup='DELETE2'
                store.delete(key)
                cleanup='absence'
                require(absent(store,key))
            except Exception as exc:
                report('CLEANUP',cleanup,exc)
                print('REVIEW',key)
                failed=True
    return not failed

def previous(store):
    # Never list the bucket or accept a user-supplied key. An ambiguous 403 blocks cleanup.
    phase='previous-GET'
    try:
        if not absent(store,OLD):
            phase='previous-DELETE'
            store.delete(OLD)
            phase='previous-absence'
            require(absent(store,OLD))
        return True
    except Exception as exc:
        report('STOP',phase,exc)
        return False

phase='configuration'
try:
    env=json.load(sys.stdin)
    os.environ["STAFF_DOCUMENT_KEY"]=secrets.token_hex(32)
    os.environ.update(env)
    require(env['STAFF_OSS_REGION']==storage.REGION and env['STAFF_OSS_ENDPOINT']==storage.ENDPOINT)
    store=storage.backend()
    host=store.bucket+'.'+storage.ENDPOINT
    phase='DNS/TLS'
    with socket.create_connection((host,443),timeout=6) as sock:
        with ssl.create_default_context().wrap_socket(sock,server_hostname=host):
            pass
    if not probe(store,host) or not previous(store):
        sys.exit(1)
    print('OSS DNS/TLS, signed encrypted PUT/GET, anonymous 403, double DELETE, previous and new NoSuchKey OK')
except Exception as exc:
    report('STOP',phase,exc)
    sys.exit(1)
"""


def candidate(src,d,old,tag):
    stage('离线构建和镜像文件校验')
    rollback='sms-local:rollback-456e22e-'+tag
    img='sms-local:staff-'+TARGET[:7]+'-'+tag
    run('docker','tag',old,rollback)
    with (d/'build.log').open('wb') as log:
        run('docker','build','--network','none','--pull=false','-t',img,'-f','-',src,
            data=f'FROM {rollback}\nWORKDIR /app\nCOPY . /app/\n'.encode(),log=log,timeout=1200)
    image=run('docker','image','inspect','-f','{{.Id}}',img).decode().strip()
    files=run('git','ls-tree','-r','--name-only',TARGET,'--','staff','static/js/staff','static/pagoserve',
              'tests','app.py','worker.py','ses_feedback.py','mail_guard.py','static/css/staff.css',
              'static/js/app.js','static/js/labels.js','templates','deploy/install-staff.sql',
              'deploy/verify-release.sh','deploy/check-db-modules.sh','nginx/templates/default.conf.template').decode().splitlines()
    manifest=''.join(sha(src/f)+'  '+f+'\n' for f in files).encode()
    (d/'manifest.sha256').write_bytes(manifest)
    run('docker','run','--rm','--network','none','-i','-w','/app','--entrypoint','sha256sum',image,'-c','-',data=manifest)
    stage('PG16、SQLite 和 JS 镜像回归')
    with (d/'tests.log').open('wb') as log:
        run('bash',src/'deploy/test-mail-image.sh',image,'--staff',log=log,timeout=1800)
    tests=(d/'tests.log').read_bytes()
    require(b'# fail 0\n' in tests and b'# pass 20\n' in tests and b'# skipped 0\n' in tests
            and b'Ran 168 tests ' in tests and re.search(rb'\nOK( \(skipped=\d+\))?\s*$',tests),
            '离线测试结果不完整')
    skips=[line.split(b' ... skipped ')[-1] for line in tests.splitlines() if b' ... skipped ' in line]
    require(len(skips)<=3 and all(reason in (b"'PostgreSQL snapshot only'", b"'requires PostgreSQL'",
            b"'checkout test requires git'") for reason in skips),'出现未知跳过项')
    for name in ['staff_attachments_policy','staff_onboarding_policy','staff_documents_policy','staff_policy',
                 'staff_release_policy','module_boundaries','timezone_audit']:
        require(('test_'+name).encode() in tests,'缺少 '+name)
    print('JS 20/20，Python',tests.strip().splitlines()[-1].decode())
    return dict(CANDIDATE=img,CANDIDATE_IMAGE=image,ROLLBACK=rollback,OLD_IMAGE=old)


def ready(d):
    # Read-only prerequisite for BOTH the scheduler and the 15:00 cutover.
    # A fresh quiet=true full snapshot after write freeze is still mandatory.
    require(d.parent==PLAN and d.name.startswith('run-') and not d.is_symlink()
            and d.stat().st_uid==0 and d.stat().st_mode & 0o777==0o700)
    require((d/'stage0.ok').is_file() and (d/'stage0.ok').read_text().strip()==sha(d/'result.json'),'缺少有效就绪标记')
    report=json.loads((d/'result.json').read_bytes())
    require(report['BASE']==BASE and report['TARGET']==TARGET and report['BROWSER_OK']==1
            and report['OSS_OK']==1,'BROWSER_OK 和 OSS_OK 必须均为 1')
    require(report['CANDIDATE_ENV_SHA256']==sha(d/'candidate.env')
            and (d/'candidate.env').stat().st_mode & 0o777==0o600 and not (d/'candidate.env').is_symlink())
    for tag,key in [('CANDIDATE','CANDIDATE_IMAGE'),('ROLLBACK','OLD_IMAGE')]:
        require(run('docker','image','inspect','-f','{{.Id}}',report[tag]).decode().strip()==report[key])
    for f in report['PROTECTED']:
        require(not Path(f).is_symlink() and sha(f)==report['PROTECTED'][f],'受保护文件变化')
    require(Path('.env').stat().st_mode & 0o777==0o600)
    require(run('git','rev-parse','HEAD').strip()==BASE.encode())
    require((PLAN/'latest-run').read_text().strip()==str(d))
    print('阶段0证据通过。正式发布仍须独立复核窗口、业务门禁和停写快照。')


def main():
    os.umask(0o077)
    require(os.geteuid()==0,'需 root')
    os.chdir(ROOT)
    if sys.argv[1:]==['--check-ready']:
        return ready(Path((PLAN/'latest-run').read_text().strip()))
    require(len(sys.argv)==1 and time.time()<WHEN,'参数无效或已到指定发布时间')
    print('BROWSER_OK=0 禁止注册和切服。仅限额变化提示，停写后全量摘要须前后一致。')
    lock('/run/sms-route-deploy.lock')
    lock('/run/sms-main-4h.lock')
    require(not PLAN.is_symlink() and BACKUPS.is_dir() and not BACKUPS.is_symlink())
    PLAN.mkdir(mode=0o700,exist_ok=True)
    require(PLAN.stat().st_uid==0 and PLAN.stat().st_mode & 0o777==0o700)
    d=Path(tempfile.mkdtemp(prefix='run-',dir=PLAN))
    (PLAN/'latest-run').write_text(str(d)+'\n')
    print('记录目录',d)
    stage('456e22e 生产基线和本地补丁')
    def git_guard():
        require(run('git','rev-parse','HEAD').strip()==BASE.encode() and run('git','branch','--show-current').strip()==b'main')
        run('git','diff','--cached','--quiet')
        run('git','diff','--quiet','--','.',':!ses_feedback.py',*[':!'+n for n in PAGES])
        require(not run('git','diff','--summary','HEAD','--','ses_feedback.py',*PAGES),'文件模式异常')
    git_guard()
    run('git','merge-base','--is-ancestor',BASE,TARGET)
    run('git','merge-base','--is-ancestor',TARGET,'FETCH_HEAD')
    run('git','diff','--quiet',BASE,TARGET,'--','Dockerfile','requirements.txt','ses_feedback.py')
    src=d/'src'
    src.mkdir()
    run('tar','-xf','-','-C',src,data=run('git','archive',TARGET))
    # Preserve readable assets even with the private 077 backup umask.
    for entry in src.rglob('*'):
        require(not entry.is_symlink(),'候选归档内含软链')
        entry.chmod(0o755 if entry.is_dir() or entry.stat().st_mode & 0o100 else 0o644)
    require(not (src/'.env').exists() and not (src/'docker-compose.override.yml').exists())
    files=['.env','docker-compose.override.yml','ses_feedback.py',*PAGES]
    if Path('docker-compose.code.yml').exists():
        files.append('docker-compose.code.yml')
    for name in files:
        f=Path(name)
        require(f.is_file() and not f.is_symlink(),name)
        if name=='.env':
            require(f.stat().st_mode & 0o777==0o600 and f.stat().st_uid==0,'.env 需 root:600')
        (d/name).parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(f,d/name)
    shutil.copy2('ses_feedback.py',src/'ses_feedback.py')
    before=production(src)
    mx=configs(d,src,None)
    template=(src/'deploy/staff-snapshot.sql').read_bytes()
    sql=snapshot(template)
    prior=live(sql).splitlines()
    require(len(prior)==3)
    (d/'before.snapshot').write_bytes(b'\n'.join(prior)+b'\n')
    print('生产只读快照通过，邮箱暂停，待发为零')
    stage('备份与依赖')
    dump=latest_dump()
    for name in ['postgres:16-alpine','node:22-alpine']:
        run('docker','image','inspect',name)
    # Use the tested SPA assertion only in the disposable browser tree.
    # The deployment image and its manifest still use the untouched TARGET tests.
    qa='7bd63dc7225deefdf66713742b07c2a0d940ac1c'
    with tempfile.TemporaryDirectory(dir=d) as temp:
        browser_tree=Path(temp)/'qa'
        shutil.copytree(src,browser_tree)
        test='tests/test_staff_onboarding_browser.py'
        (browser_tree/test).write_bytes(run('git','show',qa+':'+test))
        ok=browser(browser_tree,d)
    require(ok,'BROWSER_OK=0，先准备 sms-local:staff-browser-qa 后重跑，未上传对象')
    stage('隐藏输入 OSS 凭据，仅生成 0600 的候选配置')
    oss=credential_input(d)
    require(mx==configs(d,src,oss))
    report=candidate(src,d,before[0][1],d.name[4:])
    report.update(drill(before[3][1],dump,src,run('git','show',BASE+':deploy/install-staff.sql')))
    stage('墨西哥内网 OSS 虚构对象探针')
    try:
        msg=run('docker','run','--rm','-i','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                '--memory','256m','--cpus','0.5','--log-driver','none','-e','AWS_EC2_METADATA_DISABLED=true',
                '--entrypoint','python',report['CANDIDATE_IMAGE'],'-B','-c',PROBE,data=json.dumps(oss).encode(),timeout=240)
    except sp.CalledProcessError as exc:
        for line in exc.stdout.decode(errors='replace').splitlines():
            if (re.fullmatch(r'(STOP|CLEANUP) (configuration|DNS/TLS|seal|PUT|GET|decrypt|anonymous|DELETE[12]|absence|previous-(GET|DELETE|absence)) [A-Za-z]{1,48} HTTP=(NA|[1-5][0-9]{2})',line)
                    or re.fullmatch(r'REVIEW staff/v1/[a-f0-9]{32}/resume/[a-f0-9]{32}',line)):
                print(line)
        raise
    require(b'NoSuchKey OK' in msg)
    print('OSS_OK=1 DNS/TLS、加密 PUT/GET、匿名 403、重复 DELETE、新旧探针 NoSuchKey 已核验')
    stage('15. 原生产状态及独立摘要复核')
    git_guard()
    require(before==production(src) and mx==configs(d,src,oss),'生产容器或 MX 凭据变化')
    for name in files:
        f=Path(name)
        require(not f.is_symlink() and f.stat().st_mode==(d/name).stat().st_mode and sha(f)==sha(d/name),name)
    after=live(sql).splitlines()
    drift(prior,after)
    (d/'after.snapshot').write_bytes(b'\n'.join(after)+b'\n')
    report.update(BASE=BASE,TARGET=TARGET,PROTECTED={name:sha(d/name) for name in files},BROWSER_OK=int(ok),OSS_OK=1,TIMER_REGISTERED=0,
                  QUOTA_DRIFT=int(prior!=after),CANDIDATE_ENV_SHA256=sha(d/'candidate.env'))
    (d/'result.json').write_text(json.dumps(report,indent=2))
    require(time.time()<WHEN,'已错过计划时间')
    (d/'stage0.ok').write_text(sha(d/'result.json')+'\n')
    ready(d)
    print('STAGE0_OK=1 BROWSER_OK=1 TIMER_REGISTERED=0')
    print('候选镜像',report['CANDIDATE_IMAGE'])


if __name__=='__main__':
    try:
        main()
    except (Exception,KeyboardInterrupt) as exc:
        print('STOP',step,type(exc).__name__,'未注册定时任务',file=sys.stderr)
        sys.exit(1)
STAFF_STAGE0_PY
