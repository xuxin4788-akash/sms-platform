"""On-demand identity documents. No plaintext values or filenames in the directory or audit."""
import base64
import io
import os
import re
from datetime import datetime
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from flask import g, jsonify, request
from PIL import Image, ImageOps

PHOTOS = {'portrait', 'front', 'back'}
LIMIT = 4 * 1024 * 1024


def photo(upload):
    raw = upload.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError
    with Image.open(io.BytesIO(raw), formats=['JPEG', 'PNG', 'WEBP']) as image:
        if image.width * image.height > 16_000_000 or getattr(image, 'is_animated', False):
            raise ValueError
        image.draft('RGB', (2000, 2000))
        image.thumbnail((2000, 2000))
        clean = ImageOps.exif_transpose(image).convert('RGB')
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, format='JPEG', quality=90)
        return out.getvalue()


def install(app, get_db, admin_required, lock):
    @app.post('/api/staff/<profile>/documents')
    @admin_required
    def staff_documents(profile):
        uid = g.user['id']
        if (request.headers.get('X-Work-User') != str(uid)
                or request.headers.get('Sec-Fetch-Site','same-origin') != 'same-origin'):
            return jsonify(error='Acceso denegado / 无权操作'),403
        raw = os.environ.get('STAFF_DOCUMENT_KEY','')
        if not re.fullmatch('[a-fA-F0-9]{64}',raw) or raw.lower()==os.getenv('EXTENSION_KEY','').lower():
            return jsonify(error='Configure la clave de documentos / 请配置独立证件密钥'),503
        cipher = AESGCM(bytes.fromhex(raw))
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
            if (set(request.form)-{'identity','version','action'} or set(request.files)-PHOTOS
                    or any(len(request.files.getlist(k))!=1 for k in request.files)):
                return invalid
            number = request.form.get('identity','').strip()
            if number:
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ./-]{3,47}',number):
                    return invalid
                changes['identity'] = number.encode()
            try:
                for key, upload in request.files.items():
                    changes[key] = photo(upload)
            except (ValueError,OSError,SyntaxError,Image.DecompressionBombError,OverflowError):
                return jsonify(error='Imagen no válida (4 MB, 16 MP) / 图片无效或超过 4 MB、1600 万像素'),400
            if not changes:
                return invalid

        lock(db, uid)
        if not db.execute("""SELECT 1 FROM users WHERE id=? AND role='admin' AND is_active=1
                AND deleted_at IS NULL AND session_token=?""",(uid,g.user['session_token'])).fetchone():
            return jsonify(error='Acceso denegado'),403
        suffix = ' FOR UPDATE' if db.db_type=='postgres' else ''
        if not db.execute('SELECT id FROM staff_profiles WHERE id=?'+suffix,(profile,)).fetchone():
            return jsonify(error='Registro no disponible'),404
        rows = db.execute('SELECT field,version FROM staff_documents WHERE profile_id=? ORDER BY field',
                          (profile,)).fetchall()
        version = '.'.join(r['version'] for r in rows)
        if action=='save' and version != request.form.get('version'):
            return jsonify(error='Vuelva a abrir la ficha / 资料已更新，请重新打开'),409

        def aad(key):
            return f'staff:{profile}:{key}'.encode()

        def decrypt(key):
            row = db.execute('SELECT ciphertext FROM staff_documents WHERE profile_id=? AND field=?',
                             (profile,key)).fetchone()
            data = base64.b64decode(row['ciphertext'])
            return cipher.decrypt(data[:12],data[12:],aad(key))

        def log(key):
            db.execute("""INSERT INTO staff_document_log(profile_id,actor,operation,field,occurred_at)
                          VALUES (?,?,?,?,?)""",(profile,uid,action,key,datetime.utcnow()))

        fields = [r['field'] for r in rows]
        try:
            if action=='summary':
                masked = None
                if 'identity' in fields:
                    masked = '••••'+decrypt('identity').decode()[-2:]
                result = dict(fields=fields,version=version,masked=masked)
            elif action=='view':
                if field not in fields:
                    return jsonify(error='Sin datos / 未上传'),404
                value = decrypt(field)
                log(field)
                result = dict(value=value.decode() if field=='identity' else base64.b64encode(value).decode())
            else:
                if fields:
                    # Fail closed if an operator has accidentally replaced the key.
                    decrypt(fields[0])
                for key, value in changes.items():
                    nonce = os.urandom(12)
                    data = base64.b64encode(nonce+cipher.encrypt(nonce,value,aad(key))).decode()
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
