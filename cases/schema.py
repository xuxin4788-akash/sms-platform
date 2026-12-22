"""Explicit installer for disposable databases. Web requests never run DDL."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/install-cases.sql'


def contract():
    sql = SCRIPT.read_text().split('-- BEGIN CONTRACT')[1].split('-- END CONTRACT')[0]
    for name in ('case_stages', 'case_account_stages', 'case_live_account_stage', 'case_account_stage_hist'):
        if f"'{name}'" not in sql:
            raise RuntimeError(f'Missing cases contract entry: {name}')
    return sql


def init(db, *, runtime=False):
    script = SCRIPT.read_text()
    if runtime and db.db_type == 'postgres':
        db.executescript(script)
        db.commit()  # Sync driver transaction state after the installer's COMMIT.
        return
    shared, pg = script.split('-- END CASES')
    for statement in shared.split('-- BEGIN CASES')[1].split(';'):
        if statement.strip():
            db.execute(statement)
    if db.db_type == 'postgres':
        db.execute(pg.split('REVOKE ALL')[0])
    else:
        db.execute("""CREATE TRIGGER IF NOT EXISTS case_rule_frozen BEFORE UPDATE OF
            id,team_id,client_id,version,kind,name,spec_json,created_by,created_at ON case_rule_versions
            BEGIN SELECT RAISE(ABORT,'Append a new rule version'); END""")
