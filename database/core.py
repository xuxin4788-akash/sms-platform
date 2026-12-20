"""SQL translation, cursor normalization and transaction handling."""
import re
try:
    import psycopg2.extras
except ImportError:
    psycopg2 = None


# Match protected regions before substitutions. A single pass also keeps
# boolean parameter indexes aligned when literals contain question marks.
_TOKEN = re.compile(
    r'''--[^\n]*|/\*.*?\*/|\bE'(?:\\.|''|[^'\\])*'|'(?:''|[^'])*'|"(?:""|[^"])*"'''
    r"""|(?P<tag>\$(?:[a-z_]\w*)?\$).*?(?P=tag)|datetime\('now'\)"""
    r"""|\bis_active\s*=\s*(?:[01]\b|\?)|\?""", re.I | re.S)


def translate(query, params):
    values = list(params)
    index = 0

    def token(match):
        nonlocal index
        part = match[0]
        if part.lower() == "datetime('now')":
            return 'NOW()'
        active = part.lower().startswith('is_active')
        if active and part[-1] != '?':
            return 'is_active = ' + ('TRUE' if part[-1] == '1' else 'FALSE')
        if active or part == '?':
            if active and index < len(values) and type(values[index]) is int:
                values[index] = bool(values[index])
            index += 1
            return part[:-1] + '%s'
        return part

    return _TOKEN.sub(token, query.replace('%', '%%')), tuple(values)


class Database:
    """Unified database wrapper that works with both SQLite and PostgreSQL."""
    def __init__(self, conn, db_type):
        self.conn = conn
        self.discarded = False
        self.pool = None
        self.db_type = db_type
        self.binding_change = False

    def before_execute(self, query):
        pass

    def execute(self, query, params=None):
        if params is None:
            params = ()
        self.before_execute(query)
        if self.db_type == 'postgres':
            sql, values = translate(query, params)
            if psycopg2 is None:
                raise ImportError('PostgreSQL requires psycopg2')
            cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            try:
                cur.execute(sql, values)
                return CursorWrapper(cur, self.db_type)
            except BaseException:
                cur.close()
                raise
        else:
            cur = self.conn.execute(query, params)
            return CursorWrapper(cur, self.db_type)

    def executescript(self, script):
        if self.db_type == 'postgres':
            # PostgreSQL doesn't have executescript, execute as single statement
            with self.conn.cursor() as cur:
                cur.execute(script)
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
        self.conn.rollback()

    def close(self):
        self.conn.close()

class CursorWrapper:
    """Unified cursor wrapper that returns dict-like rows for both backends."""
    def __init__(self, cursor, db_type):
        self.cursor = cursor
        self.db_type = db_type
        self.rowcount = cursor.rowcount
        if db_type == 'postgres':
            self.connection = cursor.connection
            if cursor.description is None:
                cursor.close()

    @property
    def lastrowid(self):
        if self.db_type == 'postgres':
            with self.connection.cursor() as cur:
                cur.execute("SELECT LASTVAL()")
                return cur.fetchone()[0]
        return self.cursor.lastrowid

    def close(self):
        self.cursor.close()

    def fetchone(self):
        if self.db_type != 'postgres':
            return self.cursor.fetchone()
        if self.cursor.closed:
            return None
        try:
            row = self.cursor.fetchone()
        except BaseException:
            self.close()
            raise
        # Unnamed PG cursors know the result size. Preserve incremental readers.
        if row is None or self.cursor.rownumber == self.rowcount:
            self.close()
        return row

    def fetchall(self):
        if self.db_type == 'postgres' and self.cursor.closed:
            return []
        try:
            return self.cursor.fetchall()
        finally:
            if self.db_type == 'postgres':
                self.close()
