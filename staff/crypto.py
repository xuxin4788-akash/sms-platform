"""Shared document format and streaming validation of restored ciphertext."""
import base64
from io import BytesIO
import os
import re
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def cipher():
    raw = os.getenv('STAFF_DOCUMENT_KEY', '')
    if not re.fullmatch('[a-fA-F0-9]{64}', raw) or raw.lower() == os.getenv('EXTENSION_KEY', '').lower():
        raise ValueError('Independent document key required')
    return AESGCM(bytes.fromhex(raw))


def encrypt(key, profile, field, value):
    nonce = os.urandom(12)
    data = key.encrypt(nonce, value, f'staff:{profile}:{field}'.encode())
    return base64.b64encode(nonce + data).decode()


def decrypt(key, profile, field, value):
    data = base64.b64decode(value, validate=True)
    return key.decrypt(data[:12], data[12:], f'staff:{profile}:{field}'.encode())


def verify_stream(lines, expected):
    key = cipher()
    count = 0
    for line in lines:
        profile, field, ciphertext = line.rstrip('\n').split('\t')
        data = decrypt(key, profile, field, ciphertext)
        if field == 'identity':
            if not re.fullmatch(rb'[A-Za-z0-9][A-Za-z0-9 ./-]{3,47}', data):
                raise ValueError
        elif field in ('portrait', 'front', 'back'):
            from PIL import Image
            with Image.open(BytesIO(data), formats=['JPEG']) as image:
                image.load()
        else:
            raise ValueError
        count += 1
    if count != expected:
        raise ValueError


if __name__ == '__main__':
    try:
        verify_stream(sys.stdin, int(sys.argv[1]))
    except Exception:
        sys.exit('证件恢复核查失败，请检查密钥及备份完整性')
