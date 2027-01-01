"""Owner migration and isolated test bootstrap share a single DDL source."""
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/install-desktop.sql'


def contract():
    return SCRIPT.read_text().split('-- BEGIN DESKTOP CONTRACT')[1].split('-- END DESKTOP CONTRACT')[0]


def init(db, *, runtime=False):
    sql = SCRIPT.read_text()
    if db.db_type == 'postgres' and runtime:
        db.executescript(sql)
        db.commit()
        return
    if not db.execute("SELECT max(version) FROM module_migrations WHERE module='staff' HAVING max(version) IN (9,10,11)").fetchone():
        raise ValueError('Expected staff v9/v10/v11')
    ddl = sql.split('-- BEGIN DESKTOP\n')[1].split('-- END DESKTOP\n')[0]
    for statement in ddl.split(';'):
        if statement.strip():
            db.execute(statement)
    db.commit()
