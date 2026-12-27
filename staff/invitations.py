"""Shared invitation and recruiter checks for intake and temporary photos."""
from datetime import datetime
import hashlib
import re

import business_policy
from .risk import StaffError


def recruiter(db,uid):
    row = db.execute("""SELECT team_creator_id FROM users WHERE role='hr_recruiter' AND id=?
            AND deleted_at IS NULL AND is_active=1""",(uid,)).fetchone()
    if not row or not business_policy.onboarding_enabled(db,row['team_creator_id']):
        raise StaffError(403)


def invitation(db,token):
    if not re.fullmatch('[A-Za-z0-9_-]{32}',token):
        raise StaffError()
    digest = hashlib.sha256(token.encode()).hexdigest()
    valid = """token_hash=? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)
               AND (max_uses=0 OR used_count<max_uses)"""
    link = db.execute('SELECT id,recruiter_id,source,country FROM staff_invite_links WHERE '+valid,
                      (digest,datetime.utcnow())).fetchone()
    if not link:
        raise StaffError()
    recruiter(db,link['recruiter_id'])
    return link
