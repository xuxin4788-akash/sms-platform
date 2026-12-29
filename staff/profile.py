"""Shared profile validation, mutation and employee session checks."""

from auth.session import actor_lock_ids, impersonating, verify_actor
from datetime import datetime
import json
import re

from flask import g, jsonify, request

from database.locks import lock_users, share_users
from . import accounts, application, risk, workflow
from .risk import StaffError

EDITABLE = {
    'email',
    'contact_phone',
    'residence_state',
    'power_backup',
    'power_backup_other',
    'payout_account',
    *application.QUESTIONS,
}


def payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or (request.content_length or 0) > 16384:
        raise StaffError()
    return data


def validate(p, data):
    if not data or data.keys() - EDITABLE:
        raise StaffError()
    result = application.validate(data, p)
    if 'payout_account' in data:
        val = data['payout_account']
        if not isinstance(val, str) or not re.fullmatch('[0-9]{0,32}', val):
            raise StaffError()
        result['payout_account'] = val
    result.pop('phone_hash', None)
    return result


def modify(db, p, changes):
    if 'contact_phone' in changes:
        changes['phone_hash'] = risk.fingerprint('phone', changes['contact_phone'])
    if 'payout_account' in changes:
        changes['payout_confirmed_at'] = datetime.utcnow() if changes['payout_account'] else None
    changes['updated_at'] = datetime.utcnow()
    fields = ','.join(k + '=?' for k in changes)
    db.execute(
        f'UPDATE staff_profiles SET {fields},revision=revision+1 WHERE id=?', (*changes.values(), p['id'])
    )


def safe_changes(db, p, data):
    changes = validate(p, data)
    phone, identity = risk.hashes(db, p)
    if 'contact_phone' in changes:
        phone = risk.fingerprint('phone', changes['contact_phone'])
    risk.check(db, phone, identity, p['country'], changes.get('contact_phone', p['contact_phone']))
    return changes


def missing_fields(db, p):
    documents = {
        r['field']
        for r in db.execute(
            """
        SELECT field FROM staff_documents WHERE profile_id=?
        UNION SELECT field FROM staff_attachments WHERE profile_id=? AND deleted_at IS NULL
          AND field IN ('front','portrait')""",
            (p['id'], p['id']),
        ).fetchall()
    }
    missing = []
    if not p['identity_hash'] or 'identity' not in documents:
        missing.append('identity')
    missing.extend(k for k in ('front', 'portrait') if k not in documents)
    missing.extend(k for k in ('email', 'residence_state') if not (p[k] or '').strip())
    other = (p['power_backup_other'] or '').strip()
    if not other:
        if p['power_backup'] in ('other', '["other"]'):
            missing.append('power_backup_other')
        elif not json.loads((p['power_backup'] or '').strip() or '[]'):
            missing.append('power_backup')
    return missing


def identity_taken(db, pid, digest):
    if db.execute(
        'SELECT 1 FROM staff_profiles WHERE identity_hash=? AND id<>? LIMIT 1', (digest, pid)
    ).fetchone():
        return True
    if db.execute(
        "SELECT 1 FROM staff_profile_change_requests WHERE status='pending' AND identity_hash=? AND profile_id<>? LIMIT 1",
        (digest, pid),
    ).fetchone():
        return True
    # Only profiles without an indexed fingerprint need the legacy encrypted lookup.
    legacy = db.execute(
        """SELECT p.id,p.phone_hash,p.identity_hash FROM staff_profiles p
        JOIN staff_documents d ON d.profile_id=p.id AND d.field='identity'
        WHERE (p.identity_hash IS NULL OR p.identity_hash='') AND p.id<>?""",
        (pid,),
    ).fetchall()
    return any(risk.hashes(db, row)[1] == digest for row in legacy)


def finish(db, p, event, note='', status=200, **result):
    workflow.log(db, p, p['stage'], event, g.user['id'], note)
    db.commit()
    return jsonify(ok=True, **result), status


def request_values(raw):
    values = {k:v for k,v in json.loads(raw).items() if k in EDITABLE or k=='full_name'}
    if 'power_backup' in values:
        value = values['power_backup']
        if isinstance(value, str):
            value = [] if value in ('other', '["other"]') else json.loads(value or '[]')
        values['power_backup'] = value or []
    return values


def preview_actor(db, team):
    # Wait for in-flight reviews before checking status. Other readers remain compatible.
    # verify_actor already locks both switched actors exclusively. Avoid lock upgrades.
    if not impersonating():
        share_users(db, team, g.user['id'])
    return current_user(db)


def current_user(db):
    row = verify_actor(db, g.user)
    if not row:
        raise StaffError(403)
    return dict(row)


def own(db, write=True):
    uid = g.user['id']
    if g.user['role'] != 'staff_member':
        raise StaffError(403)
    pg_write = write and db.db_type == 'postgres'
    if write:
        # Match managed()'s user order before locking the profile and inserting child rows.
        team = None
        if pg_write:
            candidate = db.execute(
                'SELECT team_id,id FROM staff_profiles WHERE portal_user_id=?', (uid,)
            ).fetchone()
            if candidate:
                team = candidate['team_id']
        actors = actor_lock_ids(g.user)
        if team is not None:
            lock_users(db, *(i for i in actors if i < team))
            share_users(db, team)
            lock_users(db, *(i for i in actors if i >= team))
        else:
            lock_users(db, *actors)
        if current_user(db)['must_change_password'] and not g.impersonate_bypass and request.endpoint != 'portal_password':
            raise StaffError(403)
    row = db.execute('SELECT id FROM staff_profiles WHERE portal_user_id=?', (uid,)).fetchone()
    if not row or not accounts.eligible(db, uid):
        raise StaffError(403)
    person = workflow.profile(db, row['id'], write)
    if pg_write and (not candidate or person['id'] != candidate['id'] or person['team_id'] != team):
        raise StaffError(409)
    if (
        person['resigned_at']
        and db.execute(
            """SELECT 1 FROM staff_review_log
            WHERE profile_id=? AND action='resign' AND actor=target_lead_id""",
            (person['id'],),
        ).fetchone()
    ):
        if request.endpoint not in ('portal_password', 'portal_me', 'portal_payroll'):
            raise StaffError(403)
        person['read_only'] = True
    return person


def open_order(db, p):
    row = db.execute(
        """SELECT id,fields_json,reason,created_at,due_date_ve FROM staff_profile_corrections
        WHERE profile_id=? AND team_id=? AND status='open'""",
        (p['id'], p['team_id']),
    ).fetchone()
    if row:
        return dict(
            id=row['id'],
            fields=json.loads(row['fields_json']),
            reason=row['reason'],due_date_ve=row['due_date_ve'],
            created_at=row['created_at'],
        )
