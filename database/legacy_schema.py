from database import provider_secrets
from staff import schema as staff_schema
from desktop_watch import schema as desktop_schema
from types import SimpleNamespace
from users.permissions import DEFAULT_ROLE_PERMISSIONS
import access_policy
import extension_keys
import infinity_archive
import json
import mail_guard
import re
import sms_audit
import sms_billing
import sqlite3
import work_watch


def install(app, deps):
    DBWrapper = deps.DBWrapper
    _SMS_PRICING_ENGINE_HINT = deps._SMS_PRICING_ENGINE_HINT
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    hash_password = deps.hash_password
    sms_billing_segments = deps.sms_billing_segments
    table_columns = deps.table_columns

    def _sms_dispatch_schema(execute, columns):
        execute(sms_audit.GUARD)
        execute(sms_audit.SCHEMA)
        execute(sms_audit.INDEX)
        # Historical pending rows carry no proof that submission never started.
        for name, definition in (
            ('dispatch_state', "TEXT NOT NULL DEFAULT 'legacy'"),
            ('dispatch_token', "TEXT NOT NULL DEFAULT ''"),
            ('dispatch_at', 'TIMESTAMP'),
            ('submitted_at', 'TIMESTAMP'),
            ('quota_reserved_at', 'TIMESTAMP'),
            ('quota_country', 'TEXT'),
            ('retry_history', "TEXT NOT NULL DEFAULT '[]'"),
            *sms_billing.COLUMNS,
        ):
            if name not in columns:
                execute(f"ALTER TABLE sms_records ADD COLUMN {name} {definition}")
        execute("CREATE INDEX IF NOT EXISTS idx_sms_request ON sms_records(created_by,request_id)")
        execute("CREATE INDEX IF NOT EXISTS idx_sms_quota ON sms_records(created_by,COALESCE(quota_reserved_at,created_at))")
        execute("CREATE INDEX IF NOT EXISTS idx_sms_pending ON sms_records(COALESCE(dispatch_at,created_at)) WHERE status='pending'")



    def _init_mail_billing(db):
        # Runtime deployments apply the same additive migration in runtime-grants.sql.
        if db.db_type == 'postgres':
            db.execute("ALTER TABLE email_records ADD COLUMN IF NOT EXISTS billed_micros BIGINT")
        elif 'billed_micros' not in [r[1] for r in db.execute("PRAGMA table_info(email_records)").fetchall()]:
            db.execute("ALTER TABLE email_records ADD COLUMN billed_micros BIGINT")
        db.execute("""CREATE TABLE IF NOT EXISTS mail_billing_baseline (
        id INTEGER PRIMARY KEY CHECK (id=1), micros BIGINT NOT NULL CHECK (micros>=0))""")
        db.execute("""INSERT INTO mail_billing_baseline(id,micros)
        VALUES (1,CAST(ROUND(COALESCE((SELECT unit_price FROM email_config ORDER BY id LIMIT 1),0)*1000000) AS BIGINT))
        ON CONFLICT(id) DO NOTHING""")
        db.commit()


    def _sqlite_login_index(db):
        """Replace the legacy inline UNIQUE without changing IDs or foreign keys."""
        db.commit()
        fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
        db.execute("PRAGMA foreign_keys=OFF")
        try:
            db.execute("BEGIN IMMEDIATE")
            ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()[0]
            updated = re.sub(r'\busername\s+TEXT\s+UNIQUE\s+NOT\s+NULL\b',
                             'username TEXT NOT NULL', ddl, flags=re.I)
            if updated != ddl:
                objects = db.execute("""SELECT sql FROM sqlite_master WHERE tbl_name='users'
                AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
                seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='users'").fetchone()
                db.execute('CREATE TABLE users_rebuild_login ' + updated[updated.index('('):])
                db.execute('INSERT INTO users_rebuild_login SELECT * FROM users')
                db.execute('DROP TABLE users')
                db.execute('ALTER TABLE users_rebuild_login RENAME TO users')
                if seq:
                    db.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='users'", (seq[0],))
                for item in objects:
                    db.execute(item[0])
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS users_live_username
                      ON users(username) WHERE deleted_at IS NULL""")
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            if fk:
                db.execute("PRAGMA foreign_keys=ON")


    def init_db():
        """Initialize database schema. Supports both SQLite and PostgreSQL."""
        db_type = get_db_type()

        if db_type == 'postgres':
            import psycopg2
            conn = psycopg2.connect(app.config['DATABASE_URL'])
            conn.autocommit = True
            cur = conn.cursor()
            # Same UTC session rule as get_db(): the schema backfills and any
            # DEFAULT NOW() value written during bootstrap must be naive UTC.
            cur.execute("SET TIME ZONE 'UTC'")
            # Serialize the whole bootstrap across the many Gunicorn workers that
            # boot simultaneously. Workers queue on a session-level advisory lock;
            # the first one performs CREATE/migration/backfill, the rest wait and,
            # once they enter, find every column/index already present and skip the
            # expensive one-time work (guarded by column-existence checks). This is
            # safe on a brand-new empty DB and prevents concurrent DDL/backfill from
            # saturating the single-CPU Postgres during every restart.
            cur.execute("SET lock_timeout = '120000'")
            cur.execute("SELECT pg_advisory_lock(hashtext('sms_platform_init_db'))")
            _got_init_lock = True
            # Full schema matching SQLite version
            cur.execute("""
            CREATE TABLE IF NOT EXISTS user_categories (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) UNIQUE NOT NULL,
                retention_days INTEGER NOT NULL DEFAULT 0,
                is_default BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username VARCHAR(255) NOT NULL,
                password_hash VARCHAR(255) NOT NULL,
                full_name VARCHAR(255) NOT NULL DEFAULT '',
                role VARCHAR(20) NOT NULL DEFAULT 'team_member',
                team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                daily_limit INTEGER DEFAULT 0,
                permissions TEXT DEFAULT '',
                extnumber VARCHAR(50) DEFAULT NULL,
                country VARCHAR(5) DEFAULT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS contact_groups (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                description TEXT DEFAULT '',
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                phone VARCHAR(50) NOT NULL,
                notes TEXT DEFAULT '',
                remark TEXT DEFAULT '',
                group_id INTEGER REFERENCES contact_groups(id) ON DELETE SET NULL,
                app_name VARCHAR(255) DEFAULT '',
                amount NUMERIC(14,2) DEFAULT 0,
                discount_amount NUMERIC(14,2) DEFAULT 0,
                payment_link TEXT DEFAULT '',
                email VARCHAR(255) DEFAULT '',
                next_follow_up_at TIMESTAMP DEFAULT NULL,
                follow_up_note TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS templates (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                content TEXT NOT NULL,
                category VARCHAR(50) DEFAULT 'general',
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_config (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(40) DEFAULT 'custom',
                host VARCHAR(255) DEFAULT '',
                port INTEGER DEFAULT 587,
                use_ssl BOOLEAN DEFAULT FALSE,
                use_tls BOOLEAN DEFAULT TRUE,
                username VARCHAR(255) DEFAULT '',
                password TEXT DEFAULT '',
                from_email VARCHAR(255) DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_fixed_template (
                id INTEGER PRIMARY KEY,
                subject VARCHAR(500) NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                enabled BOOLEAN NOT NULL DEFAULT FALSE,
                updated_by VARCHAR(255) DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS sms_billing_prices (
                id SERIAL PRIMARY KEY,
                country VARCHAR(20) NOT NULL UNIQUE,
                country_name VARCHAR(40) DEFAULT '',
                unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_records (
                id SERIAL PRIMARY KEY,
                recipient_email VARCHAR(255) NOT NULL,
                contact_name VARCHAR(255) DEFAULT '',
                subject VARCHAR(500) DEFAULT '',
                body TEXT DEFAULT '',
                from_email VARCHAR(255) DEFAULT '',
                app_name VARCHAR(255) DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'simulated', 'suppressed')),
                error_msg TEXT DEFAULT '',
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                job_id VARCHAR(40) DEFAULT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                sent_at TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS email_app_senders (
                id SERIAL PRIMARY KEY,
                app_name VARCHAR(255) NOT NULL,
                from_email VARCHAR(255) NOT NULL DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS email_replies (
                id SERIAL PRIMARY KEY,
                sender_email VARCHAR(255) NOT NULL,
                sender_name VARCHAR(255) DEFAULT '',
                recipient_email VARCHAR(255) DEFAULT '',
                subject VARCHAR(500) DEFAULT '',
                body TEXT DEFAULT '',
                original_record_id INTEGER REFERENCES email_records(id) ON DELETE SET NULL,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
                is_read BOOLEAN NOT NULL DEFAULT FALSE,
                message_id VARCHAR(500) DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS sms_records (
                id SERIAL PRIMARY KEY,
                phone VARCHAR(50) NOT NULL,
                contact_name VARCHAR(255) DEFAULT '',
                content TEXT NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'scheduled', 'delivered', 'verifying')),
                msgid VARCHAR(255) DEFAULT '',
                api_code INTEGER DEFAULT 0,
                api_msg TEXT DEFAULT '',
                api_config_id INTEGER,
                dr_state INTEGER DEFAULT 0,
                dr_checked_at TIMESTAMP,
                delivered_at TIMESTAMP,
                billed_segments INTEGER NOT NULL DEFAULT 1,
                scheduled_at TIMESTAMP,
                sent_at TIMESTAMP,
                request_id VARCHAR(64) DEFAULT '',
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS system_settings (
                key VARCHAR(100) PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS stats_cache (
                cache_key VARCHAR(255) PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_stats_cache_expires ON stats_cache(expires_at);

            CREATE TABLE IF NOT EXISTS sms_api_configs (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL UNIQUE,
                country VARCHAR(10) NOT NULL DEFAULT '',
                domain VARCHAR(500) DEFAULT '',
                spid VARCHAR(255) DEFAULT '',
                api_pwd VARCHAR(255) DEFAULT '',
                sender_name VARCHAR(255) DEFAULT '',
                unit_price NUMERIC(14,4) DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS sms_config (
                id SERIAL PRIMARY KEY,
                domain VARCHAR(500) DEFAULT '',
                spid VARCHAR(255) DEFAULT '',
                api_pwd TEXT DEFAULT '',
                sender_name VARCHAR(255) DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS send_logs (
                id SERIAL PRIMARY KEY,
                action VARCHAR(100) NOT NULL,
                details TEXT DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'info',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS role_permissions (
                role VARCHAR(40) PRIMARY KEY,
                permissions TEXT NOT NULL DEFAULT '',
                label VARCHAR(120) NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS short_links (
                id SERIAL PRIMARY KEY,
                code VARCHAR(16) NOT NULL UNIQUE,
                original_url TEXT NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                last_hit_at TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS team_config (
                id SERIAL PRIMARY KEY,
                team_admin_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
                daily_sms_limit INTEGER DEFAULT 100,
                global_daily_sms_limit INTEGER DEFAULT 0,
                daily_email_limit INTEGER DEFAULT 0,
                global_daily_email_limit INTEGER DEFAULT 0,
                api_config_id INTEGER REFERENCES sms_api_configs(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS voice_config (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(50) NOT NULL DEFAULT 'simulation',
                account_sid VARCHAR(255) DEFAULT '',
                auth_token VARCHAR(255) DEFAULT '',
                from_number VARCHAR(100) DEFAULT '',
                api_domain VARCHAR(500) DEFAULT '',
                voice_appid VARCHAR(255) DEFAULT '',
                voice_accesskey VARCHAR(255) DEFAULT '',
                voice_extnumber VARCHAR(100) DEFAULT '',
                ext_pool_mx VARCHAR(500) DEFAULT '',
                ext_pool_co VARCHAR(500) DEFAULT '',
                ext_pool_pe VARCHAR(500) DEFAULT '',
                api_domain_mx VARCHAR(500) DEFAULT '',
                appid_mx VARCHAR(255) DEFAULT '',
                accesskey_mx VARCHAR(255) DEFAULT '',
                from_number_mx VARCHAR(100) DEFAULT '',
                api_domain_co VARCHAR(500) DEFAULT '',
                appid_co VARCHAR(255) DEFAULT '',
                accesskey_co VARCHAR(255) DEFAULT '',
                from_number_co VARCHAR(100) DEFAULT '',
                api_domain_pe VARCHAR(500) DEFAULT '',
                appid_pe VARCHAR(255) DEFAULT '',
                accesskey_pe VARCHAR(255) DEFAULT '',
                from_number_pe VARCHAR(100) DEFAULT '',
                voice_token VARCHAR(255) DEFAULT '',
                voice_token_expiry BIGINT DEFAULT 0,
                token_mx VARCHAR(255) DEFAULT '',
                token_mx_expiry BIGINT DEFAULT 0,
                token_co VARCHAR(255) DEFAULT '',
                token_co_expiry BIGINT DEFAULT 0,
                token_pe VARCHAR(255) DEFAULT '',
                token_pe_expiry BIGINT DEFAULT 0,
                country VARCHAR(5) DEFAULT '',
                extra TEXT DEFAULT '',
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS voice_configs (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                country VARCHAR(5) NOT NULL DEFAULT '',
                provider VARCHAR(50) NOT NULL DEFAULT 'infin8linx',
                api_domain VARCHAR(500) DEFAULT '',
                voice_appid VARCHAR(255) DEFAULT '',
                voice_accesskey TEXT DEFAULT '',
                from_number VARCHAR(100) DEFAULT '',
                dest_prefix VARCHAR(20) DEFAULT '',
                voice_scheme VARCHAR(10) NOT NULL DEFAULT 'https',
                voice_token TEXT DEFAULT '',
                voice_token_expiry BIGINT DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE(country)
            );

            CREATE TABLE IF NOT EXISTS voice_records (
                id SERIAL PRIMARY KEY,
                phone VARCHAR(50) NOT NULL,
                contact_name VARCHAR(255) DEFAULT '',
                script TEXT NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','initiated','ringing','answered','completed','failed','no-answer','busy','canceled')),
                call_sid VARCHAR(255) DEFAULT '',
                provider VARCHAR(50) DEFAULT '',
                extnumber VARCHAR(100) DEFAULT '',
                country VARCHAR(5) DEFAULT '',
                customuuid VARCHAR(64) DEFAULT '',
                provider_uuid VARCHAR(64) DEFAULT '',
                record_file VARCHAR(255) DEFAULT '',
                hangupcause INTEGER DEFAULT 0,
                answer_at TIMESTAMP,
                duration INTEGER DEFAULT 0,
                price NUMERIC(12,4) DEFAULT 0,
                error_msg TEXT DEFAULT '',
                initiated_at TIMESTAMP,
                finished_at TIMESTAMP,
                callback_received_at TIMESTAMP,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            );
        """)

            # extensions catalog (per-country extension numbers)
            cur.execute("""
            CREATE TABLE IF NOT EXISTS extensions (
                id SERIAL PRIMARY KEY,
                extnumber VARCHAR(100) NOT NULL,
                country VARCHAR(5) NOT NULL DEFAULT '',
                assigned_to INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                UNIQUE(extnumber, country)
            );
        """)

            # Migrations for existing databases - add missing columns
            def pg_column_exists(table, column):
                cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() "
                            "AND table_name=%s AND column_name=%s", (table, column))
                return cur.fetchone() is not None

            def pg_table_exists(table):
                cur.execute("SELECT 1 FROM information_schema.tables WHERE table_name=%s" , (table,))
                return cur.fetchone() is not None


            # user_categories (clasificacion de empleados + retencion de contactos)
            if not pg_table_exists('user_categories'):
                cur.execute("""
                CREATE TABLE user_categories (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100) UNIQUE NOT NULL,
                    retention_days INTEGER NOT NULL DEFAULT 0,
                    is_default BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            if not pg_column_exists('users', 'category_id'):
                cur.execute("ALTER TABLE users ADD COLUMN category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL")

            # email queue: job linkage + attempt counter; queue/jobs/suppression tables
            if not pg_column_exists('email_records', 'job_id'):
                cur.execute("ALTER TABLE email_records ADD COLUMN job_id VARCHAR(40) DEFAULT NULL")
            if not pg_column_exists('email_records', 'attempts'):
                cur.execute("ALTER TABLE email_records ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            # per-APP sender address: which mailbox sent each record + the contact's APP
            if not pg_column_exists('email_records', 'from_email'):
                cur.execute("ALTER TABLE email_records ADD COLUMN from_email VARCHAR(255) DEFAULT ''")
            if not pg_column_exists('email_records', 'app_name'):
                cur.execute("ALTER TABLE email_records ADD COLUMN app_name VARCHAR(255) DEFAULT ''")
            cur.execute("""CREATE TABLE IF NOT EXISTS email_app_senders (
                id SERIAL PRIMARY KEY,
                app_name VARCHAR(255) NOT NULL,
                from_email VARCHAR(255) NOT NULL DEFAULT '',
                from_name VARCHAR(255) DEFAULT '',
                team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP NOT NULL DEFAULT NOW()
            )""")
            if not pg_column_exists('email_app_senders', 'team_creator_id'):
                cur.execute("ALTER TABLE email_app_senders ADD COLUMN team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
            cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS email_sender_team_app ON email_app_senders(team_creator_id,lower(trim(app_name))) WHERE team_creator_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS email_sender_global_app ON email_app_senders(lower(trim(app_name))) WHERE team_creator_id IS NULL;
ALTER TABLE email_app_senders DROP CONSTRAINT IF EXISTS email_app_senders_app_name_key;
ALTER TABLE email_records ADD COLUMN IF NOT EXISTS sender_display_name TEXT;""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_email_records_job ON email_records(job_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_email_records_status ON email_records(status)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_email_records_creator ON email_records(created_by, created_at)")
            # email_config: global email unit price (facturacion global, no por pais).
            if not pg_column_exists('email_config', 'unit_price'):
                cur.execute("ALTER TABLE email_config ADD COLUMN unit_price NUMERIC(14,4) NOT NULL DEFAULT 0")
            cur.execute("""CREATE TABLE IF NOT EXISTS email_jobs (
                job_id VARCHAR(40) PRIMARY KEY,
                status VARCHAR(30) NOT NULL DEFAULT 'queued',
                total INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                suppressed INTEGER NOT NULL DEFAULT 0,
                simulated BOOLEAN NOT NULL DEFAULT FALSE,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                error_msg TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                started_at TIMESTAMP,
                finished_at TIMESTAMP
            )""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_email_jobs_creator ON email_jobs(created_by, created_at)")
            cur.execute("""CREATE TABLE IF NOT EXISTS email_suppressions (
                id SERIAL PRIMARY KEY,
                email VARCHAR(255) NOT NULL UNIQUE,
                reason VARCHAR(20) NOT NULL DEFAULT 'bounce',
                detail TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            )""")
            # Broaden the status check constraint to include pending/suppressed on pre-existing tables.
            cur.execute("""DO $$ BEGIN
                ALTER TABLE email_records DROP CONSTRAINT IF EXISTS email_records_status_check;
                ALTER TABLE email_records ADD CONSTRAINT email_records_status_check
                    CHECK (status IN ('pending','sent','failed','simulated','suppressed'));
            EXCEPTION WHEN OTHERS THEN NULL; END $$;""")
            # 'completed_with_errors' is 21 chars; the original VARCHAR(20) truncated it on PostgreSQL.
            cur.execute("ALTER TABLE email_jobs ALTER COLUMN status TYPE VARCHAR(30)")

            # email_replies: optional link to the contact who wrote back.
            if not pg_column_exists('email_replies', 'contact_id'):
                cur.execute("ALTER TABLE email_replies ADD COLUMN contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL")

            cur.execute("""ALTER TABLE sms_api_configs ADD COLUMN IF NOT EXISTS sms_format TEXT NOT NULL DEFAULT '00';
ALTER TABLE sms_api_configs ADD COLUMN IF NOT EXISTS sms_prefix TEXT NOT NULL DEFAULT '';
""")
            # sms_api_configs: per-country SMS unit price (facturacion por pais).
            if not pg_column_exists('sms_api_configs', 'unit_price'):
                cur.execute("ALTER TABLE sms_api_configs ADD COLUMN unit_price NUMERIC(14,4) DEFAULT 0")
            # team_config: team default country for SMS routing/pricing (mx/co/pe).
            if not pg_column_exists('team_config', 'country'):
                cur.execute("ALTER TABLE team_config ADD COLUMN country VARCHAR(5) DEFAULT ''")
            # team_config: global daily SMS limit (system-wide cap on members)
            if not pg_column_exists('team_config', 'global_daily_sms_limit'):
                cur.execute("ALTER TABLE team_config ADD COLUMN global_daily_sms_limit INTEGER DEFAULT 0")
            # team_config: per-team daily EMAIL limit + global daily EMAIL cap
            if not pg_column_exists('team_config', 'daily_email_limit'):
                cur.execute("ALTER TABLE team_config ADD COLUMN daily_email_limit INTEGER DEFAULT 0")
            if not pg_column_exists('team_config', 'global_daily_email_limit'):
                cur.execute("ALTER TABLE team_config ADD COLUMN global_daily_email_limit INTEGER DEFAULT 0")

            # sms_records: delivery-receipt reconciliation columns + status 'delivered'.
            if not pg_column_exists('sms_records', 'api_config_id'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN api_config_id INTEGER")
            if not pg_column_exists('sms_records', 'dr_state'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN dr_state INTEGER DEFAULT 0")
            if not pg_column_exists('sms_records', 'dr_checked_at'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN dr_checked_at TIMESTAMP")
            if not pg_column_exists('sms_records', 'delivered_at'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN delivered_at TIMESTAMP")
            if not pg_column_exists('sms_records', 'request_id'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN request_id VARCHAR(64) DEFAULT ''")
            cur.execute("SELECT * FROM sms_records LIMIT 0")
            _sms_dispatch_schema(cur.execute, {c[0] for c in cur.description})
            cur.execute(extension_keys.SCHEMA)
            if not pg_column_exists('sms_records', 'billed_segments'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN billed_segments INTEGER NOT NULL DEFAULT 1")
                # One-time backfill: re-rate historical rows with the commercial rule.
                # Do it in ONE short transaction with executemany (instead of thousands
                # of auto-committed round trips) to minimize lock/CPU while other
                # Gunicorn workers queue on the advisory lock.
                cur.execute("SELECT id, content FROM sms_records")
                _backfill = [(sms_billing_segments(content or ''), rid) for rid, content in cur.fetchall()]
                if _backfill:
                    cur.execute("BEGIN")
                    try:
                        cur.executemany(
                            "UPDATE sms_records SET billed_segments=%s WHERE id=%s", _backfill)
                        cur.execute("COMMIT")
                    except Exception:
                        cur.execute("ROLLBACK")
                        raise
                # Speed up dashboard SUM / group-by aggregation.
                cur.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)")
            # Bounded contact-list aggregation: index the aggregation columns so the
            # 180-day window GROUP BY on the large history tables stays cheap.
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_created_at ON sms_records(created_at)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_phone ON sms_records(phone)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_phone ON voice_records(phone)")
            # Widen the status CHECK constraint to allow 'delivered' (final delivery).
            cur.execute("""
            SELECT conname FROM pg_constraint
            WHERE conrelid='sms_records'::regclass AND contype='c'
              AND pg_get_constraintdef(oid) LIKE '%status%'
            LIMIT 1
        """)
            row = cur.fetchone()
            conname = row[0] if row else None
            if conname:
                cur.execute("""
                SELECT pg_get_constraintdef(oid) FROM pg_constraint
                WHERE conrelid='sms_records'::regclass AND conname=%s
            """, (conname,))
                defn = cur.fetchone()[0]
                if ('delivered' not in defn) or ('verifying' not in defn):
                    cur.execute(f'ALTER TABLE sms_records DROP CONSTRAINT "{conname}"')
                    cur.execute("ALTER TABLE sms_records ADD CONSTRAINT sms_records_status_check CHECK(status IN ('pending','sent','failed','scheduled','delivered','verifying'))")
            cur.execute("SELECT id FROM user_categories WHERE is_default=TRUE LIMIT 1")
            if cur.fetchone() is None:
                cur.execute(
                    "INSERT INTO user_categories (name, retention_days, is_default) VALUES (%s, %s, TRUE)",
                    ('General', 7)
                )

            # Migration: retention days must be within 1..7. Clamp existing rows.
            try:
                cur.execute(
                    "UPDATE user_categories SET retention_days = 7 WHERE retention_days > 7 "
                    "OR retention_days < 1 OR retention_days IS NULL"
                )
            except Exception as _e:
                print(f"Clamp retention_days (PG) warning: {_e}")
                try:
                    conn.rollback()
                except Exception:
                    pass

            # users migrations
            if not pg_column_exists('users', 'team_creator_id'):
                cur.execute("ALTER TABLE users ADD COLUMN team_creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
            if not pg_column_exists('users', 'daily_limit'):
                cur.execute("ALTER TABLE users ADD COLUMN daily_limit INTEGER DEFAULT 0")
            if not pg_column_exists('users', 'permissions'):
                cur.execute("ALTER TABLE users ADD COLUMN permissions TEXT DEFAULT ''")
            if not pg_column_exists('users', 'last_login_ip'):
                cur.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT DEFAULT ''")
            if not pg_column_exists('users', 'last_login_at'):
                cur.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT DEFAULT NULL")
            if not pg_column_exists('users', 'session_token'):
                cur.execute("ALTER TABLE users ADD COLUMN session_token TEXT DEFAULT ''")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_by INTEGER")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_live_username ON users(username) WHERE deleted_at IS NULL")
            cur.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_username_key")
            # role_permissions: add display label (custom roles created by admin)
            if not pg_column_exists('role_permissions', 'label'):
                cur.execute("ALTER TABLE role_permissions ADD COLUMN label VARCHAR(120) NOT NULL DEFAULT ''")
            # Update role check constraint - allow custom roles (e.g. data analysts)
            # created by the system admin. Drop the legacy 3-role CHECK so custom
            # role keys (like 'data_specialist') can be stored.
            try:
                cur.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check")
                cur.execute("UPDATE users SET role='team_member' WHERE role='employee'")
            except Exception:
                pass

            # contacts migrations
            if not pg_column_exists('contacts', 'remark'):
                cur.execute("ALTER TABLE contacts ADD COLUMN remark TEXT DEFAULT ''")
            if not pg_column_exists('contacts', 'created_by'):
                cur.execute("ALTER TABLE contacts ADD COLUMN created_by INTEGER")
            if not pg_column_exists('contacts', 'app_name'):
                cur.execute("ALTER TABLE contacts ADD COLUMN app_name VARCHAR(255) DEFAULT ''")
            if not pg_column_exists('contacts', 'amount'):
                cur.execute("ALTER TABLE contacts ADD COLUMN amount NUMERIC(14,2) DEFAULT 0")
            if not pg_column_exists('contacts', 'discount_amount'):
                cur.execute("ALTER TABLE contacts ADD COLUMN discount_amount NUMERIC(14,2) DEFAULT 0")
            if not pg_column_exists('contacts', 'payment_link'):
                cur.execute("ALTER TABLE contacts ADD COLUMN payment_link TEXT DEFAULT ''")
            if not pg_column_exists('contacts', 'email'):
                cur.execute("ALTER TABLE contacts ADD COLUMN email VARCHAR(255) DEFAULT ''")
            if not pg_column_exists('contacts', 'next_follow_up_at'):
                cur.execute("ALTER TABLE contacts ADD COLUMN next_follow_up_at TIMESTAMP DEFAULT NULL")
            if not pg_column_exists('contacts', 'follow_up_note'):
                cur.execute("ALTER TABLE contacts ADD COLUMN follow_up_note TEXT DEFAULT ''")

            # contact_groups migrations: created_by lets members validate ownership of a group.
            if not pg_column_exists('contact_groups', 'created_by'):
                cur.execute("ALTER TABLE contact_groups ADD COLUMN created_by INTEGER REFERENCES users(id) ON DELETE SET NULL")

            # sms_records migrations
            if not pg_column_exists('sms_records', 'msgid'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN msgid VARCHAR(255) DEFAULT ''")
            if not pg_column_exists('sms_records', 'api_code'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN api_code INTEGER DEFAULT 0")
            if not pg_column_exists('sms_records', 'api_msg'):
                cur.execute("ALTER TABLE sms_records ADD COLUMN api_msg TEXT DEFAULT ''")
            sms_billing.install_views(cur.execute, True)

            # voice_config migrations (infin8linx provider fields).
            # Each entry is (column, base SQL type). The DEFAULT is appended below
            # (BIGINT -> 0, everything else -> '') so the type must NOT already
            # contain a DEFAULT clause (that would yield "TYPE DEFAULT x DEFAULT y",
            # invalid SQL, which crashes worker startup on existing PostgreSQL DBs).
            for _col, _type in (
                ('voice_appid', 'VARCHAR(255)'),
                ('voice_accesskey', 'VARCHAR(255)'),
                ('voice_extnumber', 'VARCHAR(100)'),
                ('ext_pool_mx', 'VARCHAR(500)'),
                ('ext_pool_co', 'VARCHAR(500)'),
                ('ext_pool_pe', 'VARCHAR(500)'),
                ('voice_token', 'VARCHAR(255)'),
                ('voice_token_expiry', 'BIGINT'),
                # Per-country Infinity credentials/pools
                ('api_domain_mx', 'VARCHAR(500)'),
                ('appid_mx', 'VARCHAR(255)'),
                ('accesskey_mx', 'VARCHAR(255)'),
                ('from_number_mx', 'VARCHAR(100)'),
                ('api_domain_co', 'VARCHAR(500)'),
                ('appid_co', 'VARCHAR(255)'),
                ('accesskey_co', 'VARCHAR(255)'),
                ('from_number_co', 'VARCHAR(100)'),
                ('api_domain_pe', 'VARCHAR(500)'),
                ('appid_pe', 'VARCHAR(255)'),
                ('accesskey_pe', 'VARCHAR(255)'),
                ('from_number_pe', 'VARCHAR(100)'),
                ('token_mx', 'VARCHAR(255)'),
                ('token_mx_expiry', 'BIGINT'),
                ('token_co', 'VARCHAR(255)'),
                ('token_co_expiry', 'BIGINT'),
                ('token_pe', 'VARCHAR(255)'),
                ('token_pe_expiry', 'BIGINT'),
                ('country', 'VARCHAR(5)'),
            ):
                if not pg_column_exists('voice_config', _col):
                    _default = '0' if _type.upper().startswith('BIGINT') else "''"
                    cur.execute(f"ALTER TABLE voice_config ADD COLUMN {_col} {_type} DEFAULT {_default}")
            if not pg_column_exists('voice_records', 'extnumber'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN extnumber VARCHAR(100) DEFAULT ''")
            if not pg_column_exists('voice_records', 'country'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN country VARCHAR(5) DEFAULT ''")
            # voice_records: CDR/callback correlation and call outcome fields
            if not pg_column_exists('voice_records', 'customuuid'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN customuuid VARCHAR(64) DEFAULT ''")
            if not pg_column_exists('voice_records', 'provider_uuid'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN provider_uuid VARCHAR(64) DEFAULT ''")
            if not pg_column_exists('voice_records', 'record_file'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN record_file VARCHAR(255) DEFAULT ''")
            if not pg_column_exists('voice_records', 'hangupcause'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN hangupcause INTEGER DEFAULT 0")
            if not pg_column_exists('voice_records', 'answer_at'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN answer_at TIMESTAMP")
            if not pg_column_exists('voice_records', 'callback_received_at'):
                cur.execute("ALTER TABLE voice_records ADD COLUMN callback_received_at TIMESTAMP")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_customuuid ON voice_records(customuuid)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_provider_uuid ON voice_records(provider_uuid)")
            # voice_configs: detected protocol (https by default; test connection
            # may persist 'http' if the provider answers plaintext on the port).
            if not pg_column_exists('voice_configs', 'voice_scheme'):
                cur.execute("ALTER TABLE voice_configs ADD COLUMN voice_scheme VARCHAR(10) NOT NULL DEFAULT 'https'")
            if not pg_column_exists('voice_configs', 'dest_prefix'):
                cur.execute("ALTER TABLE voice_configs ADD COLUMN dest_prefix VARCHAR(20) DEFAULT ''")

            # users: per-user fixed extension (asignacion de telefono/ext fija)
            if not pg_column_exists('users', 'extnumber'):
                cur.execute("ALTER TABLE users ADD COLUMN extnumber VARCHAR(50) DEFAULT NULL")
            if not pg_column_exists('users', 'country'):
                cur.execute("ALTER TABLE users ADD COLUMN country VARCHAR(5) DEFAULT NULL")
            if not pg_column_exists('users', 'category_id'):
                cur.execute("ALTER TABLE users ADD COLUMN category_id INTEGER REFERENCES user_categories(id) ON DELETE SET NULL")

            # Create default admin
            cur.execute("SELECT id FROM users WHERE username='admin'")
            if cur.fetchone() is None:
                pw_hash = hash_password('admin123')
                cur.execute(
                    "INSERT INTO users (username, password_hash, full_name, role) VALUES (%s, %s, %s, %s)",
                    ('admin', pw_hash, 'Administrador', 'admin')
                )
            # Create default sms_config
            cur.execute("SELECT id FROM sms_config LIMIT 1")
            if cur.fetchone() is None:
                cur.execute("INSERT INTO sms_config (domain, spid, api_pwd, sender_name) VALUES ('', '', '', '')")
            # Create default sms_api_configs
            cur.execute("SELECT id FROM sms_api_configs LIMIT 1")
            if cur.fetchone() is None:
                # Try to migrate from sms_config
                cur.execute("SELECT domain, spid, api_pwd, sender_name FROM sms_config LIMIT 1")
                old = cur.fetchone()
                if old:
                    cur.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', %s, %s, %s, %s)",
                                (old[0] or '', old[1] or '', provider_secrets.seal('sms_api_configs.api_pwd', old[2] or ''), old[3] or ''))
                else:
                    cur.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', '', '', '', '')")
                cur.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
            # Create default role_permissions. Seed team_admin/team_member with
            # sensible defaults so fresh installs do not show a blank sidebar;
            # admin permissions are hard-coded in /api/auth/me.
            cur.execute("SELECT role FROM role_permissions LIMIT 1")
            if cur.fetchone() is None:
                cur.execute("INSERT INTO role_permissions (role, permissions) VALUES (%s, %s)",
                            ('admin', '[]'))
                cur.execute("INSERT INTO role_permissions (role, permissions) VALUES (%s, %s)",
                            ('team_admin', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_admin'])))
                cur.execute("INSERT INTO role_permissions (role, permissions) VALUES (%s, %s)",
                            ('team_member', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_member'])))
            # Create default voice_config
            cur.execute("SELECT id FROM voice_config LIMIT 1")
            if cur.fetchone() is None:
                cur.execute("INSERT INTO voice_config (provider, account_sid, auth_token, from_number, is_active) VALUES ('simulation', '', '', '', TRUE)")

            # Seed voice_configs (one row per country, like sms_api_configs) and
            # migrate any per-country values from the legacy single voice_config row.
            cur.execute("SELECT COUNT(*) AS cnt FROM voice_configs")
            _cnt_row = cur.fetchone()
            _cnt = _cnt_row['cnt'] if isinstance(_cnt_row, dict) else (_cnt_row[0] if _cnt_row else 0)
            if _cnt == 0:
                cur.execute(
                    "SELECT api_domain_mx, appid_mx, accesskey_mx, from_number_mx, token_mx, token_mx_expiry,"
                    " api_domain_co, appid_co, accesskey_co, from_number_co, token_co, token_co_expiry,"
                    " api_domain_pe, appid_pe, accesskey_pe, from_number_pe, token_pe, token_pe_expiry"
                    " FROM voice_config ORDER BY id LIMIT 1"
                )
                legacy = cur.fetchone()
                defaults = [
                    ('Mexico', 'mx'), ('Colombia', 'co'), ('Peru', 'pe'),
                ]
                offsets = {'mx': 0, 'co': 6, 'pe': 12}
                for name, cc in defaults:
                    off = offsets[cc]
                    domain = (legacy[off + 0] if legacy else '') or ''
                    appid = (legacy[off + 1] if legacy else '') or ''
                    accesskey = (legacy[off + 2] if legacy else '') or ''
                    from_num = (legacy[off + 3] if legacy else '') or ''
                    token = (legacy[off + 4] if legacy else '') or ''
                    token_exp = int(legacy[off + 5] or 0) if legacy else 0
                    provider = 'infin8linx' if (domain and appid and accesskey) else 'simulation'
                    cur.execute(
                        "INSERT INTO voice_configs (name, country, provider, api_domain, voice_appid, voice_accesskey,"
                        " from_number, voice_token, voice_token_expiry, is_active) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE)",
                        (name, cc, provider, domain, appid, provider_secrets.seal('voice_configs.voice_accesskey', accesskey),
                         from_num, provider_secrets.seal('voice_configs.voice_token', token), token_exp)
                    )

            # Performance indexes (idempotent). Critical for large teams:
            # the send_logs page and SMS records/statistics pages sort/filter by
            # these columns. Without indexes every request does a full table scan
            # and sort, which degrades linearly with row count.
            index_statements = [
                # Activity logs (admin log page): ORDER BY created_at DESC
                "CREATE INDEX IF NOT EXISTS idx_send_logs_created_at ON send_logs(created_at DESC)",
                # SMS records: list filtering by owner + time range, plus scheduling
                "CREATE INDEX IF NOT EXISTS idx_sms_records_created_by ON sms_records(created_by)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_created_at ON sms_records(created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_status_created_at ON sms_records(status, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_status_sent_at ON sms_records(status, sent_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_scheduled ON sms_records(status, scheduled_at)",
                # Contacts/groups lookups used by team-scoped queries
                "CREATE INDEX IF NOT EXISTS idx_contacts_created_by ON contacts(created_by)",
                "CREATE INDEX IF NOT EXISTS idx_contacts_group_id ON contacts(group_id)",
                "CREATE INDEX IF NOT EXISTS idx_voice_records_created_by ON voice_records(created_by)",
                "CREATE INDEX IF NOT EXISTS idx_voice_records_created_at ON voice_records(created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_voice_records_status_created_at ON voice_records(status, created_at DESC)",
            ]
            # Use a session-level advisory lock so that multiple Gunicorn workers
            # booting at the same time do not race to create identically named
            # indexes (CREATE INDEX IF NOT EXISTS is not concurrency-safe under
            # concurrent DDL). Only one worker proceeds; others block here then
            # find all indexes already present.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('sms_platform_init_indexes'))")
            for stmt in index_statements:
                try:
                    cur.execute(stmt)
                except Exception as e:
                    # A missing table/column shouldn't block startup.
                    print(f"Index warning: {e}")
            conn.commit()
            staff_schema.init(DBWrapper(conn, "postgres"))
            desktop_schema.init(DBWrapper(conn, "postgres"))
            access_policy.init_policy(DBWrapper(conn, "postgres"))
            _init_mail_billing(DBWrapper(conn, "postgres"))
            infinity_archive.init(DBWrapper(conn, "postgres"))
            mail_guard.init(DBWrapper(conn, "postgres"))
            work_watch.init(DBWrapper(conn, "postgres"))
            # Release the bootstrap session-level advisory lock so the next worker
            # waiting on it can proceed (the connection close would also release it).
            try:
                cur.execute("SELECT pg_advisory_unlock(hashtext('sms_platform_init_db'))")
            except Exception:
                pass
            # Migration (legacy SMS country): normalise any sms_api_configs.country
            # that stored a display name / empty value instead of the ISO code, so
            # the country-driven lookup (get_sms_config_for_country) can always
            # resolve them. Idempotent; only touches rows whose value is not an
            # ISO code. Mirrors the JS _countryFromNameOrCode inference.
            _sms_country_norm_pg = (
                "UPDATE sms_api_configs SET country = CASE %s ELSE country END"
                % " ".join(
                    "WHEN LOWER(BTRIM(country)) IN (%s) THEN '%s'" % (
                        ','.join("'" + a + "'" for a in aliases), iso
                    ) for iso, aliases in (
                        ('mx', ('mexico', 'mex', 'méx')),
                        ('co', ('colombia', 'col')),
                        ('pe', ('peru', 'per')),
                        ('ar', ('argentina', 'arg')),
                    )
                )
            )
            # Only touch rows that actually hold a legacy display name; already-ISO
            # rows (e.g. 'MX') are left untouched (no accidental NULL writes).
            _sms_country_norm_pg += (
                " WHERE LOWER(BTRIM(country)) IN "
                "('mexico','mex','méx','colombia','col','peru','per','argentina','arg')"
            )
            try:
                cur.execute(_sms_country_norm_pg)
                conn.commit()
            except Exception as e:
                print(f"Normalise SMS country (PG) warning: {e}")
                try:
                    conn.rollback()
                except Exception:
                    pass

            cur.close()
            conn.close()
        else:
            # SQLite
            db = sqlite3.connect(app.config['DATABASE'])
            db.executescript('''
            CREATE TABLE IF NOT EXISTS user_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                retention_days INTEGER NOT NULL DEFAULT 0,
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'team_member',
                team_creator_id INTEGER,
                category_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                daily_limit INTEGER DEFAULT 0,
                session_token TEXT DEFAULT '',
                extnumber TEXT DEFAULT NULL,
                country TEXT DEFAULT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (team_creator_id) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (category_id) REFERENCES user_categories(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS contact_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                notes TEXT DEFAULT '',
                remark TEXT DEFAULT '',
                group_id INTEGER,
                app_name TEXT DEFAULT '',
                amount REAL DEFAULT 0,
                discount_amount REAL DEFAULT 0,
                payment_link TEXT DEFAULT '',
                email TEXT DEFAULT '',
                next_follow_up_at TEXT DEFAULT NULL,
                follow_up_note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (group_id) REFERENCES contact_groups(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS email_config (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT DEFAULT 'custom',
                host TEXT DEFAULT '',
                port INTEGER DEFAULT 587,
                use_ssl INTEGER DEFAULT 0,
                use_tls INTEGER DEFAULT 1,
                username TEXT DEFAULT '',
                password TEXT DEFAULT '',
                from_email TEXT DEFAULT '',
                from_name TEXT DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_fixed_template (
                id INTEGER PRIMARY KEY,
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                updated_by TEXT DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sms_billing_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                country TEXT NOT NULL UNIQUE,
                country_name TEXT DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_email TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                body TEXT DEFAULT '',
                from_email TEXT DEFAULT '',
                app_name TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'simulated', 'suppressed')),
                error_msg TEXT DEFAULT '',
                created_by INTEGER,
                job_id TEXT DEFAULT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                sent_at TEXT,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS email_app_senders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_name TEXT NOT NULL,
                from_email TEXT NOT NULL DEFAULT '',
                from_name TEXT DEFAULT '',
                team_creator_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_email TEXT NOT NULL,
                sender_name TEXT DEFAULT '',
                recipient_email TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                body TEXT DEFAULT '',
                original_record_id INTEGER,
                created_by INTEGER,
                contact_id INTEGER,
                is_read INTEGER NOT NULL DEFAULT 0,
                message_id TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (original_record_id) REFERENCES email_records(id) ON DELETE SET NULL,
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                content TEXT NOT NULL,
                category TEXT DEFAULT 'general',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sms_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed', 'scheduled', 'delivered', 'verifying')),
                msgid TEXT DEFAULT '',
                api_code INTEGER DEFAULT 0,
                api_msg TEXT DEFAULT '',
                api_config_id INTEGER,
                dr_state INTEGER DEFAULT 0,
                dr_checked_at TEXT,
                delivered_at TEXT,
                billed_segments INTEGER NOT NULL DEFAULT 1,
                scheduled_at TEXT,
                sent_at TEXT,
                request_id TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS stats_cache (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_stats_cache_expires ON stats_cache(expires_at);

            CREATE TABLE IF NOT EXISTS sms_api_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                country TEXT NOT NULL DEFAULT '',
                domain TEXT DEFAULT '',
                spid TEXT DEFAULT '',
                api_pwd TEXT DEFAULT '',
                sender_name TEXT DEFAULT '',
                unit_price REAL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS send_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                details TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'info',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS role_permissions (
                role TEXT PRIMARY KEY,
                permissions TEXT NOT NULL DEFAULT '',
                label TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS voice_config (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL DEFAULT 'simulation',
                account_sid TEXT DEFAULT '',
                auth_token TEXT DEFAULT '',
                from_number TEXT DEFAULT '',
                api_domain TEXT DEFAULT '',
                voice_appid TEXT DEFAULT '',
                voice_accesskey TEXT DEFAULT '',
                voice_extnumber TEXT DEFAULT '',
                ext_pool_mx TEXT DEFAULT '',
                ext_pool_co TEXT DEFAULT '',
                ext_pool_pe TEXT DEFAULT '',
                api_domain_mx TEXT DEFAULT '',
                appid_mx TEXT DEFAULT '',
                accesskey_mx TEXT DEFAULT '',
                from_number_mx TEXT DEFAULT '',
                api_domain_co TEXT DEFAULT '',
                appid_co TEXT DEFAULT '',
                accesskey_co TEXT DEFAULT '',
                from_number_co TEXT DEFAULT '',
                api_domain_pe TEXT DEFAULT '',
                appid_pe TEXT DEFAULT '',
                accesskey_pe TEXT DEFAULT '',
                from_number_pe TEXT DEFAULT '',
                voice_token TEXT DEFAULT '',
                voice_token_expiry INTEGER DEFAULT 0,
                token_mx TEXT DEFAULT '',
                token_mx_expiry INTEGER DEFAULT 0,
                token_co TEXT DEFAULT '',
                token_co_expiry INTEGER DEFAULT 0,
                token_pe TEXT DEFAULT '',
                token_pe_expiry INTEGER DEFAULT 0,
                extra TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS voice_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                country TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'infin8linx',
                api_domain TEXT DEFAULT '',
                voice_appid TEXT DEFAULT '',
                voice_accesskey TEXT DEFAULT '',
                from_number TEXT DEFAULT '',
                dest_prefix TEXT DEFAULT '',
                voice_scheme TEXT NOT NULL DEFAULT 'https',
                voice_token TEXT DEFAULT '',
                voice_token_expiry INTEGER DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(country)
            );
            CREATE TABLE IF NOT EXISTS voice_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                contact_name TEXT DEFAULT '',
                script TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','initiated','ringing','answered','completed','failed','no-answer','busy','canceled')),
                call_sid TEXT DEFAULT '',
                provider TEXT DEFAULT '',
                extnumber TEXT DEFAULT '',
                country TEXT DEFAULT '',
                customuuid TEXT DEFAULT '',
                provider_uuid TEXT DEFAULT '',
                record_file TEXT DEFAULT '',
                hangupcause INTEGER DEFAULT 0,
                answer_at TEXT,
                duration INTEGER DEFAULT 0,
                price REAL DEFAULT 0,
                error_msg TEXT DEFAULT '',
                initiated_at TEXT,
                finished_at TEXT,
                callback_received_at TEXT,
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_voice_records_created_by ON voice_records(created_by);
            CREATE INDEX IF NOT EXISTS idx_voice_records_created_at ON voice_records(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_voice_records_status_created_at ON voice_records(status, created_at DESC);

            CREATE TABLE IF NOT EXISTS extensions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                extnumber TEXT NOT NULL,
                country TEXT NOT NULL DEFAULT '',
                assigned_to INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(extnumber, country),
                FOREIGN KEY (assigned_to) REFERENCES users(id) ON DELETE SET NULL
            );

        ''')
            # Create default admin if not exists
            cursor = db.execute("SELECT id FROM users WHERE username='admin'")
            if cursor.fetchone() is None:
                pw_hash = hash_password('admin123')
                db.execute(
                    "INSERT INTO users (username, password_hash, full_name, role) VALUES (?, ?, ?, ?)",
                    ('admin', pw_hash, 'Administrador', 'admin')
                )
            # Create default sms_api_configs if not exists
            cursor = db.execute("SELECT id FROM sms_api_configs LIMIT 1")
            if cursor.fetchone() is None:
                db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', '', '', '', '')")
                db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
            # Create default role_permissions. Seed team_admin/team_member with
            # sensible defaults so fresh installs do not show a blank sidebar.
            cursor = db.execute("SELECT role FROM role_permissions LIMIT 1")
            if cursor.fetchone() is None:
                db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)",
                           ('admin', '[]'))
                db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)",
                           ('team_admin', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_admin'])))
                db.execute("INSERT INTO role_permissions (role, permissions) VALUES (?, ?)",
                           ('team_member', json.dumps(DEFAULT_ROLE_PERMISSIONS['team_member'])))
                db.commit()
            # Create default voice_config if not exists
            cursor = db.execute("SELECT id FROM voice_config LIMIT 1")
            if cursor.fetchone() is None:
                db.execute("INSERT INTO voice_config (provider, account_sid, auth_token, from_number, is_active) VALUES ('simulation', '', '', '', 1)")
                db.commit()
            # Seed voice_configs (one row per country, like sms_api_configs) and
            # migrate any per-country values from the legacy single voice_config row.
            cursor = db.execute("SELECT COUNT(*) AS cnt FROM voice_configs")
            _cnt_row = cursor.fetchone()
            _cnt = _cnt_row['cnt'] if isinstance(_cnt_row, dict) else (_cnt_row[0] if _cnt_row else 0)
            if _cnt == 0:
                legacy = db.execute(
                    "SELECT api_domain_mx, appid_mx, accesskey_mx, from_number_mx, token_mx, token_mx_expiry,"
                    " api_domain_co, appid_co, accesskey_co, from_number_co, token_co, token_co_expiry,"
                    " api_domain_pe, appid_pe, accesskey_pe, from_number_pe, token_pe, token_pe_expiry"
                    " FROM voice_config ORDER BY id LIMIT 1"
                ).fetchone()
                defaults = [('Mexico', 'mx'), ('Colombia', 'co'), ('Peru', 'pe')]
                offsets = {'mx': 0, 'co': 6, 'pe': 12}
                for name, cc in defaults:
                    off = offsets[cc]
                    domain = (legacy[off + 0] if legacy else '') or ''
                    appid = (legacy[off + 1] if legacy else '') or ''
                    accesskey = (legacy[off + 2] if legacy else '') or ''
                    from_num = (legacy[off + 3] if legacy else '') or ''
                    token = (legacy[off + 4] if legacy else '') or ''
                    token_exp = int(legacy[off + 5] or 0) if legacy else 0
                    provider = 'infin8linx' if (domain and appid and accesskey) else 'simulation'
                    db.execute(
                        "INSERT INTO voice_configs (name, country, provider, api_domain, voice_appid, voice_accesskey,"
                        " from_number, voice_token, voice_token_expiry, is_active) VALUES (?,?,?,?,?,?,?,?,?,1)",
                        (name, cc, provider, domain, appid, provider_secrets.seal('voice_configs.voice_accesskey', accesskey),
                         from_num, provider_secrets.seal('voice_configs.voice_token', token), token_exp)
                    )
                db.commit()
            # Migration: add new columns if they don't exist
            try:
                db.execute("ALTER TABLE sms_config ADD COLUMN domain TEXT DEFAULT ''")
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE sms_config ADD COLUMN spid TEXT DEFAULT ''")
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE sms_config ADD COLUMN api_pwd TEXT DEFAULT ''")
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE sms_records ADD COLUMN msgid TEXT DEFAULT ''")
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE sms_records ADD COLUMN api_code INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE sms_records ADD COLUMN api_msg TEXT DEFAULT ''")
            except Exception:
                pass
            db.commit()
            # Migration: add remark column to contacts if not exists
            try:
                db.execute("ALTER TABLE contacts ADD COLUMN remark TEXT DEFAULT ''")
                db.commit()
            except Exception:
                pass
            # Migration: add created_by to contacts if missing (older SQLite DBs)
            try:
                db.execute("ALTER TABLE contacts ADD COLUMN created_by INTEGER")
                db.commit()
            except Exception:
                pass
            # Migration: add created_by to contact_groups if missing (older SQLite DBs)
            try:
                db.execute("ALTER TABLE contact_groups ADD COLUMN created_by INTEGER")
                db.commit()
            except Exception:
                pass
            # Migration: contact extra fields (app/amount/discount/payment link)
            for _col, _type in (
                ("app_name", "TEXT DEFAULT ''"),
                ("amount", "REAL DEFAULT 0"),
                ("discount_amount", "REAL DEFAULT 0"),
                ("payment_link", "TEXT DEFAULT ''"),
            ):
                try:
                    db.execute(f"ALTER TABLE contacts ADD COLUMN {_col} {_type}")
                    db.commit()
                except Exception:
                    pass
            # Migration: voice_config extra columns for infin8linx provider
            for _col, _type in (
                ("voice_appid", "TEXT DEFAULT ''"),
                ("voice_accesskey", "TEXT DEFAULT ''"),
                ("voice_extnumber", "TEXT DEFAULT ''"),
                ("ext_pool_mx", "TEXT DEFAULT ''"),
                ("ext_pool_co", "TEXT DEFAULT ''"),
                ("ext_pool_pe", "TEXT DEFAULT ''"),
                ("voice_token", "TEXT DEFAULT ''"),
                ("voice_token_expiry", "INTEGER DEFAULT 0"),
                ("api_domain_mx", "TEXT DEFAULT ''"),
                ("appid_mx", "TEXT DEFAULT ''"),
                ("accesskey_mx", "TEXT DEFAULT ''"),
                ("from_number_mx", "TEXT DEFAULT ''"),
                ("api_domain_co", "TEXT DEFAULT ''"),
                ("appid_co", "TEXT DEFAULT ''"),
                ("accesskey_co", "TEXT DEFAULT ''"),
                ("from_number_co", "TEXT DEFAULT ''"),
                ("api_domain_pe", "TEXT DEFAULT ''"),
                ("appid_pe", "TEXT DEFAULT ''"),
                ("accesskey_pe", "TEXT DEFAULT ''"),
                ("from_number_pe", "TEXT DEFAULT ''"),
                ("token_mx", "TEXT DEFAULT ''"),
                ("token_mx_expiry", "INTEGER DEFAULT 0"),
                ("token_co", "TEXT DEFAULT ''"),
                ("token_co_expiry", "INTEGER DEFAULT 0"),
                ("token_pe", "TEXT DEFAULT ''"),
                ("token_pe_expiry", "INTEGER DEFAULT 0"),
                ("country", "TEXT DEFAULT ''"),
            ):
                try:
                    db.execute(f"ALTER TABLE voice_config ADD COLUMN {_col} {_type}")
                    db.commit()
                except Exception:
                    pass
            # Migration: record the extension used per call
            try:
                db.execute("ALTER TABLE voice_records ADD COLUMN extnumber TEXT DEFAULT ''")
                db.commit()
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE voice_records ADD COLUMN country TEXT DEFAULT ''")
                db.commit()
            except Exception:
                pass
            # Migration: CDR/callback correlation + outcome fields
            for _col, _type in (
                ("customuuid", "TEXT DEFAULT ''"),
                ("provider_uuid", "TEXT DEFAULT ''"),
                ("record_file", "TEXT DEFAULT ''"),
                ("hangupcause", "INTEGER DEFAULT 0"),
                ("answer_at", "TEXT"),
                ("callback_received_at", "TEXT"),
            ):
                try:
                    db.execute(f"ALTER TABLE voice_records ADD COLUMN {_col} {_type}")
                    db.commit()
                except Exception:
                    pass
            try:
                db.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_customuuid ON voice_records(customuuid)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_voice_records_provider_uuid ON voice_records(provider_uuid)")
                db.commit()
            except Exception:
                pass
            # Migration: voice_configs detected protocol (https default)
            try:
                db.execute("ALTER TABLE voice_configs ADD COLUMN voice_scheme TEXT NOT NULL DEFAULT 'https'")
                db.commit()
            except Exception:
                pass
            try:
                db.execute("ALTER TABLE voice_configs ADD COLUMN dest_prefix TEXT DEFAULT ''")
                db.commit()
            except Exception:
                pass
            # Migration: add team_creator_id to users if not exists
            try:
                db.execute("ALTER TABLE users ADD COLUMN team_creator_id INTEGER")
                db.commit()
            except Exception:
                pass
            # Migration: update old 'employee' role to 'team_member'
            try:
                db.execute("UPDATE users SET role='team_member' WHERE role='employee'")
                db.commit()
            except Exception:
                pass
            # Migration: add daily_limit to users if not exists
            try:
                db.execute("ALTER TABLE users ADD COLUMN daily_limit INTEGER DEFAULT 0")
                db.commit()
            except Exception:
                pass
            # Migration: add permissions column to users if not exists
            try:
                db.execute("ALTER TABLE users ADD COLUMN permissions TEXT DEFAULT ''")
                db.commit()
            except Exception:
                pass
            # Migration: add extnumber (fixed phone/extension) to users if not exists
            try:
                db.execute("ALTER TABLE users ADD COLUMN extnumber TEXT DEFAULT NULL")
                db.commit()
            except Exception:
                pass
            # Migration: add country (mx/co/pe) tag to users
            try:
                db.execute("ALTER TABLE users ADD COLUMN country TEXT DEFAULT NULL")
                db.commit()
            except Exception:
                pass
            # user_categories: clasificacion de empleados + retencion de contactos
            try:
                db.execute("""
                CREATE TABLE IF NOT EXISTS user_categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    retention_days INTEGER NOT NULL DEFAULT 0,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
                db.execute("ALTER TABLE users ADD COLUMN category_id INTEGER")
                db.commit()
            except Exception:
                db.rollback()
            try:
                row = db.execute("SELECT id FROM user_categories WHERE is_default=1 LIMIT 1").fetchone()
                if not row:
                    db.execute("INSERT INTO user_categories (name, retention_days, is_default) VALUES (?, ?, 1)", ('General', 7))
                db.commit()
            except Exception:
                db.rollback()
            # Migration: retention days must be within 1..7. Clamp existing rows.
            try:
                db.execute(
                    "UPDATE user_categories SET retention_days = 7 "
                    "WHERE retention_days > 7 OR retention_days < 1 OR retention_days IS NULL"
                )
                db.commit()
            except Exception:
                db.rollback()
            # Migration: recreate users table with new role CHECK constraint
            try:
                cursor = db.execute("SELECT sql FROM sqlite_master WHERE name='users'")
                schema_sql = cursor.fetchone()[0]
                if "'admin', 'employee'" in schema_sql:
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute("DROP TABLE IF EXISTS users_old")
                    db.execute("ALTER TABLE users RENAME TO users_old")
                    db.execute("""CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    full_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'team_member' CHECK(role IN ('admin', 'team_admin', 'team_member')),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    team_creator_id INTEGER,
                    permissions TEXT DEFAULT '',
                    extnumber TEXT DEFAULT NULL,
                    country TEXT DEFAULT NULL
                )""")
                    db.execute("INSERT INTO users (id, username, password_hash, full_name, role, is_active, created_at, updated_at, team_creator_id, extnumber, country) SELECT id, username, password_hash, full_name, CASE WHEN role='employee' THEN 'team_member' ELSE role END, is_active, created_at, updated_at, team_creator_id, extnumber, country FROM users_old")
                    db.execute("DROP TABLE users_old")
                    db.execute("PRAGMA foreign_keys=ON")
                    db.commit()
            except Exception as e:
                print(f"Migration users table error: {e}")
                db.execute("PRAGMA foreign_keys=ON")
            except Exception:
                pass
            # Migration: create short_links table
            try:
                db.execute("""
                CREATE TABLE IF NOT EXISTS short_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    original_url TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now')),
                    last_hit_at TEXT
                )
            """)
                db.commit()
            except Exception as e:
                db.rollback()
                app.logger.warning(f"[shortlink] table migration warning: {e}")

            # Migration: create team_config table
            try:
                db.execute("""
                CREATE TABLE IF NOT EXISTS team_config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    team_admin_id INTEGER NOT NULL UNIQUE,
                    daily_sms_limit INTEGER DEFAULT 100,
                    global_daily_sms_limit INTEGER DEFAULT 0,
                    api_config_id INTEGER DEFAULT NULL,
                    FOREIGN KEY (team_admin_id) REFERENCES users(id),
                    FOREIGN KEY (api_config_id) REFERENCES sms_api_configs(id) ON DELETE SET NULL
                )
            """)
                db.commit()
            except Exception:
                pass

            # Migration: create sms_api_configs table and migrate from sms_config
            try:
                cursor = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sms_api_configs'")
                if cursor.fetchone() is None:
                    db.execute('''CREATE TABLE sms_api_configs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    country TEXT NOT NULL DEFAULT '',
                    domain TEXT DEFAULT '',
                    spid TEXT DEFAULT '',
                    api_pwd TEXT DEFAULT '',
                    sender_name TEXT DEFAULT '',
                    unit_price REAL DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )''')
                    # Migrate existing sms_config data
                    old_cursor = db.execute("SELECT * FROM sms_config LIMIT 1")
                    old_config = old_cursor.fetchone()
                    if old_config:
                        db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', ?, ?, ?, ?)",
                            (old_config['domain'] or '', old_config['spid'] or '', provider_secrets.seal('sms_api_configs.api_pwd', old_config['api_pwd'] or ''), old_config['sender_name'] or ''))
                        db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
                    else:
                        db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Mexico', 'MX', '', '', '', '')")
                        db.execute("INSERT INTO sms_api_configs (name, country, domain, spid, api_pwd, sender_name) VALUES ('Colombia', 'CO', '', '', '', '')")
                    db.commit()
            except Exception:
                pass

            # Migration: add api_config_id to team_config
            try:
                cols = table_columns('team_config')
                if 'api_config_id' not in cols:
                    db.execute("ALTER TABLE team_config ADD COLUMN api_config_id INTEGER DEFAULT NULL REFERENCES sms_api_configs(id) ON DELETE SET NULL")
                    db.commit()
            except Exception:
                pass

            # Migration: add country to team_config (pais por defecto del equipo)
            try:
                cols = table_columns('team_config')
                if 'country' not in cols:
                    db.execute("ALTER TABLE team_config ADD COLUMN country TEXT DEFAULT ''")
                    db.commit()
            except Exception:
                pass

            # Migration: add global daily SMS limit to team_config
            try:
                cols = table_columns('team_config')
                if 'global_daily_sms_limit' not in cols:
                    db.execute("ALTER TABLE team_config ADD COLUMN global_daily_sms_limit INTEGER DEFAULT 0")
                    db.commit()
            except Exception:
                pass

            # Migration: add daily email limits to team_config
            try:
                cols = table_columns('team_config')
                if 'daily_email_limit' not in cols:
                    db.execute("ALTER TABLE team_config ADD COLUMN daily_email_limit INTEGER DEFAULT 0")
                if 'global_daily_email_limit' not in cols:
                    db.execute("ALTER TABLE team_config ADD COLUMN global_daily_email_limit INTEGER DEFAULT 0")
                db.commit()
            except Exception:
                pass

            # Migration: add email to contacts
            try:
                cols = table_columns('contacts')
                if 'email' not in cols:
                    db.execute("ALTER TABLE contacts ADD COLUMN email TEXT DEFAULT ''")
                    db.commit()
            except Exception:
                pass

            # Migration: add follow-up commitment fields to contacts
            try:
                cols = table_columns('contacts')
                if 'next_follow_up_at' not in cols:
                    db.execute("ALTER TABLE contacts ADD COLUMN next_follow_up_at TEXT DEFAULT NULL")
                if 'follow_up_note' not in cols:
                    db.execute("ALTER TABLE contacts ADD COLUMN follow_up_note TEXT DEFAULT ''")
                db.commit()
            except Exception:
                pass

            for column, default in [('sms_format', '00'), ('sms_prefix', '')]:
                if column not in table_columns('sms_api_configs'):
                    db.execute(f"ALTER TABLE sms_api_configs ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
            db.commit()
            # Migration: add unit_price to sms_api_configs (precio por SMS por pais)
            try:
                cols = table_columns('sms_api_configs')
                if 'unit_price' not in cols:
                    db.execute("ALTER TABLE sms_api_configs ADD COLUMN unit_price REAL DEFAULT 0")
                    db.commit()
            except Exception:
                pass

            # Migration: sms_records delivery-receipt columns + allow status 'delivered'.
            # SQLite cannot ALTER a CHECK constraint, so when needed rebuild the table.
            try:
                cols = table_columns('sms_records')
                need_cols = [c for c in ('api_config_id', 'dr_state', 'dr_checked_at', 'delivered_at', 'request_id') if c not in cols]
                sql_src = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='sms_records'"
                ).fetchone()
                sql_text = (sql_src[0] if sql_src else '') or ''
                # Plain ALTER-able columns are added in place, so a historical database
                # that only lacks 'request_id' is NOT rebuilt: already-confirmed
                # billing values (billed_segments) must never be recomputed by an
                # ordinary upgrade.
                for c in need_cols:
                    if c in ('api_config_id', 'dr_state'):
                        default = "INTEGER DEFAULT 0"
                    elif c == 'request_id':
                        default = "TEXT DEFAULT ''"
                    else:
                        default = "TEXT"
                    db.execute(f"ALTER TABLE sms_records ADD COLUMN {c} {default}")
                # Only the CHECK-TEXT is not ALTER-able: rebuild is required ONLY when
                # the live CHECK forbids 'delivered' or 'verifying'. The rebuild
                # preserves every column, including billed_segments, verbatim.
                need_rebuild = "'delivered'" not in sql_text or "'verifying'" not in sql_text
                if need_rebuild:
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute("ALTER TABLE sms_records RENAME TO sms_records_old")
                    db.execute('''
                    CREATE TABLE sms_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        phone TEXT NOT NULL,
                        contact_name TEXT DEFAULT '',
                        content TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed','scheduled','delivered','verifying')),
                        msgid TEXT DEFAULT '',
                        api_code INTEGER DEFAULT 0,
                        api_msg TEXT DEFAULT '',
                        api_config_id INTEGER,
                        dr_state INTEGER DEFAULT 0,
                        dr_checked_at TEXT,
                        delivered_at TEXT,
                        billed_segments INTEGER NOT NULL DEFAULT 1,
                        scheduled_at TEXT,
                        sent_at TEXT,
                        request_id TEXT DEFAULT '',
                        created_by INTEGER,
                        created_at TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                ''')
                    old_cols = set(table_columns('sms_records_old'))
                    new_cols_list = ['id','phone','contact_name','content','status','msgid','api_code','api_msg',
                                     'api_config_id','dr_state','dr_checked_at','delivered_at','billed_segments',
                                     'scheduled_at','sent_at','request_id','created_by','created_at']
                    sel_expr = []
                    for c in new_cols_list:
                        if c in old_cols:
                            sel_expr.append(c)
                        elif c == 'billed_segments':
                            sel_expr.append('1')
                        elif c == 'request_id':
                            sel_expr.append("''")
                        elif c in ('api_config_id', 'dr_state'):
                            sel_expr.append('0')
                        else:
                            sel_expr.append("''")
                    db.execute(
                        "INSERT INTO sms_records (" + ','.join(new_cols_list) + ") "
                        "SELECT " + ','.join(sel_expr) + " FROM sms_records_old"
                    )
                    db.execute("DROP TABLE sms_records_old")
                    db.commit()
                    db.execute("PRAGMA foreign_keys=ON")
                _sms_dispatch_schema(db.execute, table_columns('sms_records'))
                db.execute(extension_keys.SCHEMA)
                db.commit()
            except Exception:
                db.rollback()
                raise

            # Migration: billed_segments (commercial billing parts stored at send time).
            # Plain INTEGER column -> no table rebuild needed; backfill historical rows once.
            try:
                cols = table_columns('sms_records')
                if 'billed_segments' not in cols:
                    db.execute("ALTER TABLE sms_records ADD COLUMN billed_segments INTEGER NOT NULL DEFAULT 1")
                    rows = db.execute("SELECT id, content FROM sms_records").fetchall()
                    # Single batch update instead of one round trip per row.
                    if rows:
                        db.executemany("UPDATE sms_records SET billed_segments=? WHERE id=?",
                                       [(sms_billing_segments(r[1] or ''), r[0]) for r in rows])
                    db.execute("CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)")
                    db.commit()
            except Exception as e:
                print(f"Migration billed_segments error: {e}")

            sms_billing.install_views(db.execute, False)
            db.commit()

            # Migration: email queue (job linkage + attempts) and queue/suppression tables.
            # The pre-existing email_records table has a CHECK(status) that does not
            # include 'pending'/'suppressed', so when columns/constraint are missing we
            # rebuild the table (same approach as sms_records). Queue tables/indexes are
            # created here (not in the bootstrap executescript) so they are added AFTER
            # job_id exists on pre-existing databases.
            try:
                er_cols = table_columns('email_records')
                need_cols = ('job_id' not in er_cols) or ('attempts' not in er_cols) or ('from_email' not in er_cols) or ('app_name' not in er_cols)
                sql_text = ''
                if er_cols:
                    ddl = db.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='email_records'").fetchone()
                    sql_text = (ddl[0] or '') if ddl else ''
                rebuild = need_cols or ("'suppressed'" not in sql_text)
                if rebuild and er_cols:
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute('''
                    CREATE TABLE email_records_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        recipient_email TEXT NOT NULL,
                        contact_name TEXT DEFAULT '',
                        subject TEXT DEFAULT '',
                        body TEXT DEFAULT '',
                        from_email TEXT DEFAULT '',
                        app_name TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed','simulated','suppressed')),
                        error_msg TEXT DEFAULT '',
                        created_by INTEGER,
                        job_id TEXT DEFAULT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT (datetime('now')),
                        sent_at TEXT,
                        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
                    )''')
                    common = ['id','recipient_email','contact_name','subject','body','status','error_msg','created_by','created_at','sent_at']
                    sel = common + (['job_id'] if 'job_id' in er_cols else ["NULL"]) + (['attempts'] if 'attempts' in er_cols else ['0'])
                    cols_new = ['id','recipient_email','contact_name','subject','body','from_email','app_name','status','error_msg','created_by','created_at','sent_at','job_id','attempts']
                    sel_full = (['id','recipient_email','contact_name','subject','body']
                                + (['from_email'] if 'from_email' in er_cols else ["''"])
                                + (['app_name'] if 'app_name' in er_cols else ["''"])
                                + ['status','error_msg','created_by','created_at','sent_at']
                                + (['job_id'] if 'job_id' in er_cols else ["NULL"])
                                + (['attempts'] if 'attempts' in er_cols else ['0']))
                    db.execute(
                        "INSERT INTO email_records_new (" + ','.join(cols_new) + ") "
                        "SELECT " + ','.join(sel_full) + " FROM email_records")
                    db.execute("DROP TABLE email_records")
                    db.execute("ALTER TABLE email_records_new RENAME TO email_records")
                    db.execute("PRAGMA foreign_keys=ON")
                # Non-rebuild case: table exists but the per-sender columns are missing.
                er_cols = table_columns('email_records')
                if 'from_email' not in er_cols:
                    db.execute("ALTER TABLE email_records ADD COLUMN from_email TEXT DEFAULT ''")
                if 'app_name' not in er_cols:
                    db.execute("ALTER TABLE email_records ADD COLUMN app_name TEXT DEFAULT ''")
                db.execute('''
                CREATE TABLE IF NOT EXISTS email_app_senders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_name TEXT NOT NULL,
                    from_email TEXT NOT NULL DEFAULT '',
                    from_name TEXT DEFAULT '',
                    team_creator_id INTEGER,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )''')
                _eap_cols = table_columns('email_app_senders')
                if 'team_creator_id' not in _eap_cols:
                    db.execute("ALTER TABLE email_app_senders ADD COLUMN team_creator_id INTEGER")
                # email_config: global email unit price (facturacion global, no por pais).
                db.execute("""
                CREATE TABLE IF NOT EXISTS email_config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT DEFAULT 'custom',
                    host TEXT DEFAULT '',
                    port INTEGER DEFAULT 587,
                    use_ssl INTEGER DEFAULT 0,
                    use_tls INTEGER DEFAULT 1,
                    username TEXT DEFAULT '',
                    password TEXT DEFAULT '',
                    from_email TEXT DEFAULT '',
                    from_name TEXT DEFAULT '',
                    unit_price REAL NOT NULL DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )""")
                db.execute("""
                CREATE TABLE IF NOT EXISTS email_fixed_template (
                    id INTEGER PRIMARY KEY,
                    subject TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    updated_by TEXT DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )""")
                ec_cols = table_columns('email_config')
                if 'unit_price' not in ec_cols:
                    db.execute("ALTER TABLE email_config ADD COLUMN unit_price REAL NOT NULL DEFAULT 0")
                # email_replies table (created for new DBs above; ensure it exists on old DBs too).
                db.execute('''
                CREATE TABLE IF NOT EXISTS email_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_email TEXT NOT NULL,
                    sender_name TEXT DEFAULT '',
                    recipient_email TEXT DEFAULT '',
                    subject TEXT DEFAULT '',
                    body TEXT DEFAULT '',
                    original_record_id INTEGER,
                    created_by INTEGER,
                    contact_id INTEGER,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    message_id TEXT DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    FOREIGN KEY (original_record_id) REFERENCES email_records(id) ON DELETE SET NULL,
                    FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
                    FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE SET NULL
                )''')
                rp_cols = table_columns('email_replies')
                if 'contact_id' not in rp_cols:
                    db.execute("ALTER TABLE email_replies ADD COLUMN contact_id INTEGER")
                db.execute('''
                CREATE TABLE IF NOT EXISTS email_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'queued',
                    total INTEGER NOT NULL DEFAULT 0,
                    sent INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    suppressed INTEGER NOT NULL DEFAULT 0,
                    simulated INTEGER NOT NULL DEFAULT 0,
                    created_by INTEGER,
                    error_msg TEXT DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    started_at TEXT,
                    finished_at TEXT,
                    FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
                )''')
                db.execute('''
                CREATE TABLE IF NOT EXISTS email_suppressions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL UNIQUE,
                    reason TEXT NOT NULL DEFAULT 'bounce',
                    detail TEXT DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )''')
                db.execute("CREATE INDEX IF NOT EXISTS idx_email_records_job ON email_records(job_id)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_email_records_status ON email_records(status)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_email_records_creator ON email_records(created_by, created_at)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_email_jobs_creator ON email_jobs(created_by, created_at)")
                db.commit()
            except Exception as e:
                print(f"Migration email queue error: {e}")

            # Migration: add last_login_ip and last_login_at to users
            try:
                if db_type == 'postgres':
                    cursor = db.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'users'")
                    cols = [(row['column_name'] if isinstance(row, dict) else row[0]) for row in cursor.fetchall()]
                    if 'last_login_ip' not in cols:
                        db.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT DEFAULT ''")
                    if 'last_login_at' not in cols:
                        db.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT DEFAULT NULL")
                    if 'session_token' not in cols:
                        db.execute("ALTER TABLE users ADD COLUMN session_token TEXT DEFAULT ''")
                else:
                    cols = table_columns('users')
                    if 'last_login_ip' not in cols:
                        db.execute("ALTER TABLE users ADD COLUMN last_login_ip TEXT DEFAULT ''")
                    if 'last_login_at' not in cols:
                        db.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT DEFAULT NULL")
                    if 'session_token' not in cols:
                        db.execute("ALTER TABLE users ADD COLUMN session_token TEXT DEFAULT ''")
                db.commit()
            except Exception as e:
                print(f"Migration error: {e}")

            # role_permissions: add display label (custom roles created by admin)
            try:
                rp_cols = table_columns('role_permissions')
                if 'label' not in rp_cols:
                    db.execute("ALTER TABLE role_permissions ADD COLUMN label TEXT NOT NULL DEFAULT ''")
                    db.commit()
            except Exception as e:
                print(f"Migration role_permissions.label error: {e}")

            # Rebuild users table without the 3-role CHECK constraint so custom
            # roles (created by the system admin, e.g. data analysts) can be stored.
            # Use an explicit, fixed schema to avoid dynamic-DDL bugs. Handles both
            # (a) the original live users table having the legacy CHECK and
            # (b) a half-migrated state where users_old exists but users is missing.
            def _users_has_role_check(conn):
                try:
                    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
                    s = (row[0] or '') if row else ''
                    # Independent checks (e.g. must_change_password) must not rebuild users.
                    return bool(re.search(r'CHECK\s*\(\s*"?role"?\s+IN\s*\(', s, re.I))
                except Exception:
                    return False

            def users_ddl_no_check():
                return (
                    'CREATE TABLE users ('
                    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
                    'username TEXT NOT NULL,'
                    'password_hash TEXT NOT NULL,'
                    'full_name TEXT NOT NULL DEFAULT \'\','
                    'role TEXT NOT NULL DEFAULT \'team_member\','
                    'team_creator_id INTEGER,'
                    'category_id INTEGER,'
                    'is_active INTEGER NOT NULL DEFAULT 1,'
                    'daily_limit INTEGER DEFAULT 0,'
                    'permissions TEXT DEFAULT \'\','
                    'extnumber TEXT DEFAULT NULL,'
                    + ('webphone_ext TEXT DEFAULT NULL,' if 'webphone_ext' in table_columns('users_old') else '') +
                    'country TEXT DEFAULT NULL,'
                    'last_login_ip TEXT DEFAULT \'\','
                    'last_login_at TEXT DEFAULT NULL,'
                    'session_token TEXT DEFAULT \'\','
                    'created_at TEXT NOT NULL DEFAULT (datetime(\'now\')),'
                    'updated_at TEXT NOT NULL DEFAULT (datetime(\'now\')),'
                    'FOREIGN KEY (team_creator_id) REFERENCES users(id) ON DELETE SET NULL,'
                    'FOREIGN KEY (category_id) REFERENCES user_categories(id) ON DELETE SET NULL'
                    ')'
                )
            try:
                has_users = any(r[0] == 'users' for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
                if not has_users:
                    # Recover: a previous rebuild renamed users -> users_old but failed.
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute(users_ddl_no_check())
                    old_cols = table_columns('users_old')
                    cols = [c for c in ['id','username','password_hash','full_name','role','team_creator_id','category_id','is_active','daily_limit','permissions','extnumber','webphone_ext','country','last_login_ip','last_login_at','session_token','created_at','updated_at'] if c in old_cols]
                    sel = ','.join('"' + c + '"' if c != 'role' else "CASE WHEN role='employee' THEN 'team_member' ELSE role END" for c in cols)
                    db.execute("INSERT INTO users (" + ','.join('"' + c + '"' for c in cols) + ") SELECT " + sel + " FROM users_old")
                    db.execute("DROP TABLE users_old")
                    db.execute("PRAGMA foreign_keys=ON")
                    db.commit()
                    print("Recovered users table from users_old")
                elif _users_has_role_check(db):
                    # Normal case: live users table still has the 3-role CHECK.
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute("DROP TABLE IF EXISTS users_old")
                    db.execute("ALTER TABLE users RENAME TO users_old")
                    db.execute(users_ddl_no_check())
                    old_cols = table_columns('users_old')
                    cols = [c for c in ['id','username','password_hash','full_name','role','team_creator_id','category_id','is_active','daily_limit','permissions','extnumber','webphone_ext','country','last_login_ip','last_login_at','session_token','created_at','updated_at'] if c in old_cols]
                    sel = ','.join('"' + c + '"' if c != 'role' else "CASE WHEN role='employee' THEN 'team_member' ELSE role END" for c in cols)
                    db.execute("INSERT INTO users (" + ','.join('"' + c + '"' for c in cols) + ") SELECT " + sel + " FROM users_old")
                    db.execute("DROP TABLE users_old")
                    db.execute("PRAGMA foreign_keys=ON")
                    db.commit()
                    print("Rebuilt users table without role CHECK (custom roles enabled)")
            except Exception as e:
                print(f"Migration users rebuild (drop role CHECK) error: {e}")
                try:
                    db.execute("PRAGMA foreign_keys=ON")
                except Exception:
                    pass

            # Apply after the legacy users rebuild, including on upgraded databases.
            user_cols = {r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()}
            if 'deleted_at' not in user_cols:
                db.execute("ALTER TABLE users ADD COLUMN deleted_at TIMESTAMP")
            if 'deleted_by' not in user_cols:
                db.execute("ALTER TABLE users ADD COLUMN deleted_by INTEGER")
            db.commit()

            # Replace the SQLite inline constraint without changing sender IDs.
            ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='email_app_senders' AND type='table'").fetchone()[0]
            db.execute('BEGIN IMMEDIATE')
            if 'app_name TEXT NOT NULL UNIQUE' in ddl:
                db.execute('ALTER TABLE email_app_senders RENAME TO legacy_app_senders')
                db.execute(ddl.replace('app_name TEXT NOT NULL UNIQUE','app_name TEXT NOT NULL'))
                db.execute('INSERT INTO email_app_senders SELECT * FROM legacy_app_senders')
                db.execute('DROP TABLE legacy_app_senders')
            if 'sender_display_name' not in table_columns('email_records'):
                db.execute("ALTER TABLE email_records ADD COLUMN sender_display_name TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS email_sender_team_app ON email_app_senders(team_creator_id,lower(trim(app_name))) WHERE team_creator_id IS NOT NULL;")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS email_sender_global_app ON email_app_senders(lower(trim(app_name))) WHERE team_creator_id IS NULL;")
            _sqlite_login_index(db)

            # Self-healing: a failed users rebuild from an older migration could
            # leave several tables' FKs pointing at the dropped `users_old` table
            # (voice_records, extensions, email_jobs, email_replies, email_records,
            # team_config, ...). Rebuild each affected table with the FK retargeted
            # back to `users`, preserving all rows.
            try:
                affected = db.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type='table' AND sql LIKE '%users_old%'"
                ).fetchall()
            except Exception:
                affected = []
            for tbl_row in affected:
                tname = tbl_row[0]
                new_sql = (tbl_row[1] or '').replace('users_old', 'users') if len(tbl_row) > 1 else ''
                try:
                    db.execute("PRAGMA foreign_keys=OFF")
                    tmp = tname + '_fkfix'
                    db.execute("DROP TABLE IF EXISTS " + tmp)
                    db.execute("ALTER TABLE " + tname + " RENAME TO " + tmp)
                    db.execute(new_sql)
                    db.execute("INSERT INTO " + tname + " SELECT * FROM " + tmp)
                    db.execute("DROP TABLE " + tmp)
                    db.commit()
                    print("Rebuilt " + tname + " FK (users_old -> users)")
                except Exception as e:
                    db.rollback()
                    print(f"Migration FK repair {tname} error: {e}")
                    try:
                        db.execute("PRAGMA foreign_keys=ON")
                    except Exception:
                        pass

            # Performance indexes (idempotent). Critical for large teams:
            # the send_logs page and SMS records/statistics pages sort/filter by
            # these columns. Without indexes every request does a full table scan
            # and sort, which degrades linearly with row count.
            index_statements = [
                # Activity logs (admin log page): ORDER BY created_at DESC
                "CREATE INDEX IF NOT EXISTS idx_send_logs_created_at ON send_logs(created_at DESC)",
                # SMS records: list filtering by owner + time range, plus scheduling
                "CREATE INDEX IF NOT EXISTS idx_sms_records_created_by ON sms_records(created_by)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_creator_segments ON sms_records(created_by, billed_segments)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_created_at ON sms_records(created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_status_created_at ON sms_records(status, created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_status_sent_at ON sms_records(status, sent_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sms_records_scheduled ON sms_records(status, scheduled_at)",
                # Contacts/groups lookups used by team-scoped queries
                "CREATE INDEX IF NOT EXISTS idx_contacts_created_by ON contacts(created_by)",
                "CREATE INDEX IF NOT EXISTS idx_contacts_group_id ON contacts(group_id)",
            ]
            for stmt in index_statements:
                try:
                    db.execute(stmt)
                except Exception as e:
                    # A missing table (e.g. older schema) shouldn't block startup;
                    # the CREATE TABLE statements above run before this.
                    print(f"Index warning: {e}")
            try:
                db.commit()
            except Exception:
                pass

            # Migration (legacy SMS country, SQLite): normalise any
            # sms_api_configs.country that stored a display name / empty value
            # instead of the ISO code (see PG branch above). Idempotent.
            try:
                db.execute("""
                UPDATE sms_api_configs SET country = CASE
                    WHEN LOWER(TRIM(country)) IN ('mexico','mex','méx') THEN 'mx'
                    WHEN LOWER(TRIM(country)) IN ('colombia','col')       THEN 'co'
                    WHEN LOWER(TRIM(country)) IN ('peru','per')           THEN 'pe'
                    WHEN LOWER(TRIM(country)) IN ('argentina','arg')      THEN 'ar'
                    ELSE country
                END
                WHERE LOWER(TRIM(country)) IN ('mexico','mex','méx','colombia','col','peru','per','argentina','arg')
            """)
                db.commit()
            except Exception as e:
                print(f"Normalise SMS country (SQLite) warning: {e}")
                db.rollback()

            staff_schema.init(DBWrapper(db, "sqlite"))
            desktop_schema.init(DBWrapper(db, "sqlite"))
            access_policy.init_policy(DBWrapper(db, "sqlite"))
            _init_mail_billing(DBWrapper(db, "sqlite"))
            infinity_archive.init(DBWrapper(db, "sqlite"))
            mail_guard.init(DBWrapper(db, "sqlite"))
            work_watch.init(DBWrapper(db, "sqlite"))
            db.close()


    def _ensure_sms_pricing_table():
        """Idempotent self-healing guard: if the sms_billing_prices table is missing
    (e.g. production Postgres that was never re-bootstrapped after the feature
    shipped), create it on the fly so the Facturacion page works without waiting
    for a container restart. Returns True when the table is guaranteed present."""
        db = get_db()
        try:
            db.execute("SELECT 1 FROM sms_billing_prices LIMIT 1").fetchone()
            return True
        except Exception as e:
            # Backends differ in the exception type; match on the message text.
            msg = str(e).lower()
            if 'does not exist' not in msg and 'no such table' not in msg and 'undefinedtable' not in msg:
                return False
        if _SMS_PRICING_ENGINE_HINT == 'postgres':
            try:
                db.execute("""
                CREATE TABLE IF NOT EXISTS sms_billing_prices (
                    id SERIAL PRIMARY KEY,
                    country VARCHAR(20) NOT NULL UNIQUE,
                    country_name VARCHAR(40) DEFAULT '',
                    unit_price NUMERIC(14,4) NOT NULL DEFAULT 0,
                    is_active BOOLEAN DEFAULT TRUE,
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
                db.commit()
                return True
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                return False
        try:
            db.execute("""
            CREATE TABLE IF NOT EXISTS sms_billing_prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                country TEXT NOT NULL UNIQUE,
                country_name TEXT DEFAULT '',
                unit_price REAL NOT NULL DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
            db.commit()
            return True
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            return False

    return SimpleNamespace(
        _sms_dispatch_schema=_sms_dispatch_schema, _init_mail_billing=_init_mail_billing,
        _sqlite_login_index=_sqlite_login_index, init_db=init_db,
        _ensure_sms_pricing_table=_ensure_sms_pricing_table
    )
