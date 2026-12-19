"""One PostgreSQL pool per worker. Reset borrowed connections before first use."""
import sqlite3


def new_pool(url):
    from psycopg2.pool import ThreadedConnectionPool
    return ThreadedConnectionPool(1, 4, url)


def discard(pool, conn):
    try:
        pool.putconn(conn, close=True)
    except Exception:
        conn.close()


def borrow(pool):
    for attempt in range(2):
        conn = pool.getconn()
        try:
            if conn.closed:
                raise ConnectionError('Closed PostgreSQL connection')
            conn.rollback()
            # Commit SET separately so a request rollback cannot revert the timezone.
            conn.autocommit = True
            with conn.cursor() as pcur:
                pcur.execute("SET TIME ZONE 'UTC'")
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
