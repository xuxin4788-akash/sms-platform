"""Offline admin, rate-limit and signed inbound reply regressions."""

import base64
import json
import os
import smtplib
from datetime import timedelta
from unittest.mock import patch, Mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import mail_guard as guard
import ses_feedback
import test_access_policy as base
from test_ses_policy import ENV, TOPIC

URL = "/api/config/email/frequency"
INBOUND = TOPIC.replace("feedback", "inbound")
CFG = dict(
    host="email-smtp.us-east-1.amazonaws.com",
    username="test",
    password="dummy",
    from_email="team@example.org",
    is_active=True,
    unit_price=0.0001,
)
ADDR = "customer@example.org"


def admin(a, db):
    db.execute("UPDATE users SET session_token='unit' WHERE role='admin'")
    uid = db.execute("SELECT id FROM users WHERE role='admin'").fetchone()["id"]
    db.commit()
    cli = a.app.test_client()
    with cli.session_transaction() as sess:
        sess.update(user_id=uid, session_token="unit")
    return cli, uid


def save(cli, limit, gap):
    return cli.put(URL, json=dict(max_per_24h=limit, interval_hours=gap))


class AdminLimits(base.PolicyTest):
    @patch.dict(os.environ, SES_INBOUND_TOPICS="")
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            cli, uid = admin(a, db)
            self.assertEqual(
                cli.get(URL).json, dict(inbound_configured=False, max_per_24h=1, interval_hours=4)
            )
            self.assertEqual(save(a.app.test_client(), 3, 4).status_code, 401)
            other = db.execute("""INSERT INTO users(username,password_hash,role,session_token)
                VALUES('leader','x','team_admin','member') RETURNING id""").fetchone()["id"]
            db.commit()
            member = a.app.test_client()
            with member.session_transaction() as sess:
                sess.update(user_id=other, session_token="member")
            self.assertEqual(member.get(URL).status_code, 403)
            self.assertEqual(save(member, 3, 4).status_code, 403)
            self.assertEqual(
                cli.post("/api/config/email", json=dict(CFG, is_active=False)).status_code, 200
            )
            before = a.get_email_config()
            self.assertEqual(save(cli, 3, 4).status_code, 200)
            for limit, gap in [
                (4, 4),
                (0, 4),
                (True, 2),
                (2, 0),
                (2, 25),
                (2, 1.5),
                ("2", 4),
                (1, None),
            ]:
                self.assertEqual(save(cli, limit, gap).status_code, 400)
            self.assertEqual(
                cli.get(URL).json, dict(inbound_configured=False, max_per_24h=3, interval_hours=4)
            )
            self.assertEqual(a.get_email_config(), before)


class RollingWindow(base.PolicyTest):
    @patch.dict(os.environ, ENV)
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()
            cli, uid = admin(a, db)
            key = "email:" + ADDR
            start = guard.now().replace(microsecond=0)
            tpl = dict(subject="A", body="B", enabled=True)
            db.execute("INSERT INTO email_frequency VALUES(?,?,?)", ("borrower:shared", start, 900))
            db.execute("INSERT INTO email_frequency VALUES(?,?,?)", (key, start, 901))
            db.commit()

            def attempt(seconds, expected, addr=ADDR, tighten=False):
                ts = start + timedelta(seconds=seconds)
                with patch.object(guard, "now", return_value=ts):
                    db.execute("DELETE FROM email_guard_sync")
                    db.execute(
                        "INSERT INTO email_guard_sync VALUES(?,?,?,?)",
                        (guard.scope(), ts, "HEALTHY", 0),
                    )
                    cid = db.execute(
                        "INSERT INTO contacts(name,phone,email) VALUES('Test',?,?) RETURNING id",
                        (str(seconds), addr),
                    ).fetchone()["id"]
                    item = dict(
                        contact_id=cid,
                        email=addr,
                        borrower="shared",
                        loan=str(cid),
                        verified=True,
                        opted_in=True,
                        scope="loan_reminders",
                        status="due",
                        evidence="audit",
                        as_of=ts.isoformat() + "Z",
                    )
                    guard.import_permission(db, item)
                    allowed = guard.eligible(db, [({"id": cid}, addr.upper())], set())
                    self.assertEqual(bool(allowed), expected or tighten, (seconds, addr))
                    rid = db.execute(
                        "INSERT INTO email_records(recipient_email,status) VALUES(?,'pending') RETURNING id",
                        (addr,),
                    ).fetchone()["id"]
                    guard.remember(db, rid, item, guard.fingerprint(tpl))
                    db.commit()
                    if tighten:
                        self.assertEqual(save(cli, 1, 4).status_code, 200)
                    self.assertEqual(
                        guard.claim(db, rid, addr, CFG, tpl),
                        "claimed" if expected else "suppressed",
                        seconds,
                    )
                    if expected:
                        db.commit()
                    else:
                        db.rollback()
                    db.execute(
                        "UPDATE email_records SET status=? WHERE id=?",
                        ("sent" if expected else "suppressed", rid),
                    )
                    db.commit()

            attempt(1, True, "other@example.org")
            attempt(4 * 3600, False)
            self.assertEqual(save(cli, 3, 4).status_code, 200)
            attempt(4 * 3600 - 1, False)
            attempt(4 * 3600, True)
            attempt(8 * 3600, True)
            attempt(12 * 3600, False)
            attempt(86400 - 1, False)
            attempt(86400, True)
            attempt(28 * 3600, False, tighten=True)
            attempt(48 * 3600 - 1, False)
            attempt(48 * 3600, True)
            self.assertEqual(save(cli, 2, 6).status_code, 200)
            attempt(54 * 3600 - 1, False)
            attempt(54 * 3600, True)
            attempt(60 * 3600, False)


class ReplyAllowance(base.PolicyTest):
    @patch.dict(os.environ, dict(ENV, SES_INBOUND_TOPICS=INBOUND))
    def check_policy(self, a):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = guard.datetime.now(guard.timezone.utc)
        cert = Mock(
            not_valid_before_utc=now - timedelta(days=1), not_valid_after_utc=now + timedelta(days=1)
        )
        cert.public_key.return_value = key.public_key()
        with a.app.app_context(), patch("smtplib.SMTP") as smtp, patch.object(
            ses_feedback, "certificate", return_value=cert
        ):
            db = a.get_db()
            cli, uid = admin(a, db)
            self.assertEqual(cli.post("/api/config/email", json=CFG).status_code, 200)
            db.execute("""INSERT INTO email_fixed_template(id,subject,body,enabled)
                VALUES(1,'Notice','Body',TRUE) ON CONFLICT(id) DO UPDATE SET enabled=TRUE,
                body='Body',subject='Notice'""")
            db.execute(
                "INSERT INTO email_guard_sync VALUES(?,?,?,?)",
                (guard.scope(), guard.now(), "HEALTHY", 0),
            )
            cid = db.execute(
                "INSERT INTO contacts(name,phone,email,created_by) VALUES ('Test','1',?,?) RETURNING id",
                (ADDR, uid),
            ).fetchone()["id"]
            guard.import_permission(
                db,
                dict(
                    contact_id=cid,
                    email=ADDR,
                    borrower="A",
                    loan="1",
                    evidence="audit",
                    verified=True,
                    opted_in=True,
                    scope="loan_reminders",
                    status="due",
                    as_of=guard.now().isoformat() + "Z",
                ),
            )
            db.commit()

            def send(expected, drain=True):
                for path, field in [("sender-preview", "suppressed"), ("send", "queued")]:
                    r = cli.post("/api/email/" + path, json={"contact_ids": [cid]})
                    self.assertEqual(r.status_code, 200, r.json)
                    self.assertEqual(
                        r.json[field],
                        int(not expected) if field == "suppressed" else int(expected),
                        r.json,
                    )
                if drain:
                    a._process_email_queue_once()

            def inbound(
                mid, headers="", verdict="PASS", topic=INBOUND, tamper=False, to="team@example.org"
            ):
                content = (
                    f"From: {ADDR}\r\nTo: {to}\r\nMessage-ID: <{mid}@example.org>\r\n"
                    f"In-Reply-To: <outbound@example.org>\r\n{headers}\r\nGracias!"
                )
                receipt = dict(
                    recipients=[to],
                    spamVerdict={"status": "PASS"},
                    virusVerdict={"status": "PASS"},
                    dmarcVerdict={"status": verdict},
                )
                msg = dict(
                    notificationType="Received",
                    receipt=receipt,
                    content=content,
                    mail=dict(messageId=mid, timestamp=guard.now().isoformat() + "Z"),
                )
                p = dict(
                    Type="Notification",
                    Message=json.dumps(msg),
                    MessageId=mid,
                    TopicArn=topic,
                    Timestamp=msg["mail"]["timestamp"],
                    SignatureVersion="2",
                    SigningCertURL="https://sns.us-east-1.amazonaws.com/SimpleNotificationService-test.pem",
                )
                raw = "".join(
                    k + "\n" + p[k] + "\n"
                    for k in ("Message", "MessageId", "Timestamp", "TopicArn", "Type")
                )
                p["Signature"] = base64.b64encode(
                    key.sign(raw.encode(), padding.PKCS1v15(), hashes.SHA256())
                ).decode()
                if tamper:
                    p["Message"] += " "
                return cli.post("/api/email/inbound/sns", json=p).status_code

            send(True)
            send(False)
            self.assertEqual(inbound("forged", tamper=True), 403)
            self.assertEqual(inbound("wrong-topic", topic=TOPIC), 403)
            self.assertEqual(inbound("auto", "Auto-Submitted: auto-replied\r\n"), 200)
            self.assertEqual(inbound("failed-auth", verdict="FAIL"), 200)
            self.assertEqual(inbound("different", to="different@example.org"), 200)
            send(False)
            self.assertEqual(inbound("reply1"), 200)
            self.assertEqual(inbound("reply1"), 200)
            send(True)
            send(False)
            self.assertEqual(smtp.return_value.send_message.call_count, 2)
            self.assertEqual(inbound("reply2"), 200)
            smtp.return_value.send_message.side_effect = smtplib.SMTPDataError(450, b"later")
            send(True)
            smtp.return_value.send_message.side_effect = None
            db.execute("UPDATE email_dispatch SET retry_at=NULL")
            db.commit()
            a._process_email_queue_once()
            send(False)
            self.assertEqual(smtp.return_value.send_message.call_count, 4)
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) n FROM email_frequency WHERE scope LIKE 'reply:%'"
                ).fetchone()["n"],
                2,
            )
            self.assertEqual(
                db.execute(
                    "SELECT record_id FROM email_frequency WHERE scope=?", ("email:" + ADDR,)
                ).fetchone()["record_id"],
                db.execute("SELECT min(id) first FROM email_records").fetchone()["first"],
            )
            # Two genuine messages create two independent allowances. Replays do not stack.
            self.assertEqual(inbound("reply3"), 200)
            self.assertEqual(inbound("reply4"), 200)
            send(True)
            send(True)
            send(False)
            with patch.dict(os.environ, SES_INBOUND_TOPICS=""):
                self.assertEqual(inbound("unsigned-legacy"), 200)
            send(False)
            self.assertEqual(inbound("reply5"), 200)
            self.assertIsNone(
                guard.reply_credit(db, ADDR, "unrelated@example.org", guard.now(), guard.now())
            )
            future = guard.now() + timedelta(hours=25)
            self.assertIsNone(guard.reply_credit(db, ADDR, CFG["from_email"], future, future))
            self.assertFalse(
                guard.eligible(
                    db,
                    [({"id": cid}, ADDR), ({"id": cid + 1}, "unknown@example.org")],
                    set(),
                    CFG["from_email"],
                )
            )
            send(True, False)
            self.assertTrue(a._add_suppression(ADDR, "complaint"))
            a._process_email_queue_once()
            send(False)
            self.assertEqual(smtp.return_value.send_message.call_count, 6)
