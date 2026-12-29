"""A bearer link permits one upload only. Preview and submission require the employee session."""
from datetime import datetime, timedelta
import hashlib
import secrets
from uuid import uuid4

from flask import current_app, g, jsonify, render_template, request

from core.assets import panel_assets
from auth.session import actor_lock_ids, impersonating
from database.locks import lock_users
from . import accounts, attachments, profile, rate_limit, storage
from .invitations import invitation, recruiter
from .risk import StaffError

FIELD = 'payout_photo'
TTL_SECONDS = 600
EXPIRED = 'Enlace vencido o utilizado / 链接已失效，请重新拍照'


def require_active(p, purpose=FIELD):
    if p['country'] not in (('ve',) if purpose == FIELD else ('ve','bo')) or not p['enabled'] or p['resigned_at'] or accounts.expired(p):
        raise StaffError(403)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def limit(db,key):
    if not rate_limit.consume(db,key,rate_limit.minute(),capture=True):
        raise StaffError(429)


def valid_capture_id(value):
    return isinstance(value, str) and bool(value) and value.isascii() and '\0' not in value


def lookup(db,*,token=None,cid=None):
    public = token is not None
    if not public and not valid_capture_id(cid):
        raise StaffError(410, EXPIRED)
    clause = 't.token_hash=?' if public else 't.id=?'
    row = db.execute(f"""SELECT t.*,p.country,p.enabled,p.resigned_at,p.portal_access_until
        FROM staff_capture_tokens t JOIN staff_profiles p ON p.id=t.profile_id
        JOIN users u ON u.id=t.created_by AND u.id=p.portal_user_id
        WHERE {clause} AND t.team_id=p.team_id AND p.stage='confirmed'
        AND u.role='staff_member' AND u.is_active=1 AND u.deleted_at IS NULL
        AND u.must_change_password=0""",
        (digest(token) if public else cid,)).fetchone()
    if not public and row and row['created_by']!=g.user['id']:
        raise StaffError(403)
    if not row or row['used_at'] or datetime.fromisoformat(str(row['expires_at']))<=datetime.utcnow():
        raise StaffError(410,EXPIRED)
    require_active(row, row['purpose'])
    if row['purpose'] == 'front':
        person = db.execute('SELECT * FROM staff_profiles WHERE id=?', (row['profile_id'],)).fetchone()
        allow_front(db, person)
    if public and row['object_key']:
        raise StaffError(409,EXPIRED)
    return row


def allow_front(db, person):
    order = profile.open_order(db, person)
    if person['id_recheck_due_ve'] and not order and not db.execute(
            """SELECT 1 FROM staff_profile_change_requests WHERE profile_id=? AND status='pending'
               UNION ALL SELECT 1 FROM staff_profile_corrections WHERE profile_id=? AND status='submitted'""",
            (person['id'],person['id'])).fetchone():
        return
    if not (order and 'front' in order['fields']) and 'front' not in profile.missing_fields(db, person):
        raise StaffError(403)


def claim(db,p,cid,field):
    if not isinstance(cid,str) or not cid:
        raise StaffError(400,'Tome una foto / 请实时拍照')
    row = lookup(db,cid=cid)
    if row['purpose'] != field or not row['object_key']:
        raise StaffError(409, EXPIRED)
    now = datetime.utcnow()
    if not db.execute("""UPDATE staff_capture_tokens SET used_at=? WHERE id=? AND profile_id=?
            AND team_id=? AND created_by=? AND used_at IS NULL AND expires_at>?
            AND object_key IS NOT NULL AND captured_at IS NOT NULL""",
            (now,cid,p['id'],p['team_id'],g.user['id'],now)).rowcount:
        raise StaffError(409,EXPIRED)
    return row


def consume_attachment(db,p,row,field,rid,actor):
    key = row['object_key']
    version = key.rsplit('/',1)[-1]
    storage.checked_key(dict(row,field=field,version=version))
    db.execute("""INSERT INTO staff_change_attachments
        (id,request_id,profile_id,field,storage,object_key,mime,size_bytes,sha256,version,uploaded_by,uploaded_at)
        VALUES (?,?,?,?,'oss',?,?,?,?,?,?,?)""",
        (uuid4().hex,rid,p['id'],field,key,row['mime'],row['size_bytes'],row['sha256'],version,actor,row['captured_at']))
    attachments.audit(db,p['id'],actor,field)


def consume(db,p,cid,rid):
    row = claim(db,p,cid,FIELD)
    db.execute("""UPDATE staff_profile_change_requests SET photo_object_key=?,photo_mime=?,
        photo_size_bytes=?,photo_sha256=?,photo_captured_at=? WHERE id=?""",
        (row['object_key'],row['mime'],row['size_bytes'],row['sha256'],row['captured_at'],rid))


def preview(db,row,recheck,prefix=''):
    field = FIELD if prefix else row['purpose']
    key = row[prefix+'object_key']
    if not key:
        raise StaffError(404)
    pid = row['profile_id']
    meta = {name:row[prefix+name] for name in ('object_key','mime','size_bytes','sha256')}
    db.rollback()
    raw,mime = storage.read(dict(meta,profile_id=pid,field=field,version=key.rsplit('/',1)[-1]))
    recheck()
    attachments.audit(db, pid, g.user['id'], field, 'view')
    db.commit()
    return attachments.binary(field,raw,mime)


def upload(db,row,check):
    if row['object_key']:
        raise StaffError(409,EXPIRED)
    db.rollback()
    meta,body = storage.seal(row['profile_id'],row['purpose'],*attachments.capture_photo(row['purpose']))
    key,mime,size,sha,_ = meta
    store = storage.backend()
    try:
        try:
            store.put(key,body)
        except Exception:
            raise StaffError(503,storage.UNAVAILABLE) from None
        # Revalidate under the same lock as token replacement and consumption after OSS I/O.
        actors = actor_lock_ids(g.user) if impersonating() and getattr(g, 'user', None) else ()
        lock_users(db, *actors, row['created_by'])
        check()
        now = datetime.utcnow()
        if not db.execute("""UPDATE staff_capture_tokens SET object_key=?,mime=?,size_bytes=?,sha256=?,captured_at=?
            WHERE id=? AND used_at IS NULL AND object_key IS NULL AND expires_at>?""",
            (key,mime,size,sha,now,row['id'],now)).rowcount:
            raise StaffError(409,EXPIRED)
        attachments.audit(db,row['profile_id'],row['created_by'],row['purpose'])
        db.commit()
    except Exception:
        db.rollback()
        try:
            store.delete(key)
        except Exception:
            current_app.logger.warning("Failed to clean up uncommitted verification photo")
        raise
    return jsonify(ok=True)


def install(app,get_db,login_required,own,managed,current_user):
    @app.post('/api/staff-portal/payout-capture/token')
    @login_required
    def capture_token():
        db = get_db()
        limit(db,str(g.user['id']))
        p = own(db)
        if request.content_length and request.content_length > 16384:
            raise StaffError(413)
        data = request.get_json(silent=True) if request.content_length else {}
        if not isinstance(data,dict) or data.keys()-{'purpose'}:
            raise StaffError()
        purpose = data.get('purpose', FIELD)
        if purpose not in (FIELD,'portrait','front'):
            raise StaffError()
        require_active(p,purpose)
        if purpose=='front':
            allow_front(db,p)
        if current_user(db)['must_change_password'] != 0:
            raise StaffError(403)
        now = datetime.utcnow()
        expires = now+timedelta(seconds=TTL_SECONDS)
        cid,token = uuid4().hex,secrets.token_urlsafe(32)
        db.execute('UPDATE staff_capture_tokens SET used_at=? WHERE profile_id=? AND purpose=? AND used_at IS NULL',(now,p['id'],purpose))
        db.execute("""INSERT INTO staff_capture_tokens
            (id,token_hash,profile_id,team_id,created_by,purpose,expires_at,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (cid,digest(token),p['id'],p['team_id'],g.user['id'],purpose,expires,now))
        db.commit()
        return jsonify(capture_id=cid,purpose=purpose,token=token,url='/capture/'+token,ttl_seconds=TTL_SECONDS,expires_at=expires.isoformat()+'Z')

    @app.get('/api/staff-portal/payout-capture/<cid>')
    @login_required
    def capture_status(cid):
        return jsonify(has_photo=bool(lookup(get_db(),cid=cid)['object_key']))

    @app.route('/api/staff-portal/payout-capture/<cid>/photo',methods=['GET','POST'])
    @login_required
    def capture_photo(cid):
        db = get_db()
        def check():
            current_user(db)
            return lookup(db,cid=cid)
        if request.method=='POST':
            limit(db,cid)
            return upload(db,check(),check)
        return preview(db,check(),check)

    @app.get('/capture/<token>')
    def capture_page(token):
        db = get_db()
        limit(db,token)
        row = lookup(db,token=token)
        return render_template('capture.html',capture_kind=row['purpose'],upload_url='/api/staff/capture/'+token,**panel_assets(current_app.static_folder))

    @app.post('/api/staff/capture/<token>')
    def capture_upload(token):
        db = get_db()
        limit(db,token)
        def check():
            return lookup(db,token=token)
        return upload(db,check(),check)

    @app.get('/api/staff/change-requests/<rid>/photo')
    @login_required
    def request_photo(rid):
        db = get_db()
        if g.user['role'] not in ('team_admin','admin'):
            raise StaffError(403)
        row = db.execute('SELECT * FROM staff_profile_change_requests WHERE id=?',(rid,)).fetchone()
        if not row:
            raise StaffError(404)
        def check():
            profile.preview_actor(db,row['team_id'])
            if managed(db,row['profile_id'])['team_id']!=row['team_id']:
                raise StaffError(403)
            if not db.execute('''SELECT 1 FROM staff_profile_change_requests
                    WHERE id=? AND profile_id=? AND team_id=? AND status=? AND photo_object_key=?''',
                    (rid,row['profile_id'],row['team_id'],row['status'],row['photo_object_key'])).fetchone():
                raise StaffError(409)
        if managed(db,row['profile_id'])['team_id']!=row['team_id']:
            raise StaffError(403)
        return preview(db,row,check,'photo_')


def apply_lookup(db, *, token=None, link=None, cid=None, viewer=None, purpose=None):
    if token is not None:
        clause, args = 't.token_hash=?', (digest(token),)
    else:
        if not all(isinstance(v,str) and v and v.isascii() and '\0' not in v for v in (cid,viewer)):
            raise StaffError()
        clause = 't.id=? AND t.viewer_hash=? AND t.invite_link_id=?'
        args = (cid,digest(viewer),link['id'])
    now = datetime.utcnow()
    row = db.execute(f"""SELECT t.*,l.recruiter_id FROM staff_apply_capture_tokens t
        JOIN staff_invite_links l ON t.invite_link_id=l.id WHERE {clause}
        AND l.revoked_at IS NULL AND (l.expires_at IS NULL OR l.expires_at>?)
        AND (l.max_uses=0 OR l.used_count<l.max_uses)""", (*args,now)).fetchone()
    if not row or (purpose and row['purpose'] != purpose):
        raise StaffError(403)
    recruiter(db,row['recruiter_id'])
    if row['used_at'] or datetime.fromisoformat(str(row['expires_at'])) <= now:
        raise StaffError(410,EXPIRED)
    return row


def apply_upload(db,check):
    row = check()
    db.rollback()
    if row['object_key']:
        raise StaffError(409,EXPIRED)
    field = row['purpose']
    meta, payload = storage.seal_apply_capture(row['id'],field,*attachments.capture_photo(field))
    store = storage.backend()
    try:
        try:
            store.put(meta[0],payload)
        except Exception:
            raise StaffError(503,storage.UNAVAILABLE) from None
        lock_users(db,row['recruiter_id'])
        check()
        now = datetime.utcnow()
        if not db.execute("""UPDATE staff_apply_capture_tokens SET object_key=?,mime=?,size_bytes=?,
                sha256=?,version=?,captured_at=? WHERE id=? AND used_at IS NULL AND object_key IS NULL
                AND expires_at>?""",(*meta,now,row['id'],now)).rowcount:
            raise StaffError(409,EXPIRED)
        db.commit()
    except Exception:
        db.rollback()
        try:
            store.delete(meta[0])
        except Exception:
            current_app.logger.warning('Failed to clean up uncommitted application capture')
        raise
    return jsonify(ok=True)


def install_apply(app,get_db,body):

    @app.post('/api/staff/apply/<token>/capture-token')
    def apply_ticket(token):
        db = get_db()
        limit(db,token)
        link = invitation(db,token)
        data = body()
        if set(data) != {'purpose'} or data['purpose'] not in ('portrait','front'):
            raise StaffError()
        now = datetime.utcnow()
        expires = now+timedelta(seconds=TTL_SECONDS)
        cid, mobile, viewer = uuid4().hex, secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.execute("""INSERT INTO staff_apply_capture_tokens
            (id,token_hash,viewer_hash,invite_link_id,purpose,expires_at,created_at)
            VALUES (?,?,?,?,?,?,?)""",
            (cid,digest(mobile),digest(viewer),link['id'],data['purpose'],expires,now))
        db.commit()
        return jsonify(capture_id=cid,viewer_token=viewer,purpose=data['purpose'],
                       url='/capture/apply/'+mobile,ttl_seconds=TTL_SECONDS,expires_at=expires.isoformat()+'Z')

    @app.get('/api/staff/apply/<token>/capture/<cid>')
    @app.route('/api/staff/apply/<token>/capture/<cid>/photo',methods=['GET','POST'])
    def apply_viewer(token,cid):
        db = get_db()
        def check():
            return apply_lookup(db,link=invitation(db,token),cid=cid,viewer=request.headers.get('X-Capture-Token'))
        if request.method == 'POST':
            limit(db,cid)
            return apply_upload(db,check)
        row = check()
        if not request.path.endswith('/photo'):
            return jsonify(has_photo=bool(row['object_key']))
        if not row['object_key']:
            raise StaffError(404)
        db.rollback()
        raw,mime = storage.read_apply_capture(row)
        check()
        return attachments.binary(row['purpose'],raw,mime)

    @app.get('/capture/apply/<token>')
    def apply_mobile(token):
        db = get_db()
        limit(db,token)
        row = apply_lookup(db,token=token)
        if row['object_key']:
            raise StaffError(409,EXPIRED)
        return render_template('capture.html',capture_kind=row['purpose'],
                               upload_url='/api/staff/capture/apply/'+token,**panel_assets(app.static_folder))

    @app.post('/api/staff/capture/apply/<token>')
    def apply_mobile_upload(token):
        db = get_db()
        limit(db,token)
        return apply_upload(db,lambda:apply_lookup(db,token=token))
