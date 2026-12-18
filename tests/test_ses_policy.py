"""Offline SES controls, on both database engines. No AWS calls or real SMTP."""

import base64
import json
import os
import smtplib
import unittest
from datetime import timedelta
from urllib.parse import urlsplit
from unittest.mock import patch, Mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import test_access_policy as base
import mail_guard as guard
import ses_feedback

TOPIC = "arn:aws:sns:us-east-1:123456789012:feedback"
ENV = dict(
    SES_FEEDBACK_TOPICS=TOPIC,
    SES_CONFIGURATION_SET="test",
    FLASK_SECRET_KEY="x" * 40,
    SHORT_LINK_BASE_URL="https://example.org",
    SES_GUARD_REGION="us-east-1",
    MAIL_REQUIRE_PERMISSION="0",
)


DESTINATIONS = {
    "EventDestinations": [
        dict(
            Name="feedback",
            Enabled=True,
            SnsDestination=dict(TopicArn=TOPIC),
            MatchingEventTypes=["SEND", "BOUNCE", "COMPLAINT", "DELIVERY"],
        )
    ]
}


def event(email, kind="Bounce", sub="General", mid="x", rid=None, legacy=False):
    return {
        ("notificationType" if legacy else "eventType"): kind,
        "mail": {
            "messageId": mid,
            "destination": [email],
            "tags": {"platform_record": [str(rid)]} if rid else {},
        },
        "bounce": {
            "bounceType": "Permanent" if sub == "General" else "Transient",
            "bounceSubType": sub,
            "bouncedRecipients": [
                {
                    "emailAddress": email,
                    "diagnosticCode": "554 5.7.1 [HM08]" if sub == "ContentRejected" else "sample",
                }
            ],
        },
        "complaint": {"complainedRecipients": [{"emailAddress": email}]},
    }


class SignedCallback(base.PolicyTest):
    @patch.dict(os.environ, ENV)
    def check_policy(self, a):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert = Mock(
            not_valid_before_utc=guard.datetime.now(guard.timezone.utc) - timedelta(days=1),
            not_valid_after_utc=guard.datetime.now(guard.timezone.utc) + timedelta(days=1),
        )
        cert.public_key.return_value = key.public_key()
        cli = a.app.test_client()
        url = "/api/email/sns/callback"
        addr = "one@example.org"
        with a.app.app_context(), patch.object(ses_feedback, "certificate", return_value=cert):
            db = a.get_db()
            for _ in range(2):
                rid = db.execute(
                    """INSERT INTO email_records(recipient_email,status,billed_micros)
                    VALUES(?,'sent',50) RETURNING id""",
                    (addr,),
                ).fetchone()["id"]
            db.commit()

            def post(msg, valid=True):
                payload = dict(
                    Type="Notification",
                    TopicArn=TOPIC,
                    MessageId="n",
                    Message=json.dumps(msg),
                    SignatureVersion="2",
                    Timestamp="2026-12-18T00:00:00Z",
                    SigningCertURL="https://sns.us-east-1.amazonaws.com/SimpleNotificationService-test.pem",
                )
                value = "".join(
                    k + "\n" + payload[k] + "\n"
                    for k in ("Message", "MessageId", "Timestamp", "TopicArn", "Type")
                )
                payload["Signature"] = base64.b64encode(
                    key.sign(value.encode(), padding.PKCS1v15(), hashes.SHA256())
                ).decode()
                if not valid:
                    payload["MessageId"] = "changed"
                return cli.post(url, json=payload).status_code

            msg = event(addr, rid=rid)
            self.assertEqual(post(msg, False), 403)
            self.assertFalse(guard.blocked(db, addr))
            with patch.object(guard, "add_block", side_effect=RuntimeError("simulated outage")):
                self.assertEqual(post(msg), 503)
            self.assertEqual(post(msg), 200)
            self.assertEqual(post(event(addr, rid=rid, legacy=True)), 200)
            rows = db.execute("SELECT * FROM email_feedback_events").fetchall()
            self.assertEqual([r["record_id"] for r in rows], [rid])
            self.assertEqual(
                db.execute(
                    "SELECT count(*) n FROM email_records WHERE status='sent' AND billed_micros=50"
                ).fetchone()["n"],
                2,
            )
            self.assertTrue(guard.blocked(db, addr))
            for i, legacy in enumerate([True, False]):
                other = f"c{i}@example.org"
                self.assertEqual(post(event(other, "Complaint", legacy=legacy)), 200)
                self.assertTrue(guard.blocked(db, other))
            for n in range(3):
                msg = event("full@example.org", sub="MailboxFull", mid=str(n))
                self.assertEqual(post(msg), 200)
                self.assertEqual(post(msg), 200)
                block = db.execute(
                    "SELECT * FROM email_recipient_blocks WHERE reason='full'"
                ).fetchone()
                self.assertEqual(block["hits"], n + 1)
                self.assertEqual(block["expires_at"] is None, n == 2)
            with patch.object(a, "_short_link_base", return_value="https://example.org"):
                link = urlsplit(a._unsub_url("private@example.org"))
                self.assertNotIn("private", link.query)
                path = link.path + "?" + link.query
                self.assertEqual(cli.post(path + "tamper").status_code, 404)
                with patch.object(a, "_add_suppression", return_value=False):
                    self.assertEqual(cli.post(path).status_code, 503)
                self.assertEqual(cli.post(path).status_code, 200)
                self.assertTrue(guard.blocked(db, "private@example.org"))
                legacy = "old@example.org"
                self.assertEqual(
                    cli.get(
                        link.path, query_string={"e": legacy, "s": a._unsub_signature(legacy)}
                    ).status_code,
                    200,
                )
            self.assertEqual(post(event("apple@example.org", sub="ContentRejected")), 200)
            self.assertTrue(
                db.execute("SELECT 1 FROM email_recipient_blocks WHERE reason='hm08'").fetchone()
            )
            self.assertEqual(post(event("apple@example.org", sub="MailboxFull", mid="next")), 200)
            self.assertTrue(guard.blocked(db, "apple@example.org"))


class DeliveryControls(base.PolicyTest):
    @patch.dict(os.environ, ENV)
    def check_policy(self, a):
        cli = a.app.test_client()
        with a.app.app_context(), patch("smtplib.SMTP") as transport, patch.object(
            a, "EMAIL_WORKERS", 1
        ):
            db = a.get_db()
            sql = db.execute
            sql("UPDATE users SET session_token='test' WHERE role='admin'")
            uid = sql("SELECT id FROM users WHERE role='admin'").fetchone()["id"]
            with cli.session_transaction() as sess:
                sess.update(user_id=uid, session_token="test")
            sql("""INSERT INTO email_fixed_template(id,subject,body,enabled)
                VALUES(1,'Notice','Hello',TRUE) ON CONFLICT(id) DO UPDATE SET enabled=TRUE,
                body='Hello',subject='Notice'""")
            ids = [
                sql(
                    """INSERT INTO contacts(name,phone,email,created_by)
                  VALUES ('Demo',?,?,?) RETURNING id""",
                    (str(i), f"{i}@example.org", uid),
                ).fetchone()["id"]
                for i in range(10)
            ]
            db.commit()
            cfg = dict(
                host="email-smtp.us-east-1.amazonaws.com",
                username="test",
                password="dummy",
                from_email="team@example.org",
                is_active=True,
                unit_price=0.0001,
            )
            self.assertEqual(cli.post("/api/config/email", json=cfg).status_code, 200)

            def enqueue(*indexes):
                return cli.post("/api/email/send", json={"contact_ids": [ids[i] for i in indexes]})

            def allow(i, status="due", **kw):
                entry = dict(
                    contact_id=ids[i],
                    email=f"{i}@example.org",
                    borrower=str(i),
                    loan=str(i),
                    evidence="audit-reference",
                    verified=True,
                    opted_in=True,
                    scope="loan_reminders",
                    status=status,
                    as_of=guard.now().isoformat() + "+00:00",
                )
                guard.import_permission(db, dict(entry, **kw))
                db.commit()

            self.assertEqual(enqueue(0).status_code, 503)
            ses = Mock()
            ses.get_account.return_value = dict(EnforcementStatus="HEALTHY", SendingEnabled=True)
            ses.get_configuration_set_event_destinations.return_value = DESTINATIONS
            ses.list_suppressed_destinations.return_value = {
                "SuppressedDestinationSummaries": [
                    dict(EmailAddress=f"{i}@example.org", Reason="BOUNCE") for i in [8, 9]
                ]
            }
            self.assertEqual(guard.sync(db, ses), ("HEALTHY", 2))
            self.assertTrue(guard.blocked(db, "9@example.org"))
            self.assertEqual(enqueue(0).json["suppressed"], 1)
            allow(0, opted_in=False)
            self.assertEqual(enqueue(0).json["suppressed"], 1)
            for i in range(10):
                allow(i)
            self.assertEqual(enqueue(8, 9).json["suppressed"], 2)
            submitted = transport.return_value.send_message
            self.assertEqual(enqueue(0).json["queued"], 1)
            self.assertEqual(enqueue(0).json["queued"], 0)
            allow(0, "paid")
            self.assertEqual(a._process_email_queue_once(), 0)
            submitted.assert_not_called()
            self.assertEqual(enqueue(1, 2).json["queued"], 2)

            def feedback(message):
                with a.app.app_context():
                    self.assertTrue(a._add_suppression("2@example.org", "complaint"))

            submitted.side_effect = feedback
            a._process_email_queue_once()
            self.assertEqual(submitted.call_count, 1)
            self.assertIn("platform_record=", str(submitted.call_args.args[0]["X-SES-MESSAGE-TAGS"]))
            self.assertIn("List-Unsubscribe", submitted.call_args.args[0])
            submitted.side_effect = None
            with patch.dict(os.environ, MAIL_TEST_ADDRESSES="2@example.org"):
                self.assertEqual(
                    cli.post("/api/config/email/test", json={"to": "2@example.org"}).status_code, 409
                )
            allow(3, borrower="1")
            self.assertEqual(enqueue(1, 3).json["queued"], 1)
            a._process_email_queue_once()
            self.assertEqual(submitted.call_count, 2)
            submitted.side_effect = smtplib.SMTPDataError(554, b"5.7.1 [HM08]")
            enqueue(4)
            for _ in range(3):
                a._process_email_queue_once()
            self.assertEqual(submitted.call_count, 3)
            self.assertTrue(guard.blocked(db, "4@example.org"))
            submitted.side_effect = smtplib.SMTPDataError(450, b"retry")
            enqueue(5)
            a._process_email_queue_once()
            self.assertEqual(a._process_email_queue_once(), 0)
            self.assertEqual(submitted.call_count, 4)
            self.assertTrue(a._add_suppression("5@example.org", "complaint"))
            enqueue(6)
            sql("UPDATE email_fixed_template SET body='Changed'")
            db.commit()
            a._process_email_queue_once()
            self.assertEqual(submitted.call_count, 4)
            self.assertEqual(enqueue(7).json["queued"], 1)
            sql(
                "UPDATE email_dispatch SET valid_until=? WHERE contact_id=?",
                (guard.now() - timedelta(seconds=10), ids[7]),
            )
            db.commit()
            a._process_email_queue_once()
            self.assertEqual(submitted.call_count, 4)
            self.assertFalse(guard.ready(db, dict(host="email-smtp.eu-west-1.amazonaws.com")))
            ses.get_account.side_effect = RuntimeError("unavailable")
            with self.assertRaises(RuntimeError):
                guard.sync(db, ses)
            self.assertFalse(guard.ready(db))
            ses.get_account.side_effect = None
            ses.get_account.return_value["EnforcementStatus"] = "SHUTDOWN"
            guard.sync(db, ses)
            self.assertFalse(guard.ready(db))


class ConcurrentClaims(base.PolicyTest):
    @patch.dict(os.environ, ENV)
    def check_policy(self, a):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        cfg = dict(host="email-smtp.us-east-1.amazonaws.com")
        tpl = dict(subject="Notice", body="body", enabled=True)
        records = []
        with a.app.app_context():
            db = a.get_db()
            client = Mock()
            client.get_account.return_value = {"SendingEnabled": True, "EnforcementStatus": "HEALTHY"}
            client.get_configuration_set_event_destinations.return_value = DESTINATIONS
            client.list_suppressed_destinations.return_value = {"SuppressedDestinationSummaries": []}
            guard.sync(db, client)
            for i in range(2):
                addr = "concurrent@example.org"
                cid = db.execute(
                    "INSERT INTO contacts(name,phone,email) VALUES ('Demo',?,?) RETURNING id",
                    (str(i), addr),
                ).fetchone()["id"]
                entry = dict(
                    contact_id=cid,
                    email=addr,
                    borrower=f"borrower-{i}",
                    loan=str(i),
                    evidence="proof",
                    verified=True,
                    opted_in=True,
                    scope="loan_reminders",
                    status="due",
                    as_of=guard.now().isoformat() + "Z",
                )
                guard.import_permission(db, entry)
                rid = db.execute(
                    "INSERT INTO email_records(recipient_email,status) VALUES(?,'pending') RETURNING id",
                    (addr,),
                ).fetchone()["id"]
                guard.remember(db, rid, entry, guard.fingerprint(tpl))
                records.append((rid, addr))
            db.commit()
            parallel = db.db_type == "postgres"
        barrier = Barrier(2, timeout=10)

        def submit(pair):
            with a.app.app_context():
                db = a.get_db()
                if parallel:
                    barrier.wait()
                decision = guard.claim(db, *pair, cfg, tpl)
                if decision == "claimed":
                    db.commit()
                else:
                    db.rollback()
                return decision

        with ThreadPoolExecutor(max_workers=2 if parallel else 1) as pool:
            self.assertCountEqual(pool.map(submit, records), ["claimed", "suppressed"])
        with a.app.app_context():
            self.assertEqual(
                a.get_db().execute("SELECT COUNT(*) n FROM email_frequency").fetchone()["n"], 1
            )


class RegionalSync(base.PolicyTest):
    @patch.dict(os.environ, ENV)
    def check_policy(self, a):
        import boto3
        from botocore.stub import Stubber
        from botocore.exceptions import ClientError

        client = boto3.client(
            "sesv2", region_name="us-east-1", aws_access_key_id="fake", aws_secret_access_key="fake"
        )
        with a.app.app_context(), Stubber(client) as stub:
            db = a.get_db()

            def start():
                stub.add_response(
                    "get_account", dict(EnforcementStatus="HEALTHY", SendingEnabled=True), {}
                )
                stub.add_response(
                    "list_suppressed_destinations",
                    dict(
                        SuppressedDestinationSummaries=[
                            dict(
                                EmailAddress="ONE@example.org",
                                Reason="COMPLAINT",
                                LastUpdateTime=guard.now(),
                            )
                        ],
                        NextToken="second",
                    ),
                    dict(PageSize=400),
                )

            page2 = dict(PageSize=400, NextToken="second")
            for dest in [dict(EventDestinations=[]), DESTINATIONS]:
                start()
                stub.add_response(
                    "list_suppressed_destinations", dict(SuppressedDestinationSummaries=[]), page2
                )
                stub.add_response(
                    "get_configuration_set_event_destinations", dest, dict(ConfigurationSetName="test")
                )
                guard.sync(db, client)
                self.assertEqual(guard.ready(db), bool(dest["EventDestinations"]))
            start()
            stub.add_client_error(
                "list_suppressed_destinations", service_error_code="AccessDenied", expected_params=page2
            )
            with self.assertRaises(ClientError):
                guard.sync(db, client)
            stub.assert_no_pending_responses()
            self.assertFalse(guard.ready(db))
            self.assertTrue(guard.blocked(db, "one@example.org"))
            self.assertEqual(
                db.execute("SELECT hits FROM email_recipient_blocks").fetchone()["hits"], 1
            )
