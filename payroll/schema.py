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
    # Test/bootstrap installs bypass the owner's full privilege contract.
    if db.db_type == 'postgres':
        db.execute(contract().split('DO $contract$')[0])
    elif db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name IN ('payroll_periods','payroll_entries','payroll_daily_items')"
    ).fetchone():
        raise ValueError('Database owner must first clean up legacy payroll v1 tables')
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
