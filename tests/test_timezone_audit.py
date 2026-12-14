"""Timezone unification regression tests (batch 2026-12):
ensure every Python-side "VE today" base derives from utcnow (not server-local),
storage writes use UTC, and the module-level helpers behave deterministically.

Run: python tests/test_timezone_audit.py
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

APP_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app.py')
_SRC = open(APP_PATH, encoding='utf-8').read()


class TimezoneAuditTest(unittest.TestCase):

    def test_no_server_local_datetime_now_for_stats_base(self):
        """Any `datetime.now() ± offset` (server-local naive) is banned; the
        stats base must come from utcnow so results are identical on any host."""
        banned = [
            r"datetime\.now\(\)\s*[+\-]\s*timedelta",
            r"datetime\.now\(\)\s*\.strftime",
            r"datetime\.now\(\)\.isoformat",
        ]
        for pat in banned:
            for m in re.finditer(pat, _SRC):
                line = _SRC[:m.start()].count('\n') + 1
                self.fail(f"server-local datetime.now() arithmetic at line {line}: {m.group(0)}")

    def test_no_datetime_now_in_writes(self):
        """Database writes must use UTC (datetime.utcnow / SQL dates) — grep for
        `now = datetime.now()` patterns that feed created_at/sent_at/updated_at."""
        for m in re.finditer(r"now\s*=\s*datetime\.now\(\)", _SRC):
            line = _SRC[:m.start()].count('\n') + 1
            self.fail(f"local-now write at line {line}")

    def test_storage_writes_use_utcnow(self):
        """The audited write sites must now reference datetime.utcnow()."""
        for marker in ["(email, reason, (detail or '')[:500], datetime.utcnow())",
                       "now = datetime.utcnow()\n        sent = failed = 0",
                       "now = datetime.utcnow()\n    cur = db.execute",
                       "now = datetime.utcnow()\n    updater"]:
            self.assertIn(marker, _SRC, f"missing UTC write marker: {marker!r}")

    def test_ve_today_expr_and_bounds(self):
        """Helpers must stay UTC-4 based, never server-local."""
        self.assertIn("date('now', '-4 hours')", _SRC)
        self.assertIn("(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' + INTERVAL '-4 hours')::date", _SRC)
        # ve_day_utc_bounds converts VE local day => naive UTC window.
        self.assertIn("timedelta(hours=4)", _SRC)

    def test_voice_monitor_stale_display_ve(self):
        """voice monitor stale rows must render initiated_at via _utc_to_ve."""
        self.assertIn("d['initiated_at'] = _utc_to_ve(d.get('initiated_at'))", _SRC)

    def test_auto_clear_scheduler_uses_ve(self):
        """Scheduled auto-clear must fire on Venezuela business time."""
        self.assertIn("now = datetime.utcnow() - timedelta(hours=4)", _SRC)

    def test_pg_connection_forces_utc_session(self):
        """PG NOW()/DEFAULT NOW() follows the server session timezone; the app
        must pin every PG connection to UTC so storage stays naive UTC on any
        host (SQLite datetime('now') is already always UTC)."""
        # Pooled connection borrowed per request in get_db().
        self.assertIn("pcur.execute(\"SET TIME ZONE 'UTC'\")", _SRC)
        # init_db bootstrap connection.
        self.assertIn('cur.execute("SET TIME ZONE \'UTC\'")', _SRC)
        # Dedicated streaming-export connection.
        self.assertIn('conn.cursor().execute("SET TIME ZONE \'UTC\'")', _SRC)


if __name__ == '__main__':
    unittest.main(verbosity=2)