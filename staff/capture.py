"""A bearer link permits one upload only. Preview and submission require the employee session."""
from datetime import datetime, timedelta
import hashlib
import secrets
from uuid import uuid4

from flask import current_app, g, jsonify, render_template, request

from core.assets import panel_assets
from auth.session import actor_lock_ids, impersonating
from database.locks import lock_users
from . import accounts, attachments, rate_limit, storage
from .risk import StaffError

FIELD = 'payout_photo'
EXPIRED = 'Enlace vencido o utilizado / 链接已失效，请重新拍照'


def require_active(p):
    if p['country']!='ve' or not p['enabled'] or p['resigned_at'] or accounts.expired(p):
        raise StaffError(403)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def limit(db,key):
    if not rate_limit.consume(db,key,rate_limit.minute(),capture=True):
        raise StaffError(429)


def lookup(db,*,token=None,cid=None):
    public = token is not None
    clause = 't.token_hash=?' if public else 't.id=?'
    row = db.execute(f"""SELECT t.*,p.country,p.enabled,p.resigned_at,p.portal_access_until
        FROM staff_capture_tokens t JOIN staff_profiles p ON p.id=t.profile_id
        JOIN users u ON u.id=t.created_by AND u.id=p.portal_user_id
        WHERE {clause} AND t.team_id=p.team_id AND p.stage='confirmed'
        AND u.role='staff_member' AND u.is_active=1 AND u.deleted_at IS NULL
        AND u.must_change_password=0 AND t.purpose='payout_photo'""",
        (digest(token) if public else cid,)).fetchone()
    if not public and row and row['created_by']!=g.user['id']:
        raise StaffError(403)
    if not row or row['used_at'] or datetime.fromisoformat(str(row['expires_at']))<=datetime.utcnow():
        raise StaffError(410,EXPIRED)
    require_active(row)
    if public and row['object_key']:
        raise StaffError(409,EXPIRED)
    return row


def consume(db,p,cid,rid):
    if not isinstance(cid,str) or not cid:
        raise StaffError(400,'Tome una foto / 请实时拍照')
    row = lookup(db,cid=cid)
    now = datetime.utcnow()
    if not db.execute("""UPDATE staff_capture_tokens SET used_at=? WHERE id=? AND profile_id=?
            AND team_id=? AND created_by=? AND used_at IS NULL AND expires_at>?
            AND object_key IS NOT NULL AND captured_at IS NOT NULL""",
            (now,cid,p['id'],p['team_id'],g.user['id'],now)).rowcount:
        raise StaffError(409,EXPIRED)
    db.execute("""UPDATE staff_profile_change_requests SET photo_object_key=?,photo_mime=?,
        photo_size_bytes=?,photo_sha256=?,photo_captured_at=? WHERE id=?""",
        (row['object_key'],row['mime'],row['size_bytes'],row['sha256'],row['captured_at'],rid))


def preview(db,row,recheck,prefix=''):
    key = row[prefix+'object_key']
    if not key:
        raise StaffError(404)
    pid = row['profile_id']
    meta = {name:row[prefix+name] for name in ('object_key','mime','size_bytes','sha256')}
    db.rollback()
    raw,mime = storage.read(dict(meta,profile_id=pid,field=FIELD,version=key.rsplit('/',1)[-1]))
    recheck()
    db.execute("""INSERT INTO staff_document_log(profile_id,actor,operation,field,occurred_at)
        VALUES (?,?,'view',?,?)""",(pid,g.user['id'],FIELD,datetime.utcnow()))
    db.commit()
    return attachments.binary(FIELD,raw,mime)


def upload(db,row,check):
    if row['object_key']:
        raise StaffError(409,EXPIRED)
    db.rollback()
    meta,body = storage.seal(row['profile_id'],FIELD,*attachments.payout_photo())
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
        attachments.audit(db,row['profile_id'],row['created_by'],FIELD)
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
        require_active(p)
        if current_user(db)['must_change_password'] != 0:
            raise StaffError(403)
        now = datetime.utcnow()
        expires = now+timedelta(minutes=10)
        cid,token = uuid4().hex,secrets.token_urlsafe(32)
        db.execute('UPDATE staff_capture_tokens SET used_at=? WHERE profile_id=? AND used_at IS NULL',(now,p['id']))
        db.execute("""INSERT INTO staff_capture_tokens
            (id,token_hash,profile_id,team_id,created_by,purpose,expires_at,created_at)
            VALUES (?,?,?,?,?,'payout_photo',?,?)""",
            (cid,digest(token),p['id'],p['team_id'],g.user['id'],expires,now))
        db.commit()
        return jsonify(capture_id=cid,token=token,url='/capture/'+token,expires_at=expires.isoformat()+'Z')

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
        lookup(db,token=token)
        return render_template('capture.html',**panel_assets(current_app.static_folder))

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
            if managed(db,row['profile_id'],True)[0]['team_id']!=row['team_id']:
                raise StaffError(403)
        if managed(db,row['profile_id'])['team_id']!=row['team_id']:
            raise StaffError(403)
        return preview(db,row,check,'photo_')
