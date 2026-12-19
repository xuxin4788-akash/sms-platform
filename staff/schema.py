"""Install the same additive schema in both test database engines."""
from pathlib import Path


def init(db):
    script = (Path(__file__).resolve().parents[1] / 'deploy').joinpath('install-staff.sql').read_text()
    schema = script.split('-- BEGIN SHARED SCHEMA')[1].split('-- END SHARED SCHEMA')[0]
    for sql in schema.split(';'):
        if sql.strip():
            db.execute(sql)
