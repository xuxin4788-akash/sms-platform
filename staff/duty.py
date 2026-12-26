"""VE calendar rules shared by schedule editing, reminders and enforcement."""

from datetime import date, datetime, timedelta, timezone
from core.time_utils import VE_TZ

SCHEDULE_ENFORCE_FROM = '2027-01-01'


def status_for(confirmed, day, explicit):
    if explicit or not confirmed:
        return explicit
    start = datetime.fromisoformat(str(confirmed)).replace(tzinfo=timezone.utc).astimezone(VE_TZ).date()
    if start <= date.fromisoformat(day) <= start + timedelta(days=6 - start.weekday()):
        return 'duty'
    return None


def cancel_pending(db, actor, now, *, profile_id=None, lead_id=None):
    """Close pending adjustments in the same transaction as a scope change."""
    if (profile_id is None) == (lead_id is None):
        raise ValueError('Expected exactly one schedule scope')
    column, value = ('profile_id', profile_id) if profile_id is not None else ('lead_id', lead_id)
    db.execute(
        f"""UPDATE staff_duty_change_requests SET status='canceled', reviewed_at=?, reviewed_by=?
        WHERE {column}=? AND status='pending'""",
        (now, actor, value),
    )
