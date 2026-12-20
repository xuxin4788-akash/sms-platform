"""Bounded PostgreSQL leases per worker. Session defaults are set at connect."""
import os
import sqlite3
import threading

try:
    from psycopg2.extensions import parse_dsn
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:  # SQLite-only installation
    from urllib.parse import parse_qs, urlsplit
    ThreadedConnectionPool = None

    def parse_dsn(url):
        # Offline URL inspection only. Real PG connections still require the driver.
        return {k: v[-1] for k, v in parse_qs(urlsplit(url).query).items() if k == 'options'}

OPTIONS = ('-c timezone=UTC -c statement_timeout=15000 -c lock_timeout=5000 '
           '-c idle_in_transaction_session_timeout=30000')


def new_pool(url):
    if ThreadedConnectionPool is None:
        raise ImportError('PostgreSQL requires psycopg2')
    minimum = int(os.getenv('PG_POOL_MIN', '1'))
    maximum = int(os.getenv('PG_POOL_MAX', '4'))
    if not 1 <= minimum <= maximum:
        raise ValueError('Require 1 <= PG_POOL_MIN <= PG_POOL_MAX')
    options = parse_dsn(url).get('options', '')
    pool = ThreadedConnectionPool(minimum, maximum, url, options=(options+' '+OPTIONS).strip())
    pool.slots = threading.BoundedSemaphore(maximum)
    return pool


def discard(pool, conn):
    try:
        pool.putconn(conn, close=True)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
    finally:
        pool.slots.release()


def borrow(pool, timeout=5):
    for attempt in range(2):
        if not pool.slots.acquire(timeout=timeout):
            raise TimeoutError('PostgreSQL pool busy')
        try:
            conn = pool.getconn()
        except BaseException:
            pool.slots.release()
            raise
        try:
            if conn.closed:
                raise ConnectionError('Closed PostgreSQL connection')
            conn.rollback()
            if conn.autocommit:
                conn.autocommit = False
            return conn
        except Exception:
            discard(pool, conn)
            if attempt:
                raise


def release(pool, conn):
    try:
        conn.rollback()
        pool.putconn(conn)
    except Exception:
        discard(pool, conn)
    else:
        pool.slots.release()


def sqlite(path):
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except Exception:
        conn.close()
        raise
