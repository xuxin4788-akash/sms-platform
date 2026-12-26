"""Multipart intake and binary previews. Authenticate the whole object before streaming."""
from auth.session import verify_actor
from datetime import datetime
from io import BytesIO
import json
from uuid import uuid4

import business_policy
from flask import current_app, g, jsonify, request, send_file

from . import application, crypto, risk, storage, workflow
from .directory import teams
from .risk import StaffError

FIELDS = ('front','portrait','resume')


def form_data(*,completion=False):
    if request.mimetype!='multipart/form-data':
        raise StaffError()
    if request.content_length is None or request.content_length>12*1024*1024:
        raise StaffError(413)
    form = request.form
    if any(len(form.getlist(k))!=1 for k in form if k!='power_backup'):
        raise StaffError()
    if completion:
        values = form.to_dict()
        if 'power_backup' in form:
            values['power_backup'] = form.getlist('power_backup')
        return values
    if set(form)=={'application'}:
        try:
            data = json.loads(form['application'])
        except (ValueError,RecursionError):
            raise StaffError() from None
        if not isinstance(data,dict):
            raise StaffError()
        return data
    data = form.to_dict()
    data['power_backup'] = form.getlist('power_backup')
    for k in (*application.QUESTIONS,'age','recruiter_id'):
        if k in data:
            if not data[k].isascii() or not data[k].isdigit() or len(data[k])>10:
                raise StaffError()
            data[k] = int(data[k])
    return data


def normalize(field,upload):
    from .photos import normalize as image
    limit = storage.LIMIT//2 if field=='resume' else storage.LIMIT
    data = upload.read(limit+1)
    if not data or len(data)>limit:
        raise StaffError()
    if field=='resume' and data.startswith(b'%PDF-'):
        if b'%%EOF' not in data[-1024:]:
            raise StaffError()
        return 'application/pdf',data
    try:
        data = image(BytesIO(data),edge=1600,quality=82)
    except ValueError:
        raise StaffError() from None
    if len(data)>limit:
        raise StaffError()
    return 'image/jpeg',data


def submit(db,data,owner,actor,revalidate,link=None):
    if link:
        data = dict(data, country=link['country'])
    parsed = application.validate(data)
    if not link:
        risk.check(db,parsed['phone_hash'],parsed['identity_hash'],parsed['country'],parsed['contact_phone'])
    workflow.text(data,'notes')
    workflow.text(data,'source',size=100)
    db.rollback()  # No user, risk or invitation locks during image decoding or remote I/O.
    if set(request.files)!=set(FIELDS) or any(len(request.files.getlist(k))!=1 for k in FIELDS):
        raise StaffError()
    pid = uuid4().hex

    def create():
        revalidate()
        workflow.create(db,data,owner,actor,link,pid=pid)

    return upload(db,pid,actor,create)


def audit(db,pid,actor,field,operation='save'):
    db.execute("""INSERT INTO staff_document_log(profile_id,actor,operation,field,occurred_at)
                  VALUES (?,?,?,?,?)""",(pid,actor,operation,field,datetime.utcnow()))


def upload(db,pid,actor,persist,*,request_id=None):
    """Caller checks the exact file set. Revalidate and commit only after private uploads."""
    store = storage.backend() if request.files else None
    files = {k:normalize(k,request.files[k]) for k in request.files}
    uploaded = {}
    try:
        for field,(mime,raw) in files.items():
            try:
                meta,payload = storage.seal(pid,field,mime,raw)
                uploaded[field] = meta  # PUT may succeed even if its response times out.
                store.put(meta[0],payload)
            except Exception:
                raise StaffError(503,storage.UNAVAILABLE) from None
        persist()
        for field,meta in uploaded.items():
            if actor is not None:
                audit(db,pid,actor,field)
            if request_id:
                db.execute("""INSERT INTO staff_change_attachments
                    (id,request_id,profile_id,field,storage,object_key,mime,size_bytes,sha256,version,uploaded_by,uploaded_at)
                    VALUES (?,?,?,?,'oss',?,?,?,?,?,?,?)""",(uuid4().hex,request_id,pid,field,*meta,actor,datetime.utcnow()))
                continue
            db.execute("""INSERT INTO staff_attachments
                (id,profile_id,field,storage,object_key,mime,size_bytes,sha256,version,uploaded_by,uploaded_at)
                VALUES (?,?,?,'oss',?,?,?,?,?,?,?)""",(uuid4().hex,pid,field,*meta,actor,datetime.utcnow()))
        db.commit()
    except Exception:
        try:
            db.rollback()
        finally:
            for meta in uploaded.values():
                try:
                    store.delete(meta[0])
                except Exception:
                    current_app.logger.error('Staff upload compensation failed, version %s',meta[-1])
        raise
    return pid


def allowed(db,user,p,permissions):
    role,uid,stage = user['role'],user['id'],p['stage']
    if role=='staff_member':
        from .accounts import eligible
        return {'portrait'} if p['portal_user_id']==uid and eligible(db,uid) else set()
    basic = {'portrait','resume'}
    sensitive = {'front','identity'}
    if role=='admin':
        return basic | sensitive | {'back'}
    team = uid if role=='team_admin' else user['team_creator_id']
    if role=='team_admin' and stage=='confirmed':
        return basic | sensitive | {'back'} if p['team_id'] in {t['id'] for t in teams(db,user,permissions)} else set()
    if not business_policy.onboarding_enabled(db,team):
        return set()
    if role=='hr_recruiter' and p['recruiter_id']==uid and stage not in ('lead_review','final_review'):
        return basic | sensitive if stage=='hr_review' else basic
    if role=='trainer' and stage in ('training_review','in_training') and db.execute(
            'SELECT id FROM users WHERE id=? AND team_creator_id=?',
            (p['recruiter_id'],user['team_creator_id'])).fetchone():
        return basic | sensitive
    if role=='team_admin' and stage in ('hr_review','training_review','in_training','lead_review','final_review','rejected'):
        if p['team_id']==team or (p['team_id'] is None and db.execute(
                'SELECT id FROM users WHERE id=? AND team_creator_id=?',(p['recruiter_id'],team)).fetchone()):
            return basic | sensitive | {'back'}
    return set()


def binary(field,data,mime):
    suffix = 'pdf' if mime=='application/pdf' else 'jpg'
    response = send_file(BytesIO(data),mimetype=mime,download_name=f'{field}.{suffix}',
                         conditional=False,etag=False)
    response.headers['Content-Disposition'] = f'inline; filename="{field}.{suffix}"'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store, private'
    return response


def install(app,get_db,login_required,permissions):
    @app.get('/api/staff/<pid>/attachments/<field>')
    @login_required
    def staff_attachment(pid,field):
        if field not in (*FIELDS,'identity','back'):
            raise StaffError(403)
        db,user = get_db(),g.user
        p = workflow.profile(db,pid)

        def audit(operation):
            db.execute("""INSERT INTO staff_document_log(profile_id,actor,operation,field,occurred_at)
                VALUES (?,?,?,?,?)""",(pid,user['id'],operation,field,datetime.utcnow()))
            db.commit()

        def authorize(person):
            if field not in allowed(db,user,person,permissions):
                audit('denied')
                raise StaffError(403)

        authorize(p)
        row = db.execute("""SELECT * FROM staff_attachments WHERE profile_id=? AND field=?
                            AND deleted_at IS NULL""",(pid,field)).fetchone()
        if row:
            db.rollback()
            try:
                raw,mime = storage.read(row)
            except StaffError:
                audit('unavailable')
                raise
            # Access may have changed while fetching a private object.
            fresh = verify_actor(db,user)
            if not fresh:
                audit('denied')
                raise StaffError(403)
            user = dict(fresh)
            authorize(workflow.profile(db,pid))
        else:
            legacy = db.execute('SELECT ciphertext FROM staff_documents WHERE profile_id=? AND field=?',
                                (pid,field)).fetchone()
            if not legacy:
                audit('missing')
                raise StaffError(404)
            try:
                raw = crypto.decrypt(crypto.cipher(),pid,field,legacy['ciphertext'])
                mime = 'image/jpeg'
            except Exception:
                audit('unavailable')
                raise StaffError(503,storage.UNAVAILABLE) from None
        audit('view')
        if field=='identity':
            return jsonify(value=raw.decode())
        return binary(field,raw,mime)


def payout_photo():
    limit = 2 * 1024 * 1024
    if (request.mimetype!='multipart/form-data' or not request.content_length
            or request.content_length>limit+65536 or set(request.files)!={'photo'}
            or len(request.files.getlist('photo'))!=1 or request.form):
        raise StaffError()
    raw = request.files['photo'].read(limit+1)
    if len(raw)>limit or not raw.startswith((b'\xff\xd8\xff',b'\x89PNG\r\n\x1a\n')):
        raise StaffError()
    mime,clean = normalize('payout_photo',BytesIO(raw))
    if len(clean)>limit:
        raise StaffError()
    return mime,clean
