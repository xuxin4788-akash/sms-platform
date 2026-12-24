"""Shared fixed-minute counters for public intake and recruiter password changes."""
import hashlib
import time

from flask import request


def minute():
    return int(time.time())//60


def consume(db, value_key, window, *, password=False, portal=False, capture=False):
    # Bounded fixed buckets across processes, separate address and token domains.
    # Production ingress overwrites X-Real-IP. Never trust X-Forwarded-For.
    ip = request.headers.get('X-Real-IP') or request.remote_addr or ''
    # Two independent 16-bit buckets per operation, always locked IP first.
    base, ip_limit, key_limit = (131072, 30, 5) if password else (0, 60, 20)
    if portal:
        base, ip_limit, key_limit = 262144, 30, 5
    if capture:
        base, ip_limit, key_limit = 393216, 60, 20
    permitted = True
    for offset,value,limit in [(base,ip,ip_limit),(base+65536,value_key,key_limit)]:
        bucket = offset + int.from_bytes(hashlib.sha256(value.encode()).digest()[:2],'big')
        row = db.execute("""INSERT INTO staff_apply_rate(bucket,window_id,hits) VALUES (?,?,1)
            ON CONFLICT(bucket) DO UPDATE SET window_id=excluded.window_id,
            hits=CASE WHEN staff_apply_rate.window_id=excluded.window_id THEN staff_apply_rate.hits+1 ELSE 1 END
            RETURNING hits""",(bucket,window)).fetchone()
        permitted &= row['hits']<=limit
    db.commit()  # Count denied requests even if later validation rolls back.
    return permitted
