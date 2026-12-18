"""Verify AWS SNS envelopes before accepting notifications or confirming subscriptions."""

import base64
from datetime import datetime, timezone
import json
import os
import re
from functools import lru_cache

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
import requests

import mail_guard


@lru_cache(maxsize=12)
def certificate(url):
    response = requests.get(url, timeout=5, allow_redirects=False)
    if response.status_code != 200:
        raise OSError("SNS certificate unavailable")
    return x509.load_pem_x509_certificate(response.content)


def verify(p, *, topics=None):
    arn = p["TopicArn"]
    region = os.getenv("SES_GUARD_REGION", "us-east-1")
    allowed = mail_guard.trusted_topics() if topics is None else topics
    if arn not in allowed or not arn.startswith("arn:aws:sns:" + region + ":"):
        raise ValueError("Unexpected topic")
    url = p["SigningCertURL"]
    if not re.fullmatch(
        r"https://sns\."
        + re.escape(region)
        + r"\.amazonaws\.com/SimpleNotificationService-[a-zA-Z0-9_-]+\.pem",
        url,
    ):
        raise ValueError("Invalid certificate host")
    kind = p["Type"]
    if kind == "Notification":
        fields = ["Message", "MessageId"] + (["Subject"] if "Subject" in p else [])
    elif kind == "SubscriptionConfirmation":
        fields = ["Message", "MessageId", "SubscribeURL"]
    else:
        raise ValueError("Unexpected envelope")
    fields += (
        ["Timestamp"] + (["Token"] if kind == "SubscriptionConfirmation" else []) + ["TopicArn", "Type"]
    )
    signed = "".join(k + "\n" + p[k] + "\n" for k in fields).encode()
    algorithm = {"1": hashes.SHA1, "2": hashes.SHA256}[p["SignatureVersion"]]
    cert = certificate(url)
    if not cert.not_valid_before_utc <= datetime.now(timezone.utc) <= cert.not_valid_after_utc:
        certificate.cache_clear()
        raise ValueError("Invalid SNS certificate lifetime")
    cert.public_key().verify(
        base64.b64decode(p["Signature"], validate=True), signed, padding.PKCS1v15(), algorithm()
    )


def process(db, p):
    if p["Type"] == "SubscriptionConfirmation":
        import boto3

        boto3.client("sns", region_name=p["TopicArn"].split(":")[3]).confirm_subscription(
            TopicArn=p["TopicArn"], Token=p["Token"]
        )
        return
    mail_guard.ingest(db, p["MessageId"], json.loads(p["Message"]))
    db.commit()
