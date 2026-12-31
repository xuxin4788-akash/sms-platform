"""Timezone unification regression tests (batch 2026-12):
- every Python-side "VE today" base derives from utcnow (not server-local),
- storage writes use UTC,
- daily quotas use UTC half-open windows (never date(created_at)=VE-today),
- SMS `delivered` keeps consuming the daily quota (no release on DR),
- email send locks the account row BEFORE reading the counter,
- PG date-typed rows are str()-normalized before use as dict keys,
- auto-clear persists its last-success VE date in the DB.

Run: python tests/test_timezone_audit.py
"""
import os
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

APP_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app.py')
_SRC = open(APP_PATH, encoding='utf-8').read()
for module in ('core/time_utils.py', 'core/http_utils.py', 'core/errors.py', 'cli.py',
               'users/routes.py', 'users/permissions.py', 'users/batch.py',
               *(path for package in ('contacts', 'reports', 'mailer', 'voice', 'sms',
                                      'auth', 'database', 'settings', 'staff', 'cases', 'desktop_watch')
                 for path in sorted(Path(APP_PATH).parent.glob(package+'/*.py')))):
    with open(os.path.join(os.path.dirname(APP_PATH), module), encoding='utf-8') as source:
        _SRC += '\n' + source.read()
_SPEC = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'DATA_SPEC.md'),
             encoding='utf-8').read()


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
            # install() closures indent the original write sites one level deeper.
            self.assertTrue(marker in _SRC or marker.replace('\n', '\n    ') in _SRC,
                            f"missing UTC write marker: {marker!r}")

    def test_ve_today_and_bounds(self):
        """Exercise the actual quota predicate at midnight without starting workers."""
        import ast
        from datetime import datetime, timedelta
        from unittest.mock import Mock

        funcs = [n for n in ast.parse(_SRC).body if isinstance(n, ast.FunctionDef)
                 and n.name in ('ve_day_utc_bounds', '_today_range_sql')]
        clock = Mock(wraps=datetime)
        scope = dict(datetime=clock, timedelta=timedelta)
        exec(compile(ast.Module(body=funcs, type_ignores=[]), APP_PATH, 'exec'), scope)
        for hour, day, following in [(3, '2026-12-31', '2027-01-01'), (4, '2027-01-01', '2027-01-02')]:
            clock.utcnow.return_value = datetime(2027, 1, 1, hour)
            lo, hi = day + ' 04:00:00', following + ' 04:00:00'
            self.assertEqual(scope['ve_day_utc_bounds'](day, day), (lo, hi))
            self.assertEqual(scope['_today_range_sql']('ts', None),
                             f"ts >= '{lo}' AND ts < '{hi}'")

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
        # Set UTC before the first transaction, including after a rollback.
        from database import connections
        from unittest.mock import patch
        with patch.object(connections, 'ThreadedConnectionPool') as pool:
            connections.new_pool('postgresql:///offline?options=-csearch_path%3Disolated')
            options = pool.call_args.kwargs['options']
            self.assertIn('-c timezone=UTC', options)
            self.assertIn('-csearch_path=isolated', options)
        # init_db bootstrap connection (already autocommit=True before SET).
        self.assertIn('cur.execute("SET TIME ZONE \'UTC\'")', _SRC)
        # CSV headers and data share one read-only transaction. Pin UTC before either query.
        export = _SRC.split('def _export_records(channel):', 1)[1].split('def activity_feed', 1)[0]
        snapshot = export.index("conn.set_session(isolation_level='REPEATABLE READ', readonly=True)")
        utc = export.index("SET LOCAL TIME ZONE 'UTC'")
        self.assertLess(snapshot, utc)
        self.assertLess(utc, export.index('pcur.execute(*translate(count_sql'))
        self.assertLess(utc, export.index('cursor.execute(*translate(sql'))

    # ---- P0-01: daily quotas MUST use UTC half-open day windows ----
    def test_daily_quota_uses_utc_halfopen_window(self):
        """count_today_sms/count_today_emails must aggregate on _today_range_sql
        (>= VE-today 04:00 UTC AND < VE-tomorrow 04:00 UTC) and must NEVER use
        `date(created_at) = ve_today_expr` (UTC date col vs VE date breaks the
        20:00-23:59 VE window)."""
        self.assertIn("_today_range_sql('created_at', db)", _SRC)
        # The old (broken) pattern must be gone from the quota counters: search
        # for `date(` applied to created_at in the same statement as a quota.
        for m in re.finditer(r"date\((?:r\.)?created_at\)\s*=\s*ve_today_expr", _SRC):
            line = _SRC[:m.start()].count('\n') + 1
            self.fail(f"UTC-date vs VE-date quota bug still present at line {line}")

    def test_sms_quota_counts_delivered(self):
        """Both caps consume the view's frozen decision. Legacy DRs keep quota."""
        with open(os.path.join(os.path.dirname(APP_PATH),'sms_billing.py')) as f:
            billing = f.read()
        self.assertIn("status IN ('sent','pending','delivered','verifying','failed')", billing)
        self.assertIn("status='pending' OR chargeable=1", billing)
        self.assertGreaterEqual(_SRC.count("AND quota_used=1"),2)
        self.assertIn("_sms_status_from_code", _SRC)

    def test_email_send_locks_before_counter(self):
        """P0-03: send_email must row-lock the account BEFORE reading the daily
        counter; the lock must NOT live in the read-only config endpoint."""
        # Lock acquisition inside the send path.
        self.assertIn("lock_user_row(db, user['id'])", _SRC)
        # The comment asserting the anti-TOCTOU lock placement.
        self.assertIn("Lock anti-TOCTOU ANTES de leer el contador diario", _SRC)
        # COUNT occurs AFTER the lock inside send_email.
        m = re.search(r"lock_user_row\(db, user\['id'\]\).{0,2000}?count_today_emails\(db, user\['id'\]\)",
                      _SRC, re.S)
        self.assertTrue(m, "send_email must read the counter only after taking the row lock")
        # The GET config endpoint must NOT lock (it only reads configuration).
        self.assertIn("el lock de fila (lock_user_row) NO va aqui", _SRC)

    # ---- P1-01: PG team stats dict keys ----
    def test_pg_team_stats_str_date_keys(self):
        """PG returns datetime.date for tz_date_expr columns; the code must
        str()-normalize before using them as dict keys or PG shows 0."""
        self.assertIn("stats[str(row['day'])]", _SRC)
        self.assertIn("daily_stats[str(dr['day'])]", _SRC)

    # ---- P1-02: inclusive-to-exclusive end of day ----
    def test_date_bounds_exclusive_upper(self):
        """P1-02: filters must use `< next-day-04:00 UTC` (exclusive) so a row
        at 23:59:59.500 still belongs to the local day."""
        # Both lists and downloads use the same date predicate.
        shared = _SRC.split('def _record_query(channel):', 1)[1].split('def _record_list', 1)[0]
        self.assertIn("('r.created_at < ?', hi)", shared)
        self.assertEqual(_SRC.count('source, params, order = _record_query(channel)'), 2)
        # ve_day_utc_bounds upper bound: same-day + 4h + 1 day (exclusive).
        self.assertIn("+ timedelta(hours=4)\n              + timedelta(days=1)",
                      _SRC)
        # The explanatory docstring about 23:59:59.500 must stay.
        self.assertIn("23:59:59.500", _SRC)

    # ---- P1-03: auto-clear persisted last-success date ----
    def test_auto_clear_persists_last_success(self):
        """auto-clear must persist its last successful VE date in the DB so a
        restart / second worker within the same VE day cannot run it again.
        P1-04 (round 2): the DELETE and the success-date marker must land in the
        SAME transaction — the setting write is deferred (commit=False) and a
        single db.commit() closes both, leaving no crash window between them."""
        self.assertIn("_setting_get('auto_clear_last_success_ve_date', '')", _SRC)
        self.assertIn("_setting_set('auto_clear_last_success_ve_date', ve_today, commit=False)", _SRC)
        # The guard runs AFTER acquiring the cross-worker lock. Round-3 (P1-4):
        # it must report 'locked' as an explicit status (never treated as done).
        self.assertIn("if not lock_acquired:\n                return {'status': 'locked', 'deleted': 0,", _SRC)
        self.assertIn("if last_done == ve_today:\n                    return {'status': 'already_done', 'deleted': 0,", _SRC)
        # In-process date cache in the scheduler loop reduces redundant DB polls;
        # round-3: updated ONLY on success/already_done.
        self.assertIn("_AUTO_CLEAR_DONE_VE", _SRC)
        self.assertIn("status = result.get('status') if isinstance(result, dict) else ''", _SRC)
        self.assertIn("if status in ('success', 'already_done'):", _SRC)

    # ---- P1-04: Infinity connectivity test uses operator-local time ----
    def test_infinity_test_uses_operator_time(self):
        """The Infinity pull probe must express 'now' in the operator's timezone
        (+8 default), exactly like cdr/active queries, or the 7-day window
        misses recent calls."""
        self.assertIn("_op_now = datetime.utcnow() + timedelta(hours=_voice_server_tz_hours())", _SRC)
        self.assertIn("w_end = (_op_now + timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S')", _SRC)

    def test_sms_limit_editor(self):
        js = Path(__file__).resolve().parents[1] / 'static/js'
        code = (js/'app.js').read_text() + (js/'access.js').read_text() + (js/'pages/config.js').read_text()
        for old in ['global-daily-limit','team-limit-', 'daily-limit-input','sms_limit']:
            self.assertNotIn(old, code)
        self.assertIn("number('sms_cap'", code)
        self.assertIn('name="sms_cap_', code)

    # ---- DATA_SPEC sync ----
    def test_data_spec_quota_semantics_synced(self):
        """DATA_SPEC must document the new quota semantics (delivered included,
        half-open UTC window, team service caps)."""
        for needle in ["含 delivered", "COALESCE(quota_reserved_at,created_at)", "_today_range_sql('created_at')",
                       "`users.daily_limit`（停用）"]:
            self.assertIn(needle, _SPEC)


if __name__ == '__main__':
    unittest.main(verbosity=2)