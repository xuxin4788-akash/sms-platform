"""Shared profile locking and review history for onboarding and the periodic scanner."""

from datetime import datetime
from uuid import uuid4

from .risk import StaffError


def profile(db, pid, lock=False):
    suffix = " FOR UPDATE" if lock and db.db_type == "postgres" else ""
    row = db.execute(
        "SELECT * FROM staff_profiles WHERE id=?" + suffix, (pid,)
    ).fetchone()
    if not row:
        raise StaffError(404)
    return dict(row)


def log(db, p, previous, action, actor, note=None, issued=None):
    db.execute(
        """INSERT INTO staff_review_log
        (id,profile_id,from_stage,to_stage,action,actor,note,target_team_id,target_lead_id,issued_number,occurred_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            uuid4().hex,
            p["id"],
            previous,
            p["stage"],
            action,
            actor,
            note,
            p.get("team_id"),
            p.get("lead_id"),
            issued,
            datetime.utcnow(),
        ),
    )
