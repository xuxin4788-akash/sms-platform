"""Acquire related users together. Never recycle an uncertain session lock."""
from contextlib import contextmanager

from . import connections


def share_users(db, *user_ids):
    # Take the user FK locks before a child insert can lock staff_profiles.
    ids = sorted({uid for uid in user_ids if type(uid) is int and uid > 0})
    if ids and db.db_type == 'postgres':
        db.execute('SELECT id FROM users WHERE id = ANY(?) ORDER BY id FOR KEY SHARE', (ids,)).fetchall()


def lock_users(db, *user_ids):
    ids = sorted({uid for uid in user_ids if type(uid) is int and uid > 0})
    if not ids:
        return
    if db.db_type == 'postgres':
        db.execute('SELECT id FROM users WHERE id = ANY(?) ORDER BY id FOR UPDATE', (ids,)).fetchall()
    elif not db.conn.in_transaction:
        db.execute('BEGIN IMMEDIATE')


@contextmanager
def advisory_lock(db, key):
    """PostgreSQL only. Keep hashtext keys compatible with older workers."""
    arg = 'hashtext(?)' if isinstance(key, str) else '?'
    acquired = None
    try:
        acquired = db.execute(f'SELECT pg_try_advisory_lock({arg}) AS got', (key,)).fetchone()['got']
        yield acquired
    finally:
        try:
            db.rollback()
            if acquired is None:
                raise ConnectionError('Unknown advisory lock state')
            if acquired:
                released = db.execute(f'SELECT pg_advisory_unlock({arg}) AS ok', (key,)).fetchone()
                if not released or not released['ok']:
                    raise ConnectionError('Advisory lock not released')
                db.rollback()
        except BaseException:
            db.discarded = True
            if getattr(db, 'pool', None) is not None:
                connections.discard(db.pool, db.conn)
            else:
                db.conn.close()
            raise


@contextmanager
def job_lock(db, key, name, *, transaction=False):
    if db.db_type == 'postgres':
        if transaction:
            acquired = db.execute('SELECT pg_try_advisory_xact_lock(?) AS got', (key,)).fetchone()['got']
            try:
                yield acquired
            finally:
                db.rollback()  # also end early exits without a write
        else:
            with advisory_lock(db, key) as acquired:
                yield acquired
        return

    age = '-10 minutes' if name in ('email_queue', 'sms_dr_sync') else '-1 day'
    db.execute('CREATE TABLE IF NOT EXISTS maintenance_locks (lock_name TEXT PRIMARY KEY, locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)')
    db.execute("DELETE FROM maintenance_locks WHERE lock_name=? AND locked_at < datetime('now',?)", (name, age))
    acquired = db.execute('INSERT OR IGNORE INTO maintenance_locks(lock_name) VALUES(?)', (name,)).rowcount == 1
    db.commit()
    try:
        yield acquired
    finally:
        if acquired:
            db.rollback()
            db.execute('DELETE FROM maintenance_locks WHERE lock_name=?', (name,))
            db.commit()
