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
    return removed + _sweep_apply_captures(db,store,now,stop) + _sweep_captures(db,store,now,stop) + _sweep_changes(db,store,now,stop)


# Any application, even a canceled one, permanently protects its verification photo.
_ORPHAN = """object_key IS NOT NULL AND expires_at<=? AND NOT EXISTS (
    SELECT 1 FROM staff_profile_change_requests r WHERE r.photo_object_key=staff_capture_tokens.object_key)
    AND NOT EXISTS (SELECT 1 FROM staff_change_attachments c WHERE c.object_key=staff_capture_tokens.object_key)
    AND NOT EXISTS (SELECT 1 FROM staff_attachments a WHERE a.object_key=staff_capture_tokens.object_key)"""


def _sweep_captures(db,store,now,stop):
    cutoff = now-timedelta(days=7)
    cursor = ''
    removed = 0
    while not stop or not stop.is_set():
        rows = db.execute(f"""SELECT id FROM staff_capture_tokens WHERE {_ORPHAN}
            AND id>? ORDER BY id LIMIT 25""",(cutoff,cursor)).fetchall()
        db.rollback()
        if not rows:
            break
        for row in rows:
            if stop and stop.is_set():
                return removed
            cursor = row['id']
            # Serialize with capture.consume, then recheck references under a fresh snapshot.
            if db.db_type=='postgres':
                db.execute('SELECT id FROM staff_capture_tokens WHERE id=? FOR UPDATE',(cursor,)).fetchone()
            else:
                db.execute('BEGIN IMMEDIATE')
            token = db.execute(f"""SELECT profile_id,object_key,purpose FROM staff_capture_tokens
                WHERE id=? AND {_ORPHAN}""",(cursor,cutoff)).fetchone()
            if not token:
                db.rollback()
                continue
            key = token['object_key']
            db.rollback()  # Expired tokens cannot be consumed. Never hold locks across OSS calls.
            try:
                store.delete(storage.checked_key(dict(token,field=token['purpose'],version=key.rsplit('/',1)[-1])))
            except Exception:
                db.rollback()
                logging.warning('Staff verification photo cleanup failed for capture %s',cursor)
                continue
            removed += db.execute(f"""UPDATE staff_capture_tokens SET object_key=NULL,mime=NULL,
                size_bytes=NULL,sha256=NULL,used_at=COALESCE(used_at,?)
                WHERE id=? AND object_key=? AND {_ORPHAN}""",(now,cursor,key,cutoff)).rowcount
            db.commit()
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


_STALE = """promoted_at IS NULL AND deleted_at IS NULL
    AND EXISTS (SELECT 1 FROM staff_profile_change_requests r
        WHERE r.id=staff_change_attachments.request_id AND r.status IN ('rejected','canceled')
        AND r.reviewed_at<=?)
    AND NOT EXISTS (SELECT 1 FROM staff_attachments a WHERE a.object_key=staff_change_attachments.object_key)"""


def _sweep_changes(db,store,now,stop):
    cutoff = now-timedelta(days=60)
    cursor = ''
    removed = 0
    while not stop or not stop.is_set():
        rows = db.execute(f"""SELECT id FROM staff_change_attachments WHERE {_STALE}
            AND id>? ORDER BY id LIMIT 25""",(cutoff,cursor)).fetchall()
        db.rollback()
        if not rows:
            break
        for item in rows:
            if stop and stop.is_set():
                return removed
            cursor = item['id']
            if db.db_type=='postgres':
                db.execute('SELECT id FROM staff_change_attachments WHERE id=? FOR UPDATE',(cursor,)).fetchone()
            else:
                db.execute('BEGIN IMMEDIATE')
            row = db.execute(f'SELECT * FROM staff_change_attachments WHERE id=? AND {_STALE}',(cursor,cutoff)).fetchone()
            # Rejected/canceled requests are terminal. A resubmission always has fresh keys.
            db.rollback()
            if not row:
                continue
            try:
                store.delete(storage.checked_key(row))
            except Exception:
                logging.warning('Staged attachment cleanup failed for %s',cursor)
                continue
            removed += db.execute(f"""UPDATE staff_change_attachments SET deleted_at=?
                WHERE id=? AND object_key=? AND {_STALE}""",(now,cursor,row['object_key'],cutoff)).rowcount
            db.commit()
    return removed


def cleanup_apply(db,row,store=None):
    try:
        key = storage.checked_apply_key(row)
        (store or storage.backend()).delete(key)
        removed = db.execute("""UPDATE staff_apply_capture_tokens SET object_key=NULL
            WHERE id=? AND object_key=?""",(row['id'],key)).rowcount
        db.commit()
        return removed
    except Exception:
        db.rollback()
        logging.warning('Application photo cleanup deferred for %s',row['id'])
        return 0


def _sweep_apply_captures(db,store,now,stop):
    cursor = ''
    removed = 0
    while not stop or not stop.is_set():
        rows = db.execute("""SELECT * FROM staff_apply_capture_tokens
            WHERE object_key IS NOT NULL AND (expires_at<=? OR used_at IS NOT NULL)
            AND id>? ORDER BY id LIMIT 25""",(now,cursor)).fetchall()
        db.rollback()
        if not rows:
            break
        for row in rows:
            if stop and stop.is_set():
                return removed
            cursor = row['id']
            removed += cleanup_apply(db,row,store)
    return removed
