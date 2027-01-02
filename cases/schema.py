"""Explicit installer for disposable databases. Web requests never run DDL."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/install-cases.sql'


def contract():
    sql = SCRIPT.read_text().split('-- BEGIN CONTRACT')[1].split('-- END CONTRACT')[0]
    for name in (
        'case_bonus_day_overrides', 'case_rule_bonus_eff', 'case_live_bonus_override',
        'case_bonus_override_day', 'case_rule_bonus_effective', 'case_rule_effective_from_fmt',
        'effective_from', 'case_rule_frozen',
        'case_daily_summaries',
        'case_live_daily_summary',
        'case_stage_client_code_ci',
        'case_rule_active_unarchived',
        'case_live_rule',
        'case_stages',
        'case_account_stages',
        'case_live_account_stage',
        'case_account_stage_hist',
    ):
        if f"'{name}'" not in sql:
            raise RuntimeError(f'Missing cases contract entry: {name}')
    return sql


def init(db, *, runtime=False):
    script = SCRIPT.read_text()
    if runtime and db.db_type == 'postgres':
        db.executescript(script)
        db.commit()  # Sync driver transaction state after the installer's COMMIT.
        return
    if db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='staff'").fetchone()['v'] not in (5, 6, 7, 8, 9, 10, 11):
        raise ValueError('Expected staff v5/v6/v7/v8/v9/v10/v11')
    shared, pg = script.split('-- END CASES')
    if db.db_type != 'sqlite':
        return _install(db, shared, pg)
    shared = shared.replace("~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'",
                            "GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'")
    db.execute('SAVEPOINT cases_upgrade')
    try:
        old = db.execute("SELECT sql FROM sqlite_master WHERE name='case_import_batches'").fetchone()
        # Rebuild the FK graph child-first without ever disabling foreign keys.
        tables = ('case_import_batches', 'case_assignments', 'case_repayments', 'case_import_issues')
        rebuild = old and 'daily_summary' not in old['sql']
        if rebuild:
            for table in reversed(tables):
                db.execute(f'CREATE TEMP TABLE saved_{table} AS SELECT * FROM {table}')
                db.execute(f'DROP TABLE {table}')
        _install(db, shared, pg)
        if rebuild:
            for table in tables:
                db.execute(f'INSERT INTO {table} SELECT * FROM saved_{table}')
                db.execute(f'DROP TABLE saved_{table}')
    except Exception:
        db.execute('ROLLBACK TO cases_upgrade')
        raise
    finally:
        db.execute('RELEASE cases_upgrade')


def _install(db, shared, pg):
    legacy = False
    if db.db_type == 'sqlite':
        columns = {r['name'] for r in db.execute('PRAGMA table_info(case_stages)').fetchall()}
        legacy = bool(columns and 'client_id' not in columns)
        if legacy:
            # Rebuild both sides of the FK without disabling foreign key checks.
            db.execute('SAVEPOINT stage_upgrade')
            db.execute('ALTER TABLE case_account_stages RENAME TO v1_assignments')
            db.execute('ALTER TABLE case_stages RENAME TO v1_stages')
            for idx in ('case_live_account_stage', 'case_account_stage_hist'):
                db.execute('DROP INDEX IF EXISTS ' + idx)
    for statement in shared.split('-- BEGIN CASES')[1].split(';'):
        statement = statement.strip()
        if not statement:
            continue
        if db.db_type == 'sqlite' and statement.startswith('CREATE UNIQUE INDEX IF NOT EXISTS case_live_rule '):
            # SQLite omits IF NOT EXISTS in sqlite_master. Preserve a matching index on repeat installs.
            index = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='case_live_rule'").fetchone()
            if index and index['sql'] != statement.replace(' IF NOT EXISTS', ''):
                db.execute('SAVEPOINT live_rule_upgrade')
                try:
                    db.execute('DROP INDEX case_live_rule')
                    db.execute(statement)
                except Exception:
                    db.execute('ROLLBACK TO live_rule_upgrade')
                    raise
                finally:
                    db.execute('RELEASE live_rule_upgrade')
                continue
        db.execute(statement)
    if db.db_type == 'postgres':
        db.execute(pg.split('REVOKE ALL')[0])
    else:
        fields = {r['name'] for r in db.execute('PRAGMA table_info(case_rule_versions)').fetchall()}
        if 'archived_at' not in fields:
            db.execute('''ALTER TABLE case_rule_versions ADD COLUMN archived_at TIMESTAMP
                        CONSTRAINT case_rule_active_unarchived CHECK(NOT (is_active AND archived_at IS NOT NULL))''')
        if 'archived_by' not in fields:
            db.execute('ALTER TABLE case_rule_versions ADD COLUMN archived_by INTEGER REFERENCES users(id)')
        if 'effective_from' not in fields:
            db.execute('DROP TRIGGER IF EXISTS case_rule_frozen')
            db.execute("""ALTER TABLE case_rule_versions ADD COLUMN effective_from TEXT
                CONSTRAINT case_rule_effective_from_fmt CHECK(effective_from IS NULL OR
                effective_from GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')""")
            db.execute("""UPDATE case_rule_versions SET effective_from='2000-01-01'
                          WHERE kind='bonus_tiers' AND effective_from IS NULL""")
        # SQLite cannot add a table constraint in place with populated FK children.
        db.execute("""CREATE TRIGGER IF NOT EXISTS case_rule_bonus_effective BEFORE INSERT ON case_rule_versions
            WHEN NEW.kind='bonus_tiers' AND NEW.effective_from IS NULL
            BEGIN SELECT RAISE(ABORT,'Missing bonus effective date'); END""")
        db.execute("""CREATE INDEX IF NOT EXISTS case_rule_bonus_eff ON case_rule_versions
            (team_id,coalesce(client_id,''),effective_from)
            WHERE kind='bonus_tiers' AND is_active AND archived_at IS NULL""")
        if legacy:
            db.execute("INSERT INTO case_stages SELECT *,NULL FROM v1_stages")
            db.execute("INSERT INTO case_account_stages SELECT * FROM v1_assignments")
            db.execute("DROP TABLE v1_assignments")
            db.execute("DROP TABLE v1_stages")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS case_stage_client_code_ci
                   ON case_stages(team_id,coalesce(client_id,''),lower(code))""")
        if legacy:
            db.execute("RELEASE stage_upgrade")
        db.execute("""CREATE TRIGGER IF NOT EXISTS case_rule_frozen BEFORE UPDATE OF
            id,team_id,client_id,version,kind,name,spec_json,effective_from,created_by,created_at ON case_rule_versions
            BEGIN SELECT RAISE(ABORT,'Append a new rule version'); END""")
