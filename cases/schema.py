"""Explicit installer for disposable databases. Web requests never run DDL."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/install-cases.sql'


def contract():
    sql = SCRIPT.read_text().split('-- BEGIN CONTRACT')[1].split('-- END CONTRACT')[0]
    for name in (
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
    if db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='staff'").fetchone()['v'] not in (5, 6, 7, 8, 9, 10):
        raise ValueError('Expected staff v5/v6/v7/v8/v9/v10')
    shared, pg = script.split('-- END CASES')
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
            id,team_id,client_id,version,kind,name,spec_json,created_by,created_at ON case_rule_versions
            BEGIN SELECT RAISE(ABORT,'Append a new rule version'); END""")
