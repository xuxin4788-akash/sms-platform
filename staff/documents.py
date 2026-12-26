"""On-demand identity documents. No plaintext values or filenames in the directory or audit."""
import re
from datetime import datetime
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from auth.session import actor_lock_ids, verify_actor
from database.locks import lock_users
from .directory import teams
from .profile import identity_taken
from . import crypto, risk
from flask import g, jsonify, request

PHOTOS = {'portrait', 'front', 'back'}


def install(app, get_db, login_required, permissions):
    @app.post('/api/staff/<profile>/documents')
    @login_required
    def staff_documents(profile):
        uid = g.user['id']
        if g.user['role'] not in ('admin','team_admin'):
            return jsonify(error='Acceso denegado'),403
        if (request.headers.get('X-Work-User') != str(uid)
                or request.headers.get('Sec-Fetch-Site','same-origin') != 'same-origin'):
            return jsonify(error='Acceso denegado / 无权操作'),403
        try:
            cipher = crypto.cipher()
        except ValueError:
            return jsonify(error='Configure la clave de documentos / 请配置独立证件密钥'),503
        db = get_db()
        action = request.form.get('action')
        field = request.form.get('field')
        invalid = jsonify(error='Datos no válidos / 请检查证件资料'),400
        if not re.fullmatch('[a-f0-9]{32}',profile) or action not in ('summary','view','save'):
            return invalid
        if action=='view' and field not in PHOTOS | {'identity'}:
            return invalid
        changes = {}
        if action=='save':
            if (set(request.form)-{'identity','version','revision','action'} or set(request.files)-PHOTOS
                    or any(len(request.files.getlist(k))!=1 for k in request.files)):
                return invalid
            number = request.form.get('identity','')
            if number:
                number = risk.normalize_identity(number)
                changes['identity'] = number.encode()
            try:
                for key, upload in request.files.items():
                    from .photos import normalize
                    changes[key] = normalize(upload)
            except ImportError:
                return jsonify(error='Servicio de imágenes no disponible / 图片服务不可用'),503
            except ValueError:
                return jsonify(error='Imagen no válida (4 MB, 16 MP) / 图片无效或超过 4 MB、1600 万像素'),400
            if not changes:
                return invalid

        if action=='save':
            lock_users(db, *actor_lock_ids(g.user))
        actor = verify_actor(db,g.user)
        if not actor or (actor['role']=='team_admin' and not teams(db,actor,permissions)):
            return jsonify(error='Acceso denegado'),403
        suffix = ' FOR UPDATE' if action == 'save' and db.db_type=='postgres' else ''
        person = db.execute('SELECT * FROM staff_profiles WHERE id=?'+suffix,(profile,)).fetchone()
        if actor['role']=='team_admin' and (not person or person['team_id']!=uid or person['stage']!='confirmed'):
            return jsonify(error='Acceso denegado'),403
        if not person:
            return jsonify(error='Registro no disponible'),404
        # Never create a second copy outside OSS retention via legacy photo edits.
        managed = bool(db.execute('SELECT 1 FROM staff_attachments WHERE profile_id=? LIMIT 1',
                                  (profile,)).fetchone()) if action!='view' else False
        if managed and PHOTOS.intersection(changes):
            return jsonify(error='Adjuntos de postulación / 入职附件由招聘流程管理'),409
        if actor['role']=='team_admin' and PHOTOS.intersection(changes):
            return jsonify(error='Acceso denegado'),403
        # Read the selected ciphertext and version in one statement snapshot.
        selected = field if action == 'view' else 'identity'
        rows = db.execute('''SELECT field,version,CASE WHEN field=? THEN ciphertext END AS payload
                             FROM staff_documents WHERE profile_id=? ORDER BY field''',
                          (selected,profile)).fetchall()
        version = '.'.join(r['version'] for r in rows)
        if action=='save' and (version != request.form.get('version') or
                (actor['role']=='team_admin' or 'revision' in request.form)
                and str(person['revision'])!=request.form.get('revision')):
            return jsonify(error='Vuelva a abrir la ficha / 资料已更新，请重新打开'),409

        def decrypt(key):
            if key == selected:
                value = next(r['payload'] for r in rows if r['field'] == key)
                return crypto.decrypt(cipher,profile,key,value)
            row = db.execute('SELECT ciphertext FROM staff_documents WHERE profile_id=? AND field=?',
                             (profile,key)).fetchone()
            return crypto.decrypt(cipher,profile,key,row['ciphertext'])

        def log(key):
            db.execute("""INSERT INTO staff_document_log(profile_id,actor,operation,field,occurred_at)
                          VALUES (?,?,?,?,?)""",(profile,uid,action,key,datetime.utcnow()))

        fields = [r['field'] for r in rows]
        try:
            if action=='summary':
                masked = None
                if 'identity' in fields:
                    masked = '••••'+decrypt('identity').decode()[-2:]
                result = dict(revision=person['revision'],fields=fields,version=version,masked=masked,managed_photos=managed)
            elif action=='view':
                if field not in fields:
                    return jsonify(error='Sin datos / 未上传'),404
                value = decrypt(field)
                log(field)
                if field!='identity':
                    from .attachments import binary
                    db.commit()
                    return binary(field,value,'image/jpeg')
                result = dict(value=value.decode())
            else:
                if fields:
                    # Fail closed if an operator has accidentally replaced the key.
                    decrypt(fields[0])
                if 'identity' in changes:
                    risk.risk_lock(db, True)
                    risk.check_profile(db,person)
                    digest = risk.fingerprint('identity',number)
                    if identity_taken(db,profile,digest):
                        raise risk.BlockedApplicant()
                    risk.check(db,person['phone_hash'],digest,person['country'],person['contact_phone'])
                    if not db.execute('''UPDATE staff_profiles SET identity_hash=?,revision=revision+1,
                        updated_at=? WHERE id=? AND revision=?''',
                        (digest,datetime.utcnow(),profile,person['revision'])).rowcount:
                        raise risk.StaffError(409)
                for key, value in changes.items():
                    data = crypto.encrypt(cipher,profile,key,value)
                    db.execute("""INSERT INTO staff_documents(profile_id,field,ciphertext,version)
                        VALUES (?,?,?,?) ON CONFLICT(profile_id,field) DO UPDATE
                        SET ciphertext=excluded.ciphertext,version=excluded.version""",
                        (profile,key,data,uuid4().hex))
                    log(key)
                result = dict(ok=True)
        except (InvalidTag,ValueError):
            db.rollback()
            return jsonify(error='Revise la clave de documentos / 请检查证件密钥或数据完整性'),503
        db.commit()
        return jsonify(result)
