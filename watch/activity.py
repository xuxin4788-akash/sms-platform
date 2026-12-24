"""Low-level shift records shared by session and staff account changes."""
import json

HOUR = 3600000
DAY = 24 * HOUR


def shift_window(at):
    # Caracas 02:00 is 06:00 UTC. The login day spans midnight.
    start = at - (at - 6 * HOUR) % DAY
    return start, start + 16 * HOUR, start + DAY


def enabled(settings):
    return bool(settings) and json.loads(settings).get('work_watch') is True


def record_mark(db, ids, at, kind):
    # One marker per successful work transition. No timer or heartbeat writes.
    day, end, _ = shift_window(at)
    if not ids or at >= end:
        return
    marks = ','.join('?' for _ in ids)
    db.execute(f"""INSERT INTO work_activity_mark(uid,team,shift_ms,at_ms,kind,phone_country)
        SELECT w.uid,w.team,w.since_ms,?,?,CASE WHEN trim(coalesce(u.extnumber,''))='' THEN ''
            ELSE coalesce((SELECT lower(e.country) FROM extensions e WHERE e.assigned_to=u.id
                AND e.extnumber=u.extnumber ORDER BY e.id LIMIT 1),'unknown') END
        FROM work_watch w JOIN users u ON u.id=w.uid
        WHERE w.uid IN ({marks}) AND w.phase='working' AND w.since_ms>=? AND w.since_ms<=?
        ON CONFLICT DO NOTHING""",(at,kind,*ids,day,at))


def stop_at(db,ids,now):
    if not ids:
        return
    day, end, _ = shift_window(now)
    marks = ','.join('?' for _ in ids)
    record_mark(db,ids,now,'stop')
    db.execute(f"UPDATE work_watch SET phase='off' WHERE uid IN ({marks}) AND phase<>'off'",tuple(ids))
    db.execute(f"""UPDATE work_event SET recovered=? WHERE uid IN ({marks}) AND anchor>=?
        AND recovered IS NULL AND kind IN ('lost','logout')""",(min(now,end),*ids,day))
