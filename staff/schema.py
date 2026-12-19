"""Install the same additive schema in both test database engines."""
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'deploy' / 'install-staff.sql'


def contract():
    return SCRIPT.read_text().split('-- BEGIN STAFF CONTRACT')[1].split('-- END STAFF CONTRACT')[0]


def init(db):
    script = SCRIPT.read_text()
    schema = script.split('-- BEGIN SHARED SCHEMA')[1].split('-- END SHARED SCHEMA')[0]
    for sql in schema.split(';'):
        if sql.strip():
            db.execute(sql)
