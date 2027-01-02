"""Live ledger v4. Owner installation preserves v1–v3 records."""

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
    for module, versions in [('staff', (5, 6, 7, 8, 9, 10, 11)), ('cases', (2, 3, 4, 5, 6))]:
        if (
            db.execute(
                "SELECT max(version) AS v FROM module_migrations WHERE module=?", (module,)
            ).fetchone()['v']
            not in versions
        ):
            raise ValueError('Missing ' + module)
    ddl = sql.split('-- BEGIN PAYROLL\n')[1].split('-- END PAYROLL\n')[0]
    if db.db_type == 'postgres':
        db.executescript(ddl)
        return
    old, upgrade = ddl.split('-- BEGIN PAYROLL V3')
    db.execute('SAVEPOINT payroll_v4')
    try:
        _statements(db, old)
        columns = db.execute('PRAGMA table_info(payroll_lead_configs)').fetchall()
        if not any(row['name'] == 'pay_mode' for row in columns):
            # SQLite cannot drop the v2 target CHECK in place.
            db.execute("ALTER TABLE payroll_lead_configs RENAME TO payroll_lead_configs_v2")
            db.execute("""CREATE TABLE payroll_lead_configs (
                team_id INTEGER NOT NULL REFERENCES users(id),
                lead_id INTEGER NOT NULL REFERENCES users(id),
                country TEXT NOT NULL CHECK(country IN ('ve','bo')),
                cycle_type TEXT NOT NULL CHECK(cycle_type IN ('weekly','semimonthly')),
                effective_from TEXT NOT NULL,
                daily_points_target_hundredths INTEGER NOT NULL,
                period_base_micros BIGINT NOT NULL CHECK(period_base_micros>=0),
                updated_by INTEGER NOT NULL REFERENCES users(id),
                updated_at TIMESTAMP NOT NULL,
                pay_mode TEXT NOT NULL DEFAULT 'points' CHECK(pay_mode IN ('points','protected')),
                CHECK((pay_mode='points' AND daily_points_target_hundredths>0) OR
                      (pay_mode='protected' AND daily_points_target_hundredths=0)),
                UNIQUE(team_id, lead_id, country, cycle_type, effective_from)
            )""")
            names = (
                'team_id,lead_id,country,cycle_type,effective_from,'
                'daily_points_target_hundredths,period_base_micros,updated_by,updated_at'
            )
            db.execute(
                f'INSERT INTO payroll_lead_configs({names}) SELECT {names} FROM payroll_lead_configs_v2'
            )
            db.execute('DROP TABLE payroll_lead_configs_v2')
        prior, v4 = upgrade.split('-- BEGIN PAYROLL V4')
        _statements(db, prior.split('-- BEGIN LEAD MARKS')[1])
        columns = db.execute('PRAGMA table_info(payroll_unbind_rulings)').fetchall()
        if not any(row['name'] == 'custom_base_micros' for row in columns):
            db.execute("""ALTER TABLE payroll_unbind_rulings ADD COLUMN custom_base_micros BIGINT
                CHECK(custom_base_micros IS NULL OR custom_base_micros>=0)
                CHECK(ruling='half' OR custom_base_micros IS NULL)""")
        _statements(db, v4.split('END $$;')[1])
    except Exception:
        db.execute('ROLLBACK TO payroll_v4')
        raise
    finally:
        db.execute('RELEASE payroll_v4')


def _statements(db, ddl):
    for cmd in ddl.split(';'):
        if cmd.strip():
            db.execute(cmd)
