#!/usr/bin/env bash
(
set -euo pipefail
if [[ ${1:-} == --local-test ]]; then
    cd "$(dirname "$0")/.."
    export DATABASE_URL="${TEST_POSTGRES_URL:?Requires a disposable runtime database}"
    runner=(python3)
else
    cd /opt/sms-platform
    runner=(docker compose exec -T app python)
fi
git rev-parse --short HEAD
"${runner[@]}" -B - <<'PY'
import os, re, psycopg2, sys
try:
    db=psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    db.set_session(readonly=True,isolation_level='REPEATABLE READ')
    c=db.cursor()
    def query(sql,args=()):
        c.execute(sql,args)
        return c.fetchall()
    c.execute("SET LOCAL statement_timeout='8s'")
    c.execute("SET LOCAL lock_timeout='1s'")
    print("只读、PG版本、运行账户匹配、非超级用户",query("""SELECT current_setting('transaction_read_only'),
        current_setting('server_version_num'),current_user='sms_runtime',NOT rolsuper FROM pg_roles WHERE rolname=current_user""")[0])
    print("邮箱全部暂停",query("SELECT count(*)>0 AND bool_and(is_active IS FALSE) FROM public.email_config")[0][0])
    print("当前数据库连接数、服务器连接上限",query("SELECT count(*),current_setting('max_connections') FROM pg_stat_activity WHERE datname=current_database()")[0])
    print("数据库字节数、临时文件数及字节数、死锁次数（统计重置以来）",query("SELECT pg_database_size(datname),temp_files,temp_bytes,deadlocks FROM pg_stat_database WHERE datname=current_database()")[0])
    print("按总大小排序前五张表、字节数及估算死行",query("SELECT relname,pg_total_relation_size(relid),n_dead_tup FROM pg_stat_user_tables ORDER BY 2 DESC LIMIT 5"))
    print("无效索引数",query("SELECT count(*) FROM pg_index i JOIN pg_class t ON t.oid=i.indrelid WHERE t.relnamespace='public'::regnamespace AND NOT i.indisvalid")[0][0])
    from staff.schema import contract
    c.execute(contract())
    from cases.schema import contract as cases_contract
    c.execute(cases_contract())
    from payroll.schema import contract as payroll_contract
    c.execute(payroll_contract())
    from desktop_watch.schema import contract as desktop_contract
    c.execute(desktop_contract())
    print("专用浏览器 desktop v1 字段、外键、索引与最小权限检查通过")
    print("工资逐日明细账 v3 字段、外键、索引与最小权限检查通过")
    print("分案与回款 v4 权限、规则冻结及去重索引检查通过")
    print("档案 v10 全部字段、权限及索引契约通过")
    specs={
      'staff_duty_schedules':'team_id profile_id work_date_ve status updated_by updated_at',
      'staff_duty_change_requests':'id team_id profile_id lead_id work_date_ve previous_status requested_status reason status requested_by requested_at reviewed_by reviewed_at review_note',
      'staff_handover_log':'id team_id lead_id work_date_ve event_type account_id from_profile_id to_profile_id actor_id checked_in password_rotated note occurred_at',
      'staff_profiles':'id number full_name team_id lead_id enabled revision created_by created_at country portal_user_id payout_method payout_account payout_confirmed_at resigned_at resign_reason resigned_by portal_access_until id_recheck_due_ve id_recheck_note id_recheck_by id_recheck_set_at',
      'staff_profile_change_requests':'id profile_id team_id requested_by status changes_json previous_json note reviewed_by review_note created_at reviewed_at photo_object_key photo_mime photo_size_bytes photo_sha256 photo_captured_at request_kind correction_id identity_ciphertext identity_hash previous_meta_json provisional_until_ve',
      'staff_profile_corrections':'id profile_id team_id requested_by status fields_json reason created_at updated_at closed_at closed_by due_date_ve',
      'staff_change_attachments':'id request_id profile_id field storage object_key mime size_bytes sha256 version uploaded_by uploaded_at promoted_at deleted_at',
      'staff_apply_capture_tokens':'id token_hash viewer_hash invite_link_id purpose expires_at used_at object_key mime size_bytes sha256 version captured_at created_at',
      'staff_capture_tokens':'id token_hash profile_id team_id created_by purpose expires_at used_at object_key mime size_bytes sha256 captured_at created_at',
      'staff_lead_codes':'lead_id country code next_seq updated_by updated_at',
      'staff_invite_links':'id country recruiter_id',
      'staff_bindings':'id profile_id account_id slot bound_by started_at ended_at ended_by end_reason',
      'staff_bind_requests':'id team_id profile_id account_id requested_by requested_at expires_at decision decided_by decided_at',
      'staff_requests':'id binding_id requested_by requested_at decision decided_by decided_at',
      'staff_documents':'profile_id field ciphertext version',
      'staff_document_log':'profile_id actor operation field occurred_at'}
    ok=True
    for table,cols in specs.items():
        present={r[0] for r in query("""SELECT attname FROM pg_attribute WHERE attrelid=to_regclass(%s)
            AND attnum>0 AND NOT attisdropped""",('public.'+table,))}
        if not present:
            print(table,'未安装')
            ok=False
            continue
        grants={r[0] for r in query("""SELECT p FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) AS p
            WHERE has_table_privilege(current_user, to_regclass(%s), p)""",('public.'+table,))}
        required={'SELECT','INSERT'} if table=='staff_handover_log' else {'INSERT'} if table=='staff_document_log' else {'SELECT','INSERT','UPDATE'}
        missing=set(cols.split())-present
        print(table,'缺少字段',sorted(missing),'缺少权限',sorted(required-grants),'额外权限',sorted(grants-required))
        ok=ok and not missing and grants==required
    for name,table,keys,predicate in [('staff_account','staff_bindings',['account_id'],'ended_at IS NULL'),
            ('staff_slot','staff_bindings',['profile_id','slot'],'ended_at IS NULL'),
            ('staff_bind_req_profile','staff_bind_requests',['profile_id'],'decision IS NULL'),
            ('staff_bind_req_account','staff_bind_requests',['account_id'],'decision IS NULL'),
            ('staff_pending','staff_requests',['binding_id'],'decision IS NULL'),
            ('staff_portal_user','staff_profiles',['portal_user_id'],'portal_user_id IS NOT NULL'),
            ('staff_change_one_pending','staff_profile_change_requests',['profile_id'],"status = 'pending'::text")]:
        rows=query("""SELECT i.indisvalid AND i.indisready AND i.indisunique,
            ARRAY(SELECT pg_get_indexdef(i.indexrelid,n,true) FROM generate_series(1,i.indnkeyatts) AS n),
            pg_get_expr(i.indpred,i.indrelid) FROM pg_index i WHERE i.indexrelid=to_regclass(%s) AND i.indrelid=to_regclass(%s)""",
            ('public.'+name,'public.'+table))
        good=bool(rows and rows[0][0] and rows[0][1]==keys and (rows[0][2] or '').strip('()')==predicate)
        print(name,'唯一索引检查',good)
        ok=ok and good
    key=os.getenv('STAFF_DOCUMENT_KEY','')
    print('档案字段、表权限和七项索引检查',ok)
    if not ok:
        raise RuntimeError('Invalid staff v10 schema')
    print('证件密钥格式及分机密钥区分检查',bool(re.fullmatch('[a-fA-F0-9]{64}',key)) and key.lower()!=os.getenv('EXTENSION_KEY','').lower())
    db.rollback()
    db.close()
    print('ROLLBACK')
except Exception as e:
    print('只读核查未完成',type(e).__name__,getattr(e,'pgcode',None))
    sys.exit(1)
PY
)
