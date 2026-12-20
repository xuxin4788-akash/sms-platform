"""Legacy digests are accepted only for verification, never for new writes."""
from concurrent.futures import ThreadPoolExecutor
import os
import hashlib
import hmac
import re

from werkzeug.security import check_password_hash, generate_password_hash


MAX_PASSWORD_LENGTH = 256
# One bounded pool per worker process. Only plain strings enter the workers.
_pool = ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2))


def hash_batch(passwords):
    return list(_pool.map(hash_password, passwords))


def hash_password(password):
    return generate_password_hash(password, method='scrypt')


def verify_and_upgrade(stored_hash, plain_password):
    """Return (authenticated, optional replacement for a successful legacy login)."""
    if not isinstance(stored_hash, str) or not isinstance(plain_password, str):
        return False, None
    if re.fullmatch(r'[a-fA-F0-9]{64}', stored_hash):
        digest = hashlib.sha256(plain_password.encode()).hexdigest()
        if hmac.compare_digest(stored_hash.lower(), digest):
            return True, hash_password(plain_password)
        return False, None
    if not stored_hash.startswith(('scrypt:', 'pbkdf2:')):
        return False, None
    try:
        return check_password_hash(stored_hash, plain_password), None
    except (ValueError, TypeError, OverflowError):
        return False, None
