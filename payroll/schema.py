"""Live ledger v1. Only rates, unbind decisions and adjustments are persisted."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/install-payroll.sql'


def contract():
    return SCRIPT.read_text().split('-- BEGIN PAYROLL CONTRACT')[1].split('-- END PAYROLL CONTRACT')[0]


def init(db, *, runtime=False):
    sql = SCRIPT.read_text()
    if db.db_type == 'postgres' and runtime:
        db.executescript(sql)
        db.commit()
        return
    for module, v in [('staff', 3), ('cases', 2)]:
        if (
            db.execute(
                "SELECT max(version) AS v FROM module_migrations WHERE module=?", (module,)
            ).fetchone()['v']
            != v
        ):
            raise ValueError('Missing ' + module)
    ddl = sql.split('-- BEGIN PAYROLL\n')[1].split('-- END PAYROLL\n')[0]
    for cmd in ddl.split(';'):
        if cmd.strip():
            db.execute(cmd)
