"""Install the same additive staff v11 schema in both test database engines."""
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'deploy' / 'install-staff.sql'


def contract():
    sql = SCRIPT.read_text().split('-- BEGIN STAFF CONTRACT')[1].split('-- END STAFF CONTRACT')[0]
    if not all(name in sql for name in ('staff_bind_requests','staff_bind_req_profile','staff_bind_req_account','staff_bind_req_team_pending',
            'staff_duty_schedules','staff_duty_change_requests','staff_duty_one_pending','staff_handover_log','staff_handover_team_day','version=11',"''absent''::text",'staff_recheck_date','due_date_ve','provisional_until_ve','staff_apply_capture_tokens','staff_apply_capture_link','staff_change_attachments','staff_correction_one_active','staff_change_identity_pending','staff_capture_tokens','staff_capture_profile')):
        raise RuntimeError('Incomplete staff v11 contract')
    return sql


def init(db):
    # Only the offline legacy/test bootstrap calls init. SQLite cannot
    # change foreign_keys inside a transaction; never commit a caller's work.
    if db.db_type == 'sqlite' and db.conn.execute('PRAGMA foreign_keys').fetchone()[0]:
        columns = [r[1] for r in db.conn.execute('PRAGMA table_info(staff_profiles)')]
        if columns and not {'country','email'} <= set(columns):
            if db.conn.in_transaction:
                raise RuntimeError('Run SQLite staff upgrade before starting a transaction')
            db.conn.execute('PRAGMA foreign_keys=OFF')
            try:
                with db.conn:
                    db.conn.execute('BEGIN IMMEDIATE')
                    _install(db)
                    if db.conn.execute('PRAGMA foreign_key_check').fetchone():
                        raise RuntimeError('SQLite foreign key check failed')
            finally:
                db.conn.execute('PRAGMA foreign_keys=ON')
            return
    _install(db)


def _install(db):
    script = SCRIPT.read_text()
    if db.db_type == 'sqlite':
        script = script.replace("~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'",
                                "GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'")
    schema = script.split('-- BEGIN SHARED SCHEMA')[1].split('-- END SHARED SCHEMA')[0]
    before, upgrade = schema.split('-- BEGIN PG UPGRADE')
    pg, after = upgrade.split('-- END PG UPGRADE')

    def apply(block):
        for sql in block.split(';'):
            if sql.strip():
                db.execute(sql)

    if db.db_type == 'sqlite':
        recheck = script.split('ALTER TABLE staff_profiles\n    ADD COLUMN IF NOT EXISTS id_recheck_due_ve',1)[1].split(';',1)[0]
        additions_v9 = ('id_recheck_due_ve'+recheck).split(',\n    ADD COLUMN IF NOT EXISTS ')
        def existing(table):
            return {r[1] for r in db.conn.execute(f'PRAGMA table_info({table})')}
        if 'must_change_password' not in existing('users'):
            db.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0,1))")
        if existing('staff_invite_links') and 'country' not in existing('staff_invite_links'):
            db.execute("ALTER TABLE staff_invite_links ADD COLUMN country TEXT NOT NULL DEFAULT 've' CHECK(country IN ('ve','bo'))")
        legacy = existing('staff_lead_codes') and 'country' not in existing('staff_lead_codes')
        if legacy:
            db.execute('ALTER TABLE staff_lead_codes RENAME TO old_staff_codes')
        before = before.replace('upper(code)=code', "code NOT GLOB '*[^A-Z0-9]*'")
    apply(before)
    if db.db_type == 'sqlite' and legacy:
        db.execute("""INSERT INTO staff_lead_codes(lead_id,code,next_seq,updated_by,updated_at)
                      SELECT lead_id,code,next_seq,updated_by,updated_at FROM old_staff_codes""")
        db.execute('DROP TABLE old_staff_codes')
    if db.db_type == 'postgres':
        db.execute(pg)
    else:
        # SQLite cannot drop NOT NULL in place. Rebuild v1 or v2 during
        # isolated bootstrap, with child tables retained under their old names.
        columns = [row[1] for row in db.conn.execute('PRAGMA table_info(staff_profiles)')]
        if columns and not {'country','email'} <= set(columns):
            ddl = after.split(';',1)[0].replace('staff_profiles ', 'staff_profiles_v3 ')
            db.execute(ddl)
            for column in additions_v9:
                db.execute('ALTER TABLE staff_profiles_v3 ADD COLUMN '+column)
            target = {row[1] for row in db.conn.execute('PRAGMA table_info(staff_profiles_v3)')}
            if set(columns) - target:
                raise RuntimeError('Unexpected profile columns, refusing lossy migration')
            keys = ','.join(columns)
            db.execute(f'INSERT INTO staff_profiles_v3({keys}) SELECT {keys} FROM staff_profiles')
            db.execute('DROP TABLE staff_profiles')
            db.execute('ALTER TABLE staff_profiles_v3 RENAME TO staff_profiles')
    if db.db_type == 'sqlite':
        capture = db.conn.execute("SELECT sql FROM sqlite_master WHERE name='staff_capture_tokens'").fetchone()
        if capture and "CHECK(purpose='payout_photo')" in capture[0]:
            with_capture = next(q for q in after.split(';') if 'CREATE TABLE IF NOT EXISTS staff_capture_tokens' in q)
            db.execute('SAVEPOINT upgrade_capture')
            try:
                db.execute('ALTER TABLE staff_capture_tokens RENAME TO staff_capture_v7')
                db.execute(with_capture)
                db.execute('INSERT INTO staff_capture_tokens SELECT * FROM staff_capture_v7')
                db.execute('DROP TABLE staff_capture_v7')
                db.execute(next(q for q in after.split(';') if 'CREATE INDEX IF NOT EXISTS staff_capture_profile' in q))
                if db.conn.execute('PRAGMA foreign_key_check(staff_capture_tokens)').fetchone():
                    raise RuntimeError('Invalid capture references')
            except Exception:
                db.execute('ROLLBACK TO upgrade_capture')
                raise
            finally:
                db.execute('RELEASE upgrade_capture')
        old = db.conn.execute("SELECT sql FROM sqlite_master WHERE name='staff_handover_log'").fetchone()
        if old and 'schedule_unbind' not in old[0]:
            db.execute('ALTER TABLE staff_handover_log RENAME TO staff_handover_v6')
            db.execute(next(q for q in after.split(';') if 'CREATE TABLE IF NOT EXISTS staff_handover_log' in q))
            db.execute('INSERT INTO staff_handover_log SELECT * FROM staff_handover_v6')
            db.execute('DROP TABLE staff_handover_v6')
    if db.db_type == 'sqlite':
        db.execute('SAVEPOINT duty_v11')
        try:
            for table in ('staff_duty_schedules', 'staff_duty_change_requests'):
                old = db.conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()
                if old and "'absent'" not in old[0]:
                    db.execute(f'ALTER TABLE {table} RENAME TO {table}_v10')
                    db.execute(next(q for q in after.split(';') if f'CREATE TABLE IF NOT EXISTS {table} ' in q))
                    db.execute(f'INSERT INTO {table} SELECT * FROM {table}_v10')
                    db.execute(f'DROP TABLE {table}_v10')
            apply(after)
        except Exception:
            db.execute('ROLLBACK TO duty_v11')
            raise
        finally:
            db.execute('RELEASE duty_v11')
    else:
        apply(after)

    if db.db_type == 'postgres':
        db.execute(script.split('-- PG INVARIANTS')[1].split('-- END PG INVARIANTS')[0])
    else:
        for column in additions_v9:
            if column.split()[0] not in existing('staff_profiles'):
                db.execute('ALTER TABLE staff_profiles ADD COLUMN '+column)
        db.execute(next(line for line in script.splitlines() if line.startswith('CREATE INDEX IF NOT EXISTS staff_recheck_due ')))
        if 'due_date_ve' not in existing('staff_profile_corrections'):
            db.execute('ALTER TABLE staff_profile_corrections ADD COLUMN due_date_ve TEXT')
        fields = {'photo_object_key':'TEXT','photo_mime':'TEXT','photo_size_bytes':'BIGINT',
                  'photo_sha256':'TEXT','photo_captured_at':'TIMESTAMP'}
        table = 'staff_profile_change_requests'
        for name,kind in fields.items():
            if name not in existing(table):
                db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {kind}')
        additions = script.split('photo_captured_at TIMESTAMP,',1)[1].split('\n);',1)[0]
        for line in additions.strip().splitlines():
            column = line.strip().rstrip(',')
            if column.split()[0] not in existing(table):
                db.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
        db.execute(next(line for line in script.splitlines() if line.startswith('CREATE INDEX IF NOT EXISTS staff_change_identity_pending ')))
        _check_capture(db.conn, fields)
        if db.conn.execute('PRAGMA foreign_key_check(staff_apply_capture_tokens)').fetchone():
            raise RuntimeError('Invalid SQLite application capture references')
        _check_corrections(db.conn, script)
        db.execute('''CREATE TRIGGER IF NOT EXISTS staff_keep_owner BEFORE UPDATE ON staff_profiles
            WHEN OLD.recruiter_id IS NOT NEW.recruiter_id OR OLD.invite_link_id IS NOT NEW.invite_link_id
            BEGIN SELECT RAISE(ABORT,'Immutable recruitment attribution'); END''')


def _check_capture(conn, fields):
    def columns(table):
        return {r[1]:(r[2].upper(),r[3]) for r in conn.execute(f'PRAGMA table_info({table})')}
    requests = columns('staff_profile_change_requests')
    expected = {k:('INTEGER' if k in ('created_by','team_id') else 'TIMESTAMP' if k.endswith('_at')
                   else 'BIGINT' if k=='size_bytes' else 'TEXT',int(k not in (
                       'used_at','object_key','mime','size_bytes','sha256','captured_at')))
                for k in 'id token_hash profile_id team_id created_by purpose expires_at used_at object_key mime size_bytes sha256 captured_at created_at'.split()}
    unique = {tuple(c[2] for c in conn.execute('SELECT * FROM pragma_index_info(?)',(idx[1],)))
              for idx in conn.execute('PRAGMA index_list(staff_capture_tokens)') if idx[2] and not idx[4]}
    keys = {(r[3],r[2],r[4]) for r in conn.execute('PRAGMA foreign_key_list(staff_capture_tokens)')}
    idx = [(r[2],r[3]) for r in conn.execute('PRAGMA index_xinfo(staff_capture_profile)') if r[5]]
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='staff_capture_tokens'").fetchone()[0]
    if (conn.execute("SELECT max(version) FROM module_migrations WHERE module='staff'").fetchone()[0]!=11
            or "CHECK(purpose IN ('payout_photo','portrait','front'))" not in ddl
            or columns('staff_capture_tokens')!=expected or any(requests[k]!=(kind,0) for k,kind in fields.items())
            or not {('id',),('token_hash',),('object_key',)} <= unique
            or keys!={('profile_id','staff_profiles','id'),('team_id','users','id'),('created_by','users','id')}
            or idx!=[('profile_id',0),('created_at',1)]):
        raise RuntimeError('Invalid SQLite capture contract')


def _check_corrections(conn, script):
    def normalized(sql):
        return ''.join(sql.replace('IF NOT EXISTS', '').split()).lower()

    for name in ('staff_bind_requests','staff_bind_req_profile','staff_bind_req_account','staff_bind_req_team_pending',
                 'staff_apply_capture_tokens','staff_apply_capture_link','staff_duty_schedules','staff_duty_change_requests','staff_duty_team_day',
                 'staff_duty_one_pending','staff_duty_req_team','staff_profile_corrections','staff_change_attachments','staff_correction_one_active',
                 'staff_correction_team','staff_change_identity_pending','staff_change_attachment_field',
                 'staff_change_attachment_profile'):
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if not ddl or normalized(ddl[0]) not in normalized(script):
            raise RuntimeError('Invalid SQLite staff contract: '+name)
    ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='staff_profile_change_requests'").fetchone()[0]
    for line in script.split('photo_captured_at TIMESTAMP,',1)[1].split('\n);',1)[0].strip().splitlines():
        if normalized(line.rstrip(',')) not in normalized(ddl):
            raise RuntimeError('Invalid SQLite request columns')
