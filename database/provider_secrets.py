"""Authenticated provider fields. No automatic backfill or plaintext fallback on errors."""
import base64
import os
import re
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = 'enc:v1:'
FIELDS = {
    'sms_api_configs': ('api_pwd',),
    'voice_configs': ('voice_accesskey', 'voice_token'),
    'email_config': ('password', 'smtp_password', 'imap_password'),
}


class SecretError(ValueError):
    pass


def cipher():
    raw = os.getenv('PROVIDER_SECRET_KEY', '')
    if not re.fullmatch('[a-fA-F0-9]{64}', raw) or any(
            raw.lower() == os.getenv(name, '').lower()
            for name in ('STAFF_DOCUMENT_KEY', 'EXTENSION_KEY')):
        raise SecretError('Independent provider key required')
    return AESGCM(bytes.fromhex(raw))


def _aad(field):
    table, _, name = field.partition('.')
    if name not in FIELDS.get(table, ()):
        raise SecretError('Unknown credential field')
    return (PREFIX + field).encode()


def seal(field, value):
    if not value:
        return value
    if not isinstance(value, str):
        raise SecretError('Invalid credential')
    nonce = os.urandom(12)
    encrypted = cipher().encrypt(nonce, value.encode(), _aad(field))
    return PREFIX + base64.b64encode(nonce + encrypted).decode('ascii')


def for_update(field, previous, incoming):
    """Blank inputs keep the credential. Migrate plaintext only with a key."""
    value = (incoming or '').strip() or previous
    if not os.getenv('PROVIDER_SECRET_KEY') and value == previous:
        return previous
    return seal(field, value)


def reveal(field, value):
    if not value or not value.startswith('enc:'):
        return value
    if not value.startswith(PREFIX):
        raise SecretError('Unsupported provider secret version')
    key = cipher()
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
        return key.decrypt(raw[:12], raw[12:], _aad(field)).decode()
    except (InvalidTag, ValueError):
        raise SecretError('Invalid provider ciphertext') from None


def read_row(table, row):
    result = dict(row)
    for name in FIELDS[table]:
        if name in result:
            result[name] = reveal(table + '.' + name, result[name])
    return result


def check_runtime(db):
    """Reject an incompatible key before a worker handles any provider requests."""
    if os.getenv('PROVIDER_SECRET_KEY'):
        cipher()
    for table in FIELDS:
        for row in db.execute(f'SELECT * FROM {table}').fetchall():
            read_row(table, row)


def verify_stream(stream, expected):
    """Read field TAB ciphertext from a restored backup. Emit no secrets."""
    cipher()
    count = 0
    for line in stream:
        field, _, value = line.rstrip('\r\n').partition('\t')
        if not value.startswith(PREFIX) or not reveal(field, value):
            raise SecretError('Invalid backup record')
        count += 1
    if not count or count != expected:
        raise SecretError('Backup count mismatch')


if __name__ == '__main__':
    import argparse
    import sys

    parser = argparse.ArgumentParser(description='Check restored provider ciphertext from stdin')
    parser.add_argument('--expected', type=int, required=True)
    args = parser.parse_args()
    try:
        verify_stream(sys.stdin, args.expected)
    except ValueError:
        sys.exit('Provider backup verification failed')
    print('Verified provider fields:', args.expected)
