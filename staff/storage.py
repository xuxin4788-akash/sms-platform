"""Private Mexico OSS, with authenticated encryption before transport."""
import hashlib
from threading import Lock
import os
import re
from uuid import uuid4

from . import crypto
from .risk import StaffError

REGION = 'na-south-1'
ENDPOINT = 'oss-na-south-1-internal.aliyuncs.com'
PREFIX = 'staff/v1/'
LIMIT = 4 * 1024 * 1024
UNAVAILABLE = 'Almacenamiento no disponible / 附件服务不可用'


class OSS:
    def __init__(self, bucket, endpoint, region, access, secret):
        import boto3
        from botocore.config import Config
        self.bucket = bucket
        self.client = boto3.client('s3', endpoint_url='https://'+endpoint,
            aws_access_key_id=access, aws_secret_access_key=secret, region_name=region,
            config=Config(s3={'addressing_style':'virtual'}, signature_version='s3',
                request_checksum_calculation='when_required',response_checksum_validation='when_required',
                tcp_keepalive=True,max_pool_connections=16,connect_timeout=3,read_timeout=8,retries={'total_max_attempts':2}))

    def put(self,key,data):
        self.client.put_object(Bucket=self.bucket,Key=key,Body=data,ContentType='application/octet-stream')

    def get(self,key):
        stream = self.client.get_object(Bucket=self.bucket,Key=key)['Body']
        try:
            return stream.read(LIMIT+29)
        finally:
            stream.close()

    def delete(self,key):
        from botocore.exceptions import ClientError
        try:
            self.client.delete_object(Bucket=self.bucket,Key=key)
        except ClientError as error:
            if error.response.get('Error',{}).get('Code') != 'NoSuchKey':
                raise


def configured():
    return all(os.getenv('STAFF_OSS_'+key,'').strip()
               for key in ('BUCKET','ACCESS_KEY_ID','ACCESS_KEY_SECRET'))


_lock = Lock()
_cached = (None, None)


def backend():
    global _cached
    region = os.getenv('STAFF_OSS_REGION') or REGION
    host = (os.getenv('STAFF_OSS_ENDPOINT') or ENDPOINT).removeprefix('https://').rstrip('/')
    bucket = os.getenv('STAFF_OSS_BUCKET','')
    if (not configured() or region!=REGION or host not in (ENDPOINT,ENDPOINT.replace('-internal',''))
            or not re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]',bucket)):
        raise StaffError(503,UNAVAILABLE)
    try:
        import boto3
        args = (bucket,host,region,os.environ['STAFF_OSS_ACCESS_KEY_ID'],os.environ['STAFF_OSS_ACCESS_KEY_SECRET'])
        key = (*args, id(boto3.client))
        with _lock:
            if _cached[0] != key:
                _cached = (key, OSS(*args))
            return _cached[1]
    except Exception:
        raise StaffError(503,UNAVAILABLE) from None


def object_key(pid,field,version):
    if (not re.fullmatch('[0-9a-f]{32}',pid) or field not in ('portrait','front','resume','payout_photo')
            or not re.fullmatch('[0-9a-f]{32}',version)):
        raise ValueError
    if field=='payout_photo':
        return f'{PREFIX}payout_photo/{pid}/{version}'
    return f'{PREFIX}{pid}/{field}/{version}'


def checked_key(row):
    key = object_key(row['profile_id'],row['field'],row['version'])
    if row['object_key'] != key:
        raise ValueError
    return key


def aad(pid,field,key):
    return f'staff:v1:{pid}:{field}:{key}'.encode()


def seal(pid,field,mime,data):
    version = uuid4().hex
    key = object_key(pid,field,version)
    nonce = os.urandom(12)
    payload = nonce + crypto.cipher().encrypt(nonce,data,aad(pid,field,key))
    return (key,mime,len(data),hashlib.sha256(data).hexdigest(),version),payload


def apply_object_key(cid, field, version):
    if field not in ('portrait', 'front'):
        raise ValueError
    object_key(cid, field, version)  # Validate both identifiers.
    return f'{PREFIX}apply_capture/{cid}/{field}/{version}'


def checked_apply_key(row):
    key = apply_object_key(row['id'], row['purpose'], row['version'])
    if key != row['object_key']:
        raise ValueError
    return key


def seal_apply_capture(cid, field, mime, data):
    version = uuid4().hex
    key = apply_object_key(cid, field, version)
    nonce = os.urandom(12)
    payload = nonce + crypto.cipher().encrypt(nonce, data, aad('apply_capture:'+cid, field, key))
    return (key, mime, len(data), hashlib.sha256(data).hexdigest(), version), payload


def read_apply_capture(row):
    return _read(row, True)


def read(row):
    return _read(row, False)


def _read(row, temporary):
    try:
        key = checked_apply_key(row) if temporary else checked_key(row)
        pid = 'apply_capture:'+row['id'] if temporary else row['profile_id']
        field = row['purpose'] if temporary else row['field']
        payload = backend().get(key)
        if len(payload)!=row['size_bytes']+28 or len(payload)>LIMIT+28:
            raise ValueError
        raw = crypto.cipher().decrypt(payload[:12],payload[12:],aad(pid,field,key))
        if hashlib.sha256(raw).hexdigest()!=row['sha256']:
            raise ValueError
        mime = 'application/pdf' if field=='resume' and raw.startswith(b'%PDF-') else 'image/jpeg'
        if row['mime']!=mime or (mime=='image/jpeg' and not raw.startswith(b'\xff\xd8\xff')):
            raise ValueError
        return raw,mime
    except Exception:
        raise StaffError(503,UNAVAILABLE) from None
