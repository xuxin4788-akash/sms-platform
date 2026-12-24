"""Keyed equality search. Never return fingerprints or decrypted documents."""
import hashlib
import hmac
import os
import re
import unicodedata

from cryptography.exceptions import InvalidTag
from . import crypto


class StaffError(Exception):
    def __init__(self, status=400, message='Solicitud no válida / 请求无效'):
        self.status, self.message = status, message


class BlockedApplicant(StaffError):
    def __init__(self):
        super().__init__(409,'No es posible procesar esta solicitud / 当前无法受理此申请')


class InvalidIdentity(StaffError):
    def __init__(self):
        super().__init__(400, 'Documento inválido: use 4 a 48 letras o dígitos / 身份证号需为 4-48 位字母或数字')


def normalize_identity(value):
    if not isinstance(value, str) or len(value) > 64:
        raise InvalidIdentity()
    cleaned = re.sub(r'[\s.,-]', '', unicodedata.normalize('NFKC', value))
    if not re.fullmatch(r'[A-Za-z0-9]{4,48}', cleaned):
        raise InvalidIdentity()
    return cleaned


def fingerprint(kind, value, *, legacy=False):
    if not isinstance(value, str) or len(value)>64:
        raise StaffError()
    value = unicodedata.normalize('NFKC',value).strip().upper()
    if kind == 'phone':
        value = re.sub(r'[ ().-]', '', value)
        # Legacy rosters include local extensions. Keep the same normalization
        # and keyed lookup as intake, but leave ordinary intake validation strict.
        if not legacy and not re.fullmatch(r'\+?[0-9]{7,15}',value):
            raise StaffError()
        value = value.lstrip('+')
    else:
        value = re.sub(r'[\s.,/-]', '', value)
        if not re.fullmatch('[A-Z0-9]{4,48}', value):
            raise StaffError()
    try:
        crypto.cipher()
        key = bytes.fromhex(os.environ['STAFF_DOCUMENT_KEY'])
    except ValueError:
        raise StaffError(503) from None
    domain = hmac.digest(key, ('staff:v2:'+kind).encode(), 'sha256')
    return hmac.new(domain,value.encode(),hashlib.sha256).hexdigest()


def hashes(db, profile):
    phone, identity = profile['phone_hash'],profile['identity_hash']
    if not identity:
        old = db.execute("SELECT ciphertext FROM staff_documents WHERE profile_id=? AND field='identity'",
                         (profile['id'],)).fetchone()
        if old:
            try:
                value = crypto.decrypt(crypto.cipher(),profile['id'],'identity',old['ciphertext'])
                identity = fingerprint('identity',value.decode())
            except (ValueError,InvalidTag):
                raise StaffError(503) from None
    return phone,identity


def risk_lock(db, write=False):
    # Serialize a blacklist mutation against checks even when no matching
    # row exists yet. SQLite callers already hold BEGIN IMMEDIATE.
    if db.db_type == 'postgres':
        mode = '' if write else '_shared'
        db.execute(f"SELECT pg_advisory_xact_lock{mode}(hashtext('staff_blacklist_v2'))").fetchone()


class InvalidMobile(StaffError):
    def __init__(self):
        super().__init__(400, 'Celular VE no válido: use 412, 414, 416, 422, 424 o 426 y 7 dígitos no todos iguales / '
                         '委内手机号须为上述号段加 7 位不全相同的数字')


def normalize_phone(country, value):
    if country != 've':
        return value
    if not isinstance(value, str) or len(value) > 64:
        raise InvalidMobile()
    raw = unicodedata.normalize('NFKC', value)
    if not re.fullmatch(r'[0-9+ ().-]+', raw):
        raise InvalidMobile()
    digits = re.sub(r'[ ().-]', '', raw).removeprefix('+').removeprefix('00')
    if len(digits) >= 12:
        digits = digits.removeprefix('58')
    if len(digits) == 11:
        digits = digits.removeprefix('0')
    if not re.fullmatch(r'4(?:12|14|16|22|24|26)[0-9]{7}', digits) or len(set(digits[-7:])) == 1:
        raise InvalidMobile()
    return '+58' + digits


def phone_hashes(country, value, stored):
    """Keep the exact fingerprint even for legacy extensions or invalid old numbers."""
    keys = {stored} if stored else set()
    if country == 've' and value:
        try:
            local = normalize_phone(country, value)[3:]
        except InvalidMobile:
            return keys
        keys.update(fingerprint('phone', prefix + local) for prefix in ('58', '0', ''))
    return keys


def matches(db, phone_hashes, identity_hash):
    phones = tuple(phone_hashes)
    marks = ','.join('?' for _ in phones) or 'NULL'
    rows = db.execute(f"""SELECT id,phone_hash,identity_hash,reason FROM staff_blacklist
        WHERE lifted_at IS NULL AND (phone_hash IN ({marks}) OR identity_hash=?)
        ORDER BY created_at DESC,id DESC""", (*phones, identity_hash)).fetchall()
    return [dict(id=r['id'], reason=r['reason'], field=field) for r in rows
            for field, hit in (('phone', r['phone_hash'] in phones),
                               ('identity', identity_hash and r['identity_hash'] == identity_hash)) if hit]


def redact_note(note):
    # Never echo phone numbers, email addresses or document-like tokens in review notes.
    reason = unicodedata.normalize('NFKC', note)
    reason = re.sub(r'\S+@\S+|(?:\+?\d[ .()-]*){4,}|\b(?=[a-zA-Z0-9]*\d)[a-zA-Z0-9]{4,}\b',
                    '***', reason)
    return reason.strip()


def alert(hits):
    if not hits:
        return None
    reason = redact_note(hits[0]['reason'])
    return dict(fields=sorted({h['field'] for h in hits}), reason=reason)


def alerts(db, rows):
    """Index active hits once for a scoped list. Never serialize profile keys or blacklist IDs."""
    if not rows:
        return {}
    index = {}
    for n, row in enumerate(db.execute("""SELECT phone_hash,identity_hash,reason FROM staff_blacklist
            WHERE lifted_at IS NULL ORDER BY created_at DESC,id DESC""").fetchall()):
        for field in ('phone','identity'):
            key = row[field+'_hash']
            if key:
                index[(field,key)] = (n, dict(field=field, reason=row['reason']))
    has_phones = any(field == 'phone' for field,_ in index)
    result = {}
    for p in rows:
        keys = [('identity',p['identity_hash'])]
        if has_phones:
            phones = phone_hashes(p['country'], p['contact_phone'], p['phone_hash'])
            keys.extend(('phone',key) for key in phones)
        hits = sorted((index[k] for k in keys if k in index), key=lambda pair: pair[0])
        result[p['id']] = alert([hit for _,hit in hits])
    return result


def inspect_hits(db, country, value, phone, identity):
    risk_lock(db)
    return matches(db, phone_hashes(country, value, phone), identity)


def check(db, phone, identity, country=None, value=None):
    if inspect_hits(db, country, value, phone, identity):
        raise BlockedApplicant()


def check_profile(db, profile):
    check(db, *hashes(db, profile), profile['country'], profile['contact_phone'])
