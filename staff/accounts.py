"""Employee logins are never team work accounts."""
from datetime import datetime, timedelta
import re

from auth.passwords import hash_password
from .risk import StaffError


def deadline(now, *, by_lead=False):
    if by_lead:
        return now + timedelta(days=7)
    day = (now - timedelta(hours=4)).date()
    return datetime(day.year + (day.month == 12), day.month % 12 + 1, 11, 4)


def expired(p):
    until = p['portal_access_until']
    return until is not None and datetime.utcnow() >= datetime.fromisoformat(str(until))


def eligible(db, uid):
    row = db.execute("""SELECT enabled,resigned_at,portal_access_until FROM staff_profiles
                        WHERE portal_user_id=? AND stage='confirmed'""",(uid,)).fetchone()
    return bool(row and not expired(row) and (row['enabled'] or (row['resigned_at'] and row['portal_access_until'])))


def validate_employee_password(value, current):
    if (not isinstance(value,str) or not value.isprintable() or value.strip()!=value
            or not 8<=len(value)<=128 or value==current
            or sum(bool(re.search(pattern,value)) for pattern in
                   ('[A-Za-z]', '[0-9]', r'[!-/:-@\[-`{-~]')) < 2):
        raise StaffError()


def create_account(db,p,*,password_hash=None):
    if p['portal_user_id'] or not p['enabled'] or p['resigned_at'] or expired(p):
        raise StaffError(409)
    if db.execute('SELECT 1 FROM users WHERE username=? AND deleted_at IS NULL',(p['number'],)).fetchone():
        raise StaffError(409,'Usuario ya existe / 登录名已存在')
    row = db.execute("""INSERT INTO users(username,full_name,password_hash,role,is_active,must_change_password,team_creator_id)
          VALUES (?,?,?,'staff_member',TRUE,1,?) ON CONFLICT DO NOTHING RETURNING id""",
          (p['number'],p['full_name'],password_hash or hash_password('123456'),p['team_id'])).fetchone()
    if not row:
        raise StaffError(409)
    db.execute('UPDATE staff_profiles SET portal_user_id=? WHERE id=?',(row['id'],p['id']))


def portal_summaries(db):
    """Only active, eligible employee identities for the administrator picker."""
    rows = db.execute("""SELECT portal_user_id,number,full_name,enabled,resigned_at,portal_access_until
        FROM staff_profiles WHERE stage='confirmed' AND portal_user_id IS NOT NULL""").fetchall()
    return {p['portal_user_id']: dict(number=p['number'], full_name=p['full_name'], resigned=bool(p['resigned_at']))
            for p in rows if not expired(p) and (p['enabled'] or (p['resigned_at'] and p['portal_access_until']))}
