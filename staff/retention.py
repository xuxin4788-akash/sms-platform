"""Daily sweep under the independent worker's existing background.lock."""
from datetime import datetime, timedelta
import logging
from uuid import uuid4

from . import storage


def sweep(db,store,now,stop=None):
    cursor = ''
    removed = 0
    while not stop or not stop.is_set():
        rows = db.execute("""SELECT a.* FROM staff_attachments a JOIN staff_profiles p ON p.id=a.profile_id
            WHERE p.stage='rejected' AND p.rejected_at<=? AND a.deleted_at IS NULL AND a.id>?
            ORDER BY a.id LIMIT 25""",(now-timedelta(days=60),cursor)).fetchall()
        db.rollback()
        if not rows:
            break
        for row in rows:
            if stop and stop.is_set():
                return removed
            cursor = row['id']
            try:
                store.delete(storage.checked_key(row))
            except Exception:
                logging.warning('Staff retention deletion failed for attachment %s',cursor)
                continue
            if db.execute("""UPDATE staff_attachments SET deleted_at=? WHERE id=? AND deleted_at IS NULL""",
                          (datetime.utcnow(),cursor)).rowcount:
                # No human actor. Keep system actions separate from user document views.
                db.execute("""INSERT INTO staff_review_log
                    (id,profile_id,from_stage,to_stage,action,note,occurred_at)
                    VALUES (?,?,'rejected','rejected','attachment_cleanup',?,?)""",
                    (uuid4().hex,row['profile_id'],row['field'],datetime.utcnow()))
                db.commit()
                removed += 1
            else:
                db.rollback()
    return removed


def daily(application,stop,previous):
    if not storage.configured():
        return previous
    now = datetime.utcnow()
    day = (now-timedelta(hours=4)).date()
    if day!=previous:
        with application.app.app_context():
            sweep(application.get_db(),storage.backend(),now,stop)
    return day
