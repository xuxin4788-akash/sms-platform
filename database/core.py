"""SQL translation, cursor normalization and transaction handling."""
import re


class Database:
    """Unified database wrapper that works with both SQLite and PostgreSQL."""
    def __init__(self, conn, db_type):
        self.conn = conn
        self.db_type = db_type
        self.binding_change = False

    def before_execute(self, query):
        pass

    def execute(self, query, params=None):
        if params is None:
            params = ()
        self.before_execute(query)
        if self.db_type == 'postgres':
            # Convert SQLite placeholders to PostgreSQL.
            # IMPORTANT: psycopg2 treats '%' as a format character whenever params
            # are passed. Any literal '%' already present in the SQL (e.g. an
            # inline LIKE '%simulado%') must be doubled to '%%' FIRST, otherwise a
            # sequence like '%s' is mistaken for an extra placeholder ->
            # "IndexError: tuple index out of range" (PG only; SQLite ignores it).
            pg_query = query.replace('%', '%%')
            pg_query = pg_query.replace('?', '%s')
            pg_query = pg_query.replace("datetime('now')", "NOW()")
            # PostgreSQL BOOLEAN columns: SQLite uses 1/0 integers, PG needs TRUE/FALSE
            pg_query = re.sub(r'\bis_active\s*=\s*1\b', 'is_active = TRUE', pg_query, flags=re.IGNORECASE)
            pg_query = re.sub(r'\bis_active\s*=\s*0\b', 'is_active = FALSE', pg_query, flags=re.IGNORECASE)
            # Convert params: if query touches is_active via placeholder, coerce int to bool
            if isinstance(params, (list, tuple)):
                params = list(params)
                # Detect is_active=? in the ORIGINAL query to map corresponding param
                for m in re.finditer(r'is_active\s*=\s*\?', query, flags=re.IGNORECASE):
                    # The '?' is at m.end()-1. Count '?' before it = zero-based param index.
                    qmark_pos = m.end() - 1
                    p_idx = query[:qmark_pos].count('?')
                    if p_idx < len(params):
                        v = params[p_idx]
                        if isinstance(v, int) and not isinstance(v, bool):
                            params[p_idx] = bool(v)
                params = tuple(params)
            # Always use RealDictCursor so rows behave like sqlite3.Row
            import psycopg2.extras
            cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(pg_query, params)
            return CursorWrapper(cur, self.db_type)
        else:
            cur = self.conn.execute(query, params)
            return CursorWrapper(cur, self.db_type)

    def executescript(self, script):
        if self.db_type == 'postgres':
            # PostgreSQL doesn't have executescript, execute as single statement
            self.conn.cursor().execute(script)
        else:
            self.conn.executescript(script)

    def before_binding_commit(self):
        raise NotImplementedError("A binding snapshot handler is required")

    def commit(self):
        if self.binding_change:
            self.before_binding_commit()
        self.conn.commit()
        self.binding_change = False

    def rollback(self):
        self.binding_change = False
        try:
            self.conn.rollback()
        except Exception:
            pass

    def close(self):
        self.conn.close()

class CursorWrapper:
    """Unified cursor wrapper that returns dict-like rows for both backends."""
    def __init__(self, cursor, db_type):
        self.cursor = cursor
        self.db_type = db_type

    @property
    def lastrowid(self):
        if self.db_type == 'postgres':
            # RETURNING id was not added; query for the last inserted OID fallback
            try:
                self.cursor.execute("SELECT LASTVAL()")
                row = self.cursor.fetchone()
                return row['lastval'] if isinstance(row, dict) else row[0]
            except Exception:
                return None
        return self.cursor.lastrowid

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is None:
            return None
        # RealDictRow is already dict-like; sqlite3.Row supports both indexing and keys
        return row

    def fetchall(self):
        rows = self.cursor.fetchall()
        return rows

    @property
    def rowcount(self):
        # Both psycopg2 and sqlite3 cursors report affected rows for
        # UPDATE/DELETE/INSERT. Expose it so callers can count bulk changes.
        try:
            return self.cursor.rowcount
        except Exception:
            return -1
