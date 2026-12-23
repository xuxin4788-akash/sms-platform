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
        value = re.sub(r'[ ./-]', '', value)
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


def check(db, phone, identity):
    risk_lock(db)
    if db.execute("""SELECT 1 FROM staff_blacklist WHERE lifted_at IS NULL
                      AND (phone_hash=? OR identity_hash=?) LIMIT 1""",(phone,identity)).fetchone():
        raise BlockedApplicant()
