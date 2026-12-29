"""Confirmed staff requests. Profile locks serialize every transition, including resignation."""

from datetime import datetime
import json
from uuid import uuid4

from flask import g, jsonify, request

from . import application, attachments, capture, crypto, profile, risk, storage, workflow
from .risk import StaffError
from .profile import open_order

FILES = set(attachments.FIELDS)
CORRECTION_FIELDS = (profile.EDITABLE - {'power_backup_other'}) | FILES | {'identity', 'full_name'}
SELF_FIELDS = (CORRECTION_FIELDS - {'front', 'identity'}) | {'power_backup_other'}


def active(p):
    if p['stage'] != 'confirmed' or not p['enabled'] or p['resigned_at']:
        raise StaffError(403)


def available(db, p):
    active(p)
    if db.execute(
        "SELECT 1 FROM staff_profile_change_requests WHERE profile_id=? AND status='pending'", (p['id'],)
    ).fetchone():
        raise StaffError(409)


def versions(db, p, fields):
    rows = db.execute(
        """SELECT field,version,0 AS priority FROM staff_documents WHERE profile_id=?
        UNION ALL SELECT field,version,1 FROM staff_attachments WHERE profile_id=? AND deleted_at IS NULL
        ORDER BY priority""",
        (p['id'], p['id']),
    ).fetchall()
    current = {r['field']: r['version'] for r in rows}
    return {k: current.get(k, '') for k in fields}


def order_fields(db, p, fields):
    if (
        not isinstance(fields, list)
        or not fields
        or any(not isinstance(k, str) or k not in CORRECTION_FIELDS for k in fields)
    ):
        raise StaffError()
    if (
        p['country'] == 've'
        and 'payout_account' in fields
        and 'portrait' not in fields
        and 'portrait' in profile.missing_fields(db, p)
    ):
        raise StaffError(400, 'Incluya la foto del empleado / 请同时要求补充个人照')
    return list(dict.fromkeys(fields))


def create_order(db, p, fields, reason):
    available(db, p)
    fields = order_fields(db, p, fields)
    now, cid = datetime.utcnow(), uuid4().hex
    if not db.execute(
        """INSERT INTO staff_profile_corrections
        (id,profile_id,team_id,requested_by,status,fields_json,reason,created_at,updated_at)
        VALUES (?,?,?,?,'open',?,?,?,?) ON CONFLICT DO NOTHING""",
        (cid, p['id'], p['team_id'], g.user['id'], json.dumps(fields), reason, now, now),
    ).rowcount:
        raise StaffError(409)
    profile.modify(db, p, {})
    workflow.log(db, p, p['stage'], 'correction_requested', g.user['id'], reason)
    return cid


def transition(db, p, cid, expected, status):
    now = datetime.utcnow()
    closed = status not in ('open', 'submitted')
    if not db.execute(
        """UPDATE staff_profile_corrections SET status=?,updated_at=?,closed_at=?,closed_by=?
        WHERE profile_id=? AND team_id=? AND id=? AND status=?""",
        (
            status,
            now,
            now if closed else None,
            g.user['id'] if closed else None,
            p['id'],
            p['team_id'],
            cid,
            expected,
        ),
    ).rowcount:
        raise StaffError(409)


def close_all(db, p, now):
    db.execute(
        """UPDATE staff_profile_change_requests SET status='canceled',reviewed_at=?,reviewed_by=?
        WHERE profile_id=? AND status='pending'""",
        (now, g.user['id'], p['id']),
    )
    db.execute(
        """UPDATE staff_profile_corrections SET status='canceled',closed_at=?,updated_at=?,closed_by=?
        WHERE profile_id=? AND status IN ('open','submitted')""",
        (now, now, g.user['id'], p['id']),
    )


def read_payload():
    if request.is_json:
        return profile.payload()
    form = attachments.form_data(completion=True)
    if 'payload' not in form:
        return form
    if set(form) != {'payload'} or len(form['payload']) > 16384:
        raise StaffError()
    try:
        data = json.loads(form['payload'])
    except (ValueError, RecursionError):
        raise StaffError() from None
    if not isinstance(data, dict):
        raise StaffError()
    return data


def normalize(p, values):
    data = dict(values)
    changes = {}
    if 'full_name' in data:
        name = application.required(data.pop('full_name'), 100)
        if not any(c.isalpha() for c in name):
            raise StaffError()
        changes['full_name'] = name
    if data:
        if p['power_backup'] in ('other', '["other"]'):
            p = dict(p, power_backup='[]')
        changes.update(profile.validate(p, data))
    return changes


def check_risk(db, p, changes, digest, kind, approve=False):
    risk.risk_lock(db, True)
    if db.execute(
        "SELECT 1 FROM staff_blacklist WHERE source_profile_id=? AND lifted_at IS NULL", (p['id'],)
    ).fetchone():
        raise risk.BlockedApplicant()
    if digest:
        if kind == 'first_complete':
            known = risk.hashes(db, p)[1]
            if known and known != digest:
                raise risk.BlockedApplicant()
        if profile.identity_taken(db, p['id'], digest):
            raise risk.BlockedApplicant()
    phone, identity = risk.hashes(db, p)
    value = changes.get('contact_phone', p['contact_phone'])
    if 'contact_phone' in changes:
        phone = risk.fingerprint('phone', value)
    if approve or kind == 'self_change':
        risk.check(db, phone, digest or identity, p['country'], value)
        return []
    return risk.inspect_hits(db, p['country'], value, phone, digest or identity)


def validate_submission(db, p, kind, cid, values, files, confirmed, camera):
    available(db, p)
    order = open_order(db, p)
    fields = set(values) | files
    if files - FILES or values.keys() & FILES:
        raise StaffError()
    if kind == 'correction':
        if not order or order['id'] != cid:
            raise StaffError(409)
        required = set(order_fields(db, p, order['fields']))
    elif order:
        raise StaffError(409, 'Complete la corrección pendiente / 请先完成整改')
    elif kind == 'first_complete':
        required = set(profile.missing_fields(db, p))
        if not required:
            raise StaffError(409)
    else:
        allowed = SELF_FIELDS | ({'front'} if p['id_recheck_due_ve'] else set())
        if not fields or fields - allowed:
            raise StaffError()
        required = None
    data = dict(values)
    if required is not None:
        if 'power_backup' in required:
            if data.get('power_backup') == ['other']:
                data['power_backup'] = []
            if data.get('power_backup_other'):
                data.setdefault('power_backup', [])
                fields.add('power_backup')
            fields.discard('power_backup_other')
        if fields != required:
            raise StaffError()
    cleaned = risk.normalize_identity(data.pop('identity')) if 'identity' in data else None
    digest = risk.fingerprint('identity', cleaned) if cleaned else None
    changes = normalize(p, data)
    if 'payout_account' in changes:
        if not changes['payout_account'] or confirmed is not True:
            raise StaffError()
        if p['country'] == 've':
            if kind == 'self_change' and profile.missing_fields(db, p):
                raise StaffError(409, 'Complete su ficha / 请先补齐档案')
            if not isinstance(camera, str) or not camera:
                raise StaffError()
            if not capture.lookup(db, cid=camera)['object_key']:
                raise StaffError(409)
    previous = {k: p[k] for k in changes}
    if kind == 'self_change' and changes == previous and not files:
        raise StaffError()
    return changes, previous, cleaned, digest


def submit(db, kind, cid=None):
    p = profile.own(db, False)
    data = read_payload()
    note = workflow.text(data, 'note')
    data.pop('note', None)
    confirmed = data.pop('confirmed', None)
    camera = data.pop('capture_id', None)
    photos = {k:data.pop(k+'_capture_id') for k in ('front','portrait') if k+'_capture_id' in data}
    values = data['changes'] if set(data) == {'changes'} else data
    if set(request.files) - {'resume'}:
        raise StaffError()
    if (any(not capture.valid_capture_id(v) for v in photos.values()) or
            isinstance(camera, str) and not capture.valid_capture_id(camera)):
        raise StaffError()
    files = set(request.files) | photos.keys()
    if not isinstance(values, dict) or any(len(request.files.getlist(k)) != 1 for k in request.files):
        raise StaffError()
    args = (kind, cid, values, files, confirmed, camera)
    validate_submission(db, p, *args)
    db.rollback()
    rid = uuid4().hex
    actor = g.user['id']

    def persist():
        fresh = profile.own(db)
        if any(fresh[k] != p[k] for k in ('id', 'revision', 'team_id')):
            raise StaffError(409)
        changes, previous, cleaned, digest = validate_submission(db, fresh, *args)
        hits = check_risk(db, fresh, changes, digest, kind)
        meta = versions(db, p, files | ({'identity'} if cleaned else set()))
        cipher = (
            crypto.encrypt(crypto.cipher(), p['id'], f'change:{rid}:identity', cleaned.encode())
            if cleaned
            else None
        )
        # Claim before inserting the pending request, while holding the profile lock.
        claimed = {field: capture.claim(db, fresh, ticket, field) for field, ticket in photos.items()}
        if not db.execute(
            """INSERT INTO staff_profile_change_requests
            (id,profile_id,team_id,requested_by,status,changes_json,previous_json,note,created_at,
             request_kind,correction_id,identity_ciphertext,identity_hash,previous_meta_json)
            VALUES (?,?,?,?,'pending',?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (
                rid,
                p['id'],
                p['team_id'],
                actor,
                json.dumps(changes),
                json.dumps(previous),
                risk.redact_note(note),
                datetime.utcnow(),
                kind,
                cid,
                cipher,
                digest,
                json.dumps(meta),
            ),
        ).rowcount:
            raise StaffError(409)
        if cleaned:
            attachments.audit(db, p['id'], actor, 'identity')
        if 'payout_account' in changes and p['country'] == 've':
            capture.consume(db, fresh, camera, rid)
        for field, ticket in claimed.items():
            capture.consume_attachment(db, fresh, ticket, field, rid, actor)
        if cid:
            transition(db, fresh, cid, 'open', 'submitted')
        workflow.log_hits(db, fresh, actor, hits)
        action = {
            'first_complete': 'profile_first_complete',
            'correction': 'correction_submitted',
            'self_change': 'change_requested',
        }
        workflow.log(db, fresh, fresh['stage'], action[kind], actor, '')

    attachments.upload(db, p['id'], actor, persist, request_id=rid)
    return jsonify(ok=True, id=rid, status='pending'), 201


def proposed_identity(row):
    if not row['identity_ciphertext']:
        raise StaffError(404)
    try:
        cleaned = crypto.decrypt(
            crypto.cipher(), row['profile_id'], f"change:{row['id']}:identity", row['identity_ciphertext']
        ).decode()
    except Exception:
        raise StaffError(409) from None
    if risk.fingerprint('identity', cleaned) != row['identity_hash']:
        raise StaffError(409)
    return cleaned


def approve(db, p, row, provisional=None):
    active(p)
    previous = json.loads(row['previous_json'])
    meta = json.loads(row['previous_meta_json'])
    if any(p[k] != v for k, v in previous.items()) or versions(db, p, meta) != meta:
        raise StaffError(409)
    changes = normalize(p, profile.request_values(row['changes_json']))
    if 'payout_account' in changes and p['country'] == 've':
        capture.require_active(p)
        if not row['photo_object_key'] or not changes['payout_account']:
            raise StaffError(409)
    check_risk(db, p, changes, row['identity_hash'], row['request_kind'], approve=True)
    actor = g.user['id']
    if 'full_name' in changes:
        if not db.execute(
            "UPDATE users SET full_name=? WHERE id=? AND role='staff_member'",
            (changes['full_name'], p['portal_user_id']),
        ).rowcount:
            raise StaffError(409)
    if row['identity_ciphertext']:
        cleaned = proposed_identity(row)
        if row['request_kind'] != 'first_complete' or not meta.get('identity'):
            application.save_identity(db, p['id'], cleaned, actor)
        changes['identity_hash'] = row['identity_hash']
    staged = db.execute(
        """SELECT * FROM staff_change_attachments WHERE request_id=? AND profile_id=?
        AND promoted_at IS NULL AND deleted_at IS NULL""",
        (row['id'], p['id']),
    ).fetchall()
    if {r['field'] for r in staged} != set(meta) - {'identity'}:
        raise StaffError(409)
    now = datetime.utcnow()
    for r in staged:
        db.execute(
            """UPDATE staff_attachments SET deleted_at=?,deleted_by=?
            WHERE profile_id=? AND field=? AND deleted_at IS NULL""",
            (now, actor, p['id'], r['field']),
        )
        db.execute(
            """INSERT INTO staff_attachments
            (id,profile_id,field,storage,object_key,mime,size_bytes,sha256,version,uploaded_by,uploaded_at)
            SELECT id,profile_id,field,storage,object_key,mime,size_bytes,sha256,version,uploaded_by,uploaded_at
            FROM staff_change_attachments WHERE id=?""",
            (r['id'],),
        )
        db.execute('UPDATE staff_change_attachments SET promoted_at=? WHERE id=?', (now, r['id']))
        attachments.audit(db, p['id'], actor, r['field'])
    if provisional:
        changes.update(provisional)
    elif 'front' in meta:
        changes.update(workflow.provisional_fields(None, '', now))
    profile.modify(db, p, changes)


def install(app, get_db, login_required, managed):
    @app.post('/api/staff-portal/complete-profile')
    @login_required
    def portal_complete():
        return submit(get_db(), 'first_complete')

    @app.post('/api/staff-portal/payout')
    @login_required
    def portal_payout():
        profile.own(get_db(), False)
        raise StaffError(400, 'Solicite el cambio para revisión / 请提交审核申请')

    @app.post('/api/staff-portal/change-requests')
    @login_required
    def portal_request():
        return submit(get_db(), 'self_change')

    @app.post('/api/staff-portal/corrections/<cid>/submit')
    @login_required
    def portal_correction(cid):
        return submit(get_db(), 'correction', cid)

    @app.post('/api/staff-portal/change-requests/<rid>/cancel')
    @login_required
    def portal_cancel(rid):
        db = get_db()
        p = profile.own(db)
        row = db.execute(
            "SELECT correction_id FROM staff_profile_change_requests WHERE id=? AND profile_id=? AND status='pending'",
            (rid, p['id']),
        ).fetchone()
        if (
            not row
            or not db.execute(
                """UPDATE staff_profile_change_requests SET status='canceled',reviewed_at=?
             WHERE profile_id=? AND id=? AND status='pending'""",
                (datetime.utcnow(), p['id'], rid),
            ).rowcount
        ):
            raise StaffError(409)
        if row['correction_id']:
            transition(db, p, row['correction_id'], 'submitted', 'open')
        return profile.finish(db, p, 'change_canceled')

    @app.post('/api/staff/roster/<pid>/correction')
    @login_required
    def correction_request(pid):
        db = get_db()
        p, _ = managed(db, pid, True)
        data = profile.payload()
        if workflow.integer(data, 'revision') != p['revision']:
            raise StaffError(409)
        cid = create_order(db, p, data.get('fields'), risk.redact_note(workflow.text(data, 'reason', True)))
        db.commit()
        return jsonify(ok=True, id=cid), 201

    @app.post('/api/staff/roster/<pid>/correction/cancel')
    @login_required
    def correction_cancel(pid):
        db = get_db()
        p, _ = managed(db, pid, True)
        order = open_order(db, p)
        data = profile.payload() if request.content_length else {}
        if (
            not order
            or data.get('id', order['id']) != order['id']
            or data.get('revision', p['revision']) != p['revision']
        ):
            raise StaffError(409)
        transition(db, p, order['id'], 'open', 'canceled')
        profile.modify(db, p, {})
        return profile.finish(db, p, 'correction_canceled')

    def pending(db, rid, lock=True):
        if g.user['role'] not in ('admin', 'team_admin'):
            raise StaffError(403)
        ref = db.execute('SELECT profile_id FROM staff_profile_change_requests WHERE id=?', (rid,)).fetchone()
        if not ref:
            raise StaffError(404)
        pid = ref['profile_id']
        p = managed(db, pid, True)[0] if lock else managed(db, pid)
        row = db.execute(
            "SELECT * FROM staff_profile_change_requests WHERE id=? AND team_id=? AND status='pending'",
            (rid, p['team_id']),
        ).fetchone()
        if not row:
            raise StaffError(409)
        return p, row

    @app.get('/api/staff/change-requests/<rid>/identity')
    @login_required
    def change_identity(rid):
        db = get_db()
        p, row = pending(db, rid, False)
        db.rollback()
        value = proposed_identity(row)
        profile.preview_actor(db, p["team_id"])
        fresh, latest = pending(db, rid, False)
        if fresh['id'] != p['id'] or latest['identity_ciphertext'] != row['identity_ciphertext']:
            raise StaffError(409)
        attachments.audit(db, p['id'], g.user['id'], 'identity', 'view')
        db.commit()
        return jsonify(value=value)

    @app.get('/api/staff/change-requests/<rid>/attachments/<field>')
    @login_required
    def change_attachment(rid, field):
        db = get_db()
        p, _ = pending(db, rid, False)
        row = db.execute(
            """SELECT * FROM staff_change_attachments WHERE profile_id=? AND request_id=?
            AND field=? AND deleted_at IS NULL AND promoted_at IS NULL""",
            (p['id'], rid, field),
        ).fetchone()
        if not row:
            raise StaffError(404)
        db.rollback()
        raw, mime = storage.read(row)
        profile.preview_actor(db, p["team_id"])
        fresh, _ = pending(db, rid, False)
        if fresh['id'] != p['id'] or not db.execute(
            '''SELECT 1 FROM staff_change_attachments WHERE id=? AND request_id=? AND profile_id=?
               AND field=? AND version=? AND deleted_at IS NULL AND promoted_at IS NULL''',
            (row['id'], rid, p['id'], field, row['version']),
        ).fetchone():
            raise StaffError(409)
        attachments.audit(db, p['id'], g.user['id'], field, 'view')
        db.commit()
        return attachments.binary(field, raw, mime)

    @app.post('/api/staff/change-requests/<rid>/review')
    @login_required
    def review_change(rid):
        db = get_db()
        p, row = pending(db, rid)
        data = profile.payload()
        decision = data.get('action')
        again = data.get('request_correction', False)
        temporary = data.get('provisional_id', False)
        if type(temporary) is not bool or temporary and (again or decision != 'approve'):
            raise StaffError()
        if decision not in ('approve', 'reject') or type(again) != bool or (again and decision != 'reject'):
            raise StaffError()
        note = risk.redact_note(workflow.text(data, 'note', decision == 'reject'))
        status = 'approved' if decision == 'approve' else 'rejected'
        if not db.execute(
            """UPDATE staff_profile_change_requests SET status=?,review_note=?,reviewed_by=?,reviewed_at=?
            WHERE id=? AND team_id=? AND status='pending'""",
            (status, note, g.user['id'], datetime.utcnow(), rid, p['team_id']),
        ).rowcount:
            raise StaffError(409)
        if status == 'approved':
            provisional = None
            if temporary:
                provisional = workflow.provisional_fields(g.user['id'], note, datetime.utcnow(), True)
                db.execute('UPDATE staff_profile_change_requests SET provisional_until_ve=? WHERE id=?',
                           (provisional['id_recheck_due_ve'],rid))
                workflow.log(db,p,p['stage'],'id_provisional',g.user['id'],provisional['id_recheck_note'])
            approve(db, p, row, provisional)
        if row['correction_id']:
            target = 'resolved' if status == 'approved' else ('superseded' if again else 'canceled')
            transition(db, p, row['correction_id'], 'submitted', target)
        workflow.log(db, p, p['stage'], 'change_' + status, g.user['id'], note)
        if again:
            create_order(db, p, data.get('correction_fields'), note)
        db.commit()
        return jsonify(ok=True)
