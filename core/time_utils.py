"""Venezuelan report dates and SQL expressions for naive UTC timestamps."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


# Business timezone: the operations team is Venezuela-based. Stats are
# bucketed by local day (UTC-4, America/Caracas, no DST since 2007).
REPORT_TZ = 'America/Caracas'
VE_TZ = ZoneInfo(REPORT_TZ)


def ve_day_utc_bounds(date_from, date_to):
    """Convert a Venezuela calendar-day range (YYYY-MM-DD) into naive-UTC
    timestamp bounds that cover exactly that local day. Because Venezuela is
    UTC-4, local 00:00 == UTC 04:00 and local day END = next-day UTC 04:00.
    Used by record lists whose storage is naive UTC (string comparison).

    The upper bound is EXCLUSIVE (`<`), never `<= '23:59:59'`: a record stored
    at 23:59:59.500 (microseconds, PG timestamp) must still belong to the local
    day, while `<= 23:59:59` would silently drop it."""
    if not date_from and not date_to:
        return None, None
    lo = None
    hi = None
    if date_from:
        lo = (datetime.strptime(date_from, '%Y-%m-%d') + timedelta(hours=4)
              ).strftime('%Y-%m-%d %H:%M:%S')
    if date_to:
        hi = (datetime.strptime(date_to, '%Y-%m-%d') + timedelta(hours=4)
              + timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
    return lo, hi


def tz_date_expr(col, offset_hours=None, *, db_type):
    """SQL expression returning the local calendar date of a stored UTC
    timestamp, for both PostgreSQL and SQLite.

    offset_hours: fixed integer hours offset from UTC (e.g. 8 for the
    carrier's Beijing-time export, -4 for Venezuela). When None, uses the
    business timezone (REPORT_TZ) with proper named-zone handling.
    Stored columns are naive UTC (TIMESTAMP / ISO strings)."""
    if offset_hours is not None:
        if db_type == 'postgres':
            return f"({col} AT TIME ZONE 'UTC' + INTERVAL '{int(offset_hours)} hours')::date"
        mod = f"{int(offset_hours):+d} hours"
        return f"date({col}, '{mod}')"
    if db_type == 'postgres':
        return f"({col} AT TIME ZONE 'UTC' AT TIME ZONE '{REPORT_TZ}')::date"
    # SQLite stores ISO UTC strings; Venezuela is UTC-4 (no DST).
    return f"date({col}, '-4 hours')"


def _halfhour_bucket_expr(col, offset_hours=None, *, db_type):
    """SQL expression returning the half-hour bucket (0..47) of a stored UTC
    timestamp in the selected report timezone, for the per-half-hour line
    chart. 0 = 00:00-00:29, 47 = 23:30-23:59. Works on PostgreSQL and SQLite."""
    if offset_hours is not None:
        if db_type == 'postgres':
            t = f"{col} AT TIME ZONE 'UTC' + INTERVAL '{int(offset_hours)} hours'"
            return (f"(EXTRACT(HOUR FROM {t})::int * 2 + EXTRACT(MINUTE FROM {t})::int / 30)")
        mod = f'{int(offset_hours):+d} hours'
        return (f"(CAST(strftime('%H', {col}, '{mod}') AS INTEGER)*2 + "
                f"CAST(strftime('%M', {col}, '{mod}') AS INTEGER)/30)")
    if db_type == 'postgres':
        t = f"{col} AT TIME ZONE 'UTC' AT TIME ZONE '{REPORT_TZ}'"
        return (f"(EXTRACT(HOUR FROM {t})::int * 2 + EXTRACT(MINUTE FROM {t})::int / 30)")
    return (f"(CAST(strftime('%H', {col}, '-4 hours') AS INTEGER)*2 + "
            f"CAST(strftime('%M', {col}, '-4 hours') AS INTEGER)/30)")


# Reconciliation report bases the carrier dashboard can export in.
REPORT_TZ_CHOICES = {
    'carrier': 8,    # Rileci export uses Beijing time (UTC+8)
    'local': None,   # business local time (America/Caracas, Venezuela)
    'utc': 0,
}


def _today_range_sql(column, db):
    """Sargable 'today' predicate: `column >= today AND column < tomorrow`,
    using Venezuela local day (UTC-4). The `date(column) = today` form wraps
    the column in a function and forces a full scan of sms_records on every
    stats request (production-size table), defeating idx_sms_records_created_at."""
    _ve_now = datetime.utcnow() - timedelta(hours=4)
    _lo_t = (_ve_now.replace(hour=0, minute=0, second=0, microsecond=0)
             + timedelta(hours=4)).strftime('%Y-%m-%d %H:%M:%S')
    _hi_t = (_ve_now.replace(hour=0, minute=0, second=0, microsecond=0)
             + timedelta(hours=28)).strftime('%Y-%m-%d %H:%M:%S')
    return f"{column} >= '{_lo_t}' AND {column} < '{_hi_t}'"
