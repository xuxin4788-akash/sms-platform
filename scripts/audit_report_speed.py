"""Run with python -u -B - inside app. No app initialization or delivery workers."""

import ast
import os
import time
import re
import psycopg2
import access_policy
from reports import team_summary
from datetime import date
from pathlib import Path
from datetime import timedelta
from flask import g
from scripts.audit_settlement_windows import load_api


def run():
    c = psycopg2.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=5,
        application_name="C_readonly",
        options=psycopg2.extensions.parse_dsn(os.environ["DATABASE_URL"]).get("options", "")
        + " -c default_transaction_read_only=on -c timezone=UTC -c statement_timeout=15000 -c lock_timeout=1000 -c idle_in_transaction_session_timeout=45000",
    )
    c.set_session(readonly=True, isolation_level="REPEATABLE READ")
    a = load_api(c)
    env = a._settlement_report.__globals__
    env.update(access_policy=access_policy, team_summary=team_summary)
    names = set(
        """admin_work_quality _phone_digits_tail _quality_voice_gaps _quality_touches
    get_unified_stats _date_range_sql _admin_team_rows _team_scope_owner_id _is_custom_role
    _BUILTIN_ROLES sms_segment_breakdown_grouped normalize_country _SUPPORTED_COUNTRIES get_sms_unit_price_for""".split()
    )
    for n in ast.parse(Path("app.py").read_bytes()).body:
        k = (
            n.name
            if isinstance(n, ast.FunctionDef)
            else getattr(n.targets[0], "id", None) if isinstance(n, ast.Assign) else None
        )
        if k in names:
            if isinstance(n, ast.FunctionDef):
                n.decorator_list = []
            exec(compile(ast.Module([n], []), "app.py", "exec"), env)
            names.remove(k)
    if names:
        raise SystemExit(str(names))
    db = a.get_db()
    s = c.cursor()

    def one(q):
        s.execute(q)
        return s.fetchone()

    def guard():
        if one(
            "select current_setting('transaction_read_only'),count(*)>0 and bool_and(is_active is false) from email_config"
        ) != ("on", True):
            raise SystemExit("STOP read-only/mail")

    def stats():
        return one(
            "select blks_hit,blks_read,temp_bytes,deadlocks from pg_stat_database where datname=current_database()"
        )

    original = db.execute

    def timed(q, *args, **kw):
        t = time.perf_counter()
        try:
            return original(q, *args, **kw)
        finally:
            tab = re.search(r"\bfrom\s+(\w+)", q, re.I)
            times.append(((time.perf_counter() - t) * 1000, tab[1] if tab else "-"))

    times = []
    db.execute = timed
    guard()
    end = one("select (now() at time zone 'America/Caracas')::date-1")[0]
    if os.getenv("END_VE"):
        requested = date.fromisoformat(os.environ["END_VE"])
        if requested > end:
            raise SystemExit("Only completed VE days")
        end = requested
    old = (
        "(select min(created_at) from webphone_records)"
        if "created_at" in a.table_columns("webphone_records")
        else "NULL"
    )
    first = one(f"""select (least((select min(created_at) from sms_attempts),
    (select min(created_at) from email_records),(select min(created_at) from voice_records),
    {old},(select min(created_at) from contact_groups),
    (select min(started_at::timestamp) from infinity_cdr))-interval '4 hours')::date""")[0]
    first = min(first or end, end)
    uid = one(
        "select id from users where role='admin' and is_active and deleted_at is null order by id limit 1"
    )[0]
    base = stats()
    c.rollback()
    print("READ ONLY mail paused VE", first, end)
    for days in [1, 7, 30, 90, 0]:
        x, y = str(end - timedelta(days=days - 1) if days else first), str(end)
        lo, hi = a.ve_day_utc_bounds(x, y)
        for key, fn in [
            ("quality", env["admin_work_quality"]),
            (
                "overview",
                lambda: access_policy.agent_overview(
                    db, uid, None, lo, hi, x, y, a._real_infin8linx_rows, True, manager=True, parse_time=a._parse_cdr_datetime
                ),
            ),
            ("teams", env["get_unified_stats"]),
            ("settlement", a._settlement_report),
        ]:
            guard()
            times = []
            print("BEGIN", days or "ALL", key, x, y)
            with a.app.test_request_context("/", query_string=dict(date_from=x, date_to=y)):
                g.user = dict(id=uid, role="admin")
                t = time.perf_counter()
                r = fn()
                elapsed = (time.perf_counter() - t) * 1000
                if getattr(r, "status_code", 0) != 200:
                    raise SystemExit("report error")
                data = r.get_json()
                rows = data[
                    dict(
                        quality="accounts", overview="rows", teams="all_teams_list", settlement="accounts"
                    )[key]
                ]
                if key == "settlement" and not data["review"]["balanced"]:
                    raise SystemExit("unbalanced")
            c.rollback()
            top = sorted(times, reverse=True)[:3]
            print(
                "RESULT",
                days or "ALL",
                key,
                "rows",
                len(rows),
                "ms %.1f SQL %d SQLms %.1f" % (elapsed, len(times), sum(v for v, _ in times)),
                "top",
                [(k, round(v, 1)) for v, k in top],
            )
            del rows, data, r
            time.sleep(1)
    guard()
    print("DB delta hit/read/temp_bytes/deadlocks", [v - b for v, b in zip(stats(), base)])
    c.rollback()
    c.close()
    print("20/20, settlement balanced 5/5, ROLLBACK mail paused")


if __name__ == "__main__":
    run()
