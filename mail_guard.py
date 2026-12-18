"""Outbound mail controls. SQL uses naive UTC. No network or workers at import."""

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def init(db):
    script = (Path(__file__).parent / "deploy/runtime-grants.sql").read_text()
    for sql in script.split("-- BEGIN MAIL GUARD")[1].split("-- END MAIL GUARD")[0].split(";"):
        if sql.strip():
            db.execute(sql)
    db.commit()


def strict(cfg):
    host = ((cfg or {}).get("host") or "").strip().lower().rstrip(".")
    return (
        host.endswith((".amazonses.com", ".amazonaws.com", ".amazonaws.com.cn"))
        or host.startswith("email-smtp")
        or os.getenv("MAIL_REQUIRE_PERMISSION") == "1"
    )


def trusted_topics():
    return {s.strip() for s in os.getenv("SES_FEEDBACK_TOPICS", "").split(",") if s.strip()}


def scope():
    return (
        os.getenv("SES_GUARD_REGION", "us-east-1")
        + ":"
        + digest([sorted(trusted_topics()), os.getenv("SES_CONFIGURATION_SET")])
    )


def digest(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def held(addr):
    domains = os.getenv("MAIL_HELD_DOMAINS", "icloud.com,me.com,mac.com")
    return addr.rsplit("@", 1)[-1] in {d.strip().lower() for d in domains.split(",")}


def ready(db, cfg=None):
    region = os.getenv("SES_GUARD_REGION", "us-east-1")
    host = ((cfg or {}).get("host") or "").strip().lower().rstrip(".")
    if host.startswith("email-smtp.") and host.split(".")[1] != region:
        return False
    if not all(t.startswith("arn:aws:sns:" + region + ":") for t in trusted_topics()):
        return False
    base = urlsplit(os.getenv("SHORT_LINK_BASE_URL", ""))
    if not (
        trusted_topics()
        and os.getenv("SES_CONFIGURATION_SET", "").strip()
        and base.scheme == "https"
        and base.hostname
        and not base.query
        and not base.fragment
        and len(os.getenv("FLASK_SECRET_KEY", "")) >= 32
        and not os.getenv("FLASK_SECRET_KEY", "").startswith("change_me")
    ):
        return False
    return bool(
        db.execute(
            """SELECT 1 FROM email_guard_sync WHERE scope=? AND state='HEALTHY'
        AND checked_at>?""",
            (scope(), now() - timedelta(minutes=30)),
        ).fetchone()
    )


def lock(db, key):
    if db.db_type == "postgres":
        db.execute("SELECT pg_advisory_xact_lock(73190453,hashtext(?))", (key,))


def blocked(db, addr):
    return bool(
        db.execute(
            """SELECT 1 FROM email_suppressions WHERE email=?
        UNION ALL SELECT 1 FROM email_recipient_blocks WHERE email=?
        AND (expires_at IS NULL OR expires_at>?) LIMIT 1""",
            (addr, addr, now()),
        ).fetchone()
    )


def blocked_targets(db, targets):
    emails = [e.lower() for _, e in targets]
    found = set()
    for i in range(0, len(emails), 400):
        batch = emails[i : i + 400]
        ph = ",".join("?" for _ in batch)
        rows = db.execute(
            f"""SELECT email FROM email_suppressions WHERE email IN ({ph})
            UNION SELECT email FROM email_recipient_blocks WHERE email IN ({ph})
            AND (expires_at IS NULL OR expires_at>?)""",
            batch + batch + [now()],
        ).fetchall()
        found.update(r["email"] for r in rows)
    return found


def refresh_job(db, jid):
    if not jid:
        return
    if db.db_type == "postgres":
        db.execute("SELECT job_id FROM email_jobs WHERE job_id=? FOR UPDATE", (jid,))
    row = db.execute(
        """SELECT SUM(CASE WHEN status IN ('sent','simulated') THEN 1 ELSE 0 END) AS sent,
        SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
        SUM(CASE WHEN status='suppressed' THEN 1 ELSE 0 END) AS suppressed,
        SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending
        FROM email_records WHERE job_id=?""",
        (jid,),
    ).fetchone()
    if row["sent"] is None:
        return
    state = (
        "processing" if row["pending"] else ("completed_with_errors" if row["failed"] else "completed")
    )
    db.execute(
        """UPDATE email_jobs SET sent=?, failed=?, suppressed=?, status=?, finished_at=?
        WHERE job_id=?""",
        (row["sent"], row["failed"], row["suppressed"], state, None if row["pending"] else now(), jid),
    )


def cancel(db, email):
    # A committed claim marks an in-flight SMTP attempt. Never rewrite its billing.
    rows = db.execute(
        """UPDATE email_records SET status='suppressed', error_msg='Bloqueado antes del envio'
        WHERE status='pending' AND lower(recipient_email)=?
        AND NOT EXISTS (SELECT 1 FROM email_dispatch d WHERE d.record_id=email_records.id
                        AND d.claim_at IS NOT NULL) RETURNING job_id""",
        (email,),
    ).fetchall()
    for jid in sorted({r["job_id"] for r in rows if r["job_id"]}):
        refresh_job(db, jid)


def add_block(db, email, reason):
    lock(db, email)
    stamp = now()
    row = db.execute(
        """INSERT INTO email_recipient_blocks(email,reason,hits,created_at)
        VALUES(?,?,1,?) ON CONFLICT(email,reason) DO UPDATE SET
        hits=email_recipient_blocks.hits+1, created_at=excluded.created_at RETURNING hits""",
        (email, reason, stamp),
    ).fetchone()
    delay = None
    if reason == "full" and row["hits"] < 3:
        delay = timedelta(hours=72 if row["hits"] == 1 else 168)
    elif reason == "temporary" and row["hits"] < 3:
        delay = timedelta(hours=24)
    if delay:
        db.execute(
            "UPDATE email_recipient_blocks SET expires_at=? WHERE email=? AND reason=?",
            (stamp + delay, email, reason),
        )
    else:
        db.execute(
            "UPDATE email_recipient_blocks SET expires_at=NULL WHERE email=? AND reason=?",
            (email, reason),
        )
        db.execute(
            """INSERT INTO email_suppressions(email,reason,detail,created_at)
            VALUES(?,?,?,?) ON CONFLICT(email) DO NOTHING""",
            (email, reason, "SES", stamp),
        )
    cancel(db, email)


def reason_for(kind, data, diagnostic):
    if kind == "Complaint":
        return "complaint"
    subtype = data.get("bounceSubType", "")
    if "HM08" in diagnostic.upper():
        return "hm08"
    if "5.7.1" in diagnostic:
        return "policy"
    mapped = {
        "OnAccountSuppressionList": "account",
        "EmailValidationSuppressed": "validation",
        "Suppressed": "account",
        "ContentRejected": "policy",
        "MailboxFull": "full",
    }
    return mapped.get(subtype) or ("temporary" if data.get("bounceType") == "Transient" else "bounce")


def ingest(db, notice, msg):
    """The caller verifies the envelope. Never acknowledge a failed transaction."""
    kind = msg.get("eventType") or msg.get("notificationType")
    mail = msg.get("mail") or {}
    mid = mail.get("messageId", "")
    tags = mail.get("tags") or {}
    tag = (tags.get("platform_record") or [""])[0]
    data = msg.get(str(kind).lower()) or {}
    recipients = None
    if kind == "Bounce":
        recipients = data.get("bouncedRecipients")
    elif kind == "Complaint":
        recipients = data.get("complainedRecipients")
    elif kind in (
        "Send",
        "Delivery",
        "Reject",
        "DeliveryDelay",
        "Open",
        "Click",
        "Rendering Failure",
        "Subscription",
    ):
        recipients = [{"emailAddress": a} for a in mail.get("destination", [])]
    if not recipients or not mid or not kind:
        raise ValueError("Missing event fields")
    for rcpt in sorted(recipients, key=lambda r: r["emailAddress"].strip().lower()):
        addr = rcpt["emailAddress"].strip().lower()
        if not addr or len(addr) > 255:
            raise ValueError("Missing recipient")
        rid = None
        if tag.isdigit() and len(tag) < 19:
            found = db.execute(
                """SELECT id FROM email_records WHERE id=? AND lower(recipient_email)=?""",
                (int(tag), addr),
            ).fetchone()
            if found:
                rid = found["id"]
        diag = str(rcpt.get("diagnosticCode") or "")
        subtype = data.get("bounceSubType") or data.get("complaintFeedbackType") or ""
        # An SES message can have multiple recipients. Two SNS publishers can
        # deliver the same final outcome with different notification IDs.
        key = digest(
            [mid, addr, kind]
            if kind in ("Bounce", "Complaint", "Send", "Delivery")
            else [mid, addr, kind, notice]
        )
        if not db.execute(
            """INSERT INTO email_feedback_events
            (event_key,notice_id,ses_id,record_id,email,kind,subtype,diagnostic,occurred,received_at)
            VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key) DO NOTHING""",
            (
                key,
                notice,
                mid,
                rid,
                addr,
                kind,
                subtype,
                diag[:500],
                data.get("timestamp") or mail.get("timestamp", ""),
                now(),
            ),
        ).rowcount:
            continue
        if kind in ("Bounce", "Complaint"):
            add_block(db, addr, reason_for(kind, data, diag))


def eligible(db, targets, blocked_set):
    """Batch filter for both preview and enqueue. Final claim remains authoritative."""
    result = {}
    # One query for the active queue, not a scan per target. The caller
    # serializes guarded enqueues in PostgreSQL. Claim checks again at send.
    pending = db.execute(
        """SELECT lower(r.recipient_email) AS email,d.borrower FROM email_records r
        JOIN email_dispatch d ON r.id=d.record_id WHERE r.status='pending' AND d.valid_until>?""",
        (now(),),
    ).fetchall()
    borrowers = {r["borrower"] for r in pending}
    queued = {r["email"] for r in pending}
    for start in range(0, len(targets), 400):
        batch = targets[start : start + 400]
        ids = [c["id"] for c, _ in batch]
        ph = ",".join("?" for _ in ids)
        rows = db.execute(
            f"""SELECT p.* FROM email_permissions p WHERE contact_id IN ({ph})
            AND decision='due' AND evidence<>'' AND checked_at>? AND checked_at<=?
            AND NOT EXISTS (SELECT 1 FROM email_loan_holds h WHERE h.borrower=p.borrower
                            AND h.loan=p.loan AND h.held_at>=p.checked_at)
            AND NOT EXISTS (SELECT 1 FROM email_frequency f
                            WHERE f.scope IN ('email:'||p.email,'borrower:'||p.borrower) AND last_at>?)""",
            ids + [now() - timedelta(minutes=15), now(), now() - timedelta(hours=24)],
        ).fetchall()
        grants = {r["contact_id"]: r for r in rows}
        for contact, address in batch:
            addr = address.lower()
            grant = grants.get(contact["id"])
            if (
                addr in queued
                or addr in blocked_set
                or held(addr)
                or not grant
                or grant["email"] != addr
                or grant["borrower"] in borrowers
            ):
                blocked_set.add(addr)
                continue
            result[addr] = grant
            borrowers.add(grant["borrower"])
    return result


def permission(db, contact, addr):
    row = db.execute(
        """SELECT * FROM email_permissions WHERE contact_id=? AND email=?
        AND decision='due' AND evidence<>'' AND borrower<>'' AND loan<>''
        AND NOT EXISTS (SELECT 1 FROM email_loan_holds h WHERE h.borrower=email_permissions.borrower
            AND h.loan=email_permissions.loan AND h.held_at>=email_permissions.checked_at)
        AND checked_at>? AND checked_at<=?""",
        (contact, addr, now() - timedelta(minutes=15), now()),
    ).fetchone()
    return dict(row) if row else None


def import_permission(db, data):
    """Trusted servicing feed only. Never accept authorization from a send request."""
    cid = int(data["contact_id"])
    email = data["email"].strip().lower()
    stamp = datetime.fromisoformat(data["as_of"])
    if stamp.tzinfo is None:
        raise ValueError("Include UTC offset")
    stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    if stamp > now():
        raise ValueError("Future snapshot")
    decision = data["status"]
    if decision not in ("due", "paid", "revoked", "disputed", "hold"):
        raise ValueError("Invalid loan status")
    evidence = (data.get("evidence") or "").strip()
    if decision == "due" and not (
        data.get("verified") is True
        and data.get("opted_in") is True
        and data.get("scope") == "loan_reminders"
        and evidence
    ):
        decision = "hold"
    borrower, loan = data["borrower"].strip(), data["loan"].strip()
    if not borrower or not loan or not email:
        raise ValueError("Missing identity")
    lock(db, email)
    lock(db, "loan:" + borrower + ":" + loan)
    if not db.execute(
        "SELECT 1 FROM contacts WHERE id=? AND lower(trim(email))=?", (cid, email)
    ).fetchone():
        raise ValueError("Contact mismatch")
    changed = db.execute(
        """INSERT INTO email_permissions(contact_id,email,borrower,loan,evidence,decision,checked_at)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(contact_id) DO UPDATE SET email=excluded.email,
        borrower=excluded.borrower, loan=excluded.loan, evidence=excluded.evidence,
        decision=excluded.decision, checked_at=excluded.checked_at
        WHERE excluded.checked_at>email_permissions.checked_at OR
        (excluded.checked_at=email_permissions.checked_at AND excluded.decision<>'due')""",
        (cid, email, borrower, loan, evidence, decision, stamp),
    ).rowcount
    if changed and decision == "revoked":
        add_block(db, email, "unsubscribe")
    if changed and decision != "due":
        db.execute(
            """INSERT INTO email_loan_holds(borrower,loan,held_at) VALUES(?,?,?)
            ON CONFLICT(borrower,loan) DO UPDATE SET held_at=excluded.held_at
            WHERE excluded.held_at>email_loan_holds.held_at""",
            (borrower, loan, stamp),
        )
        db.execute(
            """UPDATE email_permissions SET decision=?, checked_at=? WHERE borrower=? AND loan=?
            AND checked_at<=?""",
            (decision, stamp, borrower, loan, stamp),
        )
        jobs = db.execute(
            """UPDATE email_records SET status='suppressed', error_msg='Estado de prestamo'
            WHERE status='pending' AND id IN (SELECT record_id FROM email_dispatch
            WHERE borrower=? AND loan=? AND claim_at IS NULL) RETURNING job_id""",
            (borrower, loan),
        ).fetchall()
        for jid in sorted({r["job_id"] for r in jobs if r["job_id"]}):
            refresh_job(db, jid)


def fingerprint(tpl):
    return digest([tpl["subject"], tpl["body"]]) if tpl and tpl["enabled"] else ""


def remember(db, rid, recipient, group):
    db.execute(
        """INSERT INTO email_dispatch(record_id,contact_id,borrower,loan,fingerprint,evidence,valid_until)
        VALUES(?,?,?,?,?,?,?)""",
        (
            rid,
            recipient["contact_id"],
            recipient["borrower"],
            recipient["loan"],
            group,
            recipient["evidence"],
            now() + timedelta(hours=1),
        ),
    )


def claim(db, rid, addr, cfg, tpl):
    """A durable final boundary. Caller commits before handing the message to SMTP."""
    addr = addr.strip().lower()
    lock(db, addr)
    identity = db.execute(
        "SELECT borrower,loan FROM email_dispatch WHERE record_id=?", (rid,)
    ).fetchone()
    if identity and identity["borrower"]:
        lock(db, "loan:" + identity["borrower"] + ":" + identity["loan"])
    db.execute(
        """INSERT INTO email_dispatch(record_id,borrower,loan,fingerprint)
        VALUES(?,'','','') ON CONFLICT(record_id) DO NOTHING""",
        (rid,),
    )
    suffix = " FOR UPDATE" if db.db_type == "postgres" else ""
    d = db.execute("SELECT * FROM email_dispatch WHERE record_id=?" + suffix, (rid,)).fetchone()
    if d["claim_at"]:
        return "unknown"
    if (
        blocked(db, addr)
        or not db.execute(
            """SELECT 1 FROM email_records
            WHERE id=? AND status='pending' AND lower(recipient_email)=?""",
            (rid, addr),
        ).fetchone()
    ):
        return "suppressed"
    stamp = now()
    if strict(cfg) or d["contact_id"] is not None:
        if (
            held(addr)
            or not db.execute(
                "SELECT 1 FROM email_dispatch WHERE record_id=? AND valid_until>?", (rid, stamp)
            ).fetchone()
        ):
            return "suppressed"
        if not strict(cfg):
            return "suppressed"
        if not ready(db, cfg):
            return "deferred"
        grant = permission(db, d["contact_id"], addr)
        if (
            not grant
            or grant["evidence"] != d["evidence"]
            or not d["fingerprint"]
            or fingerprint(tpl) != d["fingerprint"]
            or grant["loan"] != d["loan"]
            or grant["borrower"] != d["borrower"]
            or not db.execute(
                "SELECT 1 FROM contacts WHERE id=? AND lower(trim(email))=?", (d["contact_id"], addr)
            ).fetchone()
        ):
            return "suppressed"
        # Reserve both keys in one transaction. Roll back both on either conflict.
        for key in ("email:" + addr, "borrower:" + d["borrower"]):
            if not db.execute(
                """INSERT INTO email_frequency(scope,last_at,record_id) VALUES(?,?,?)
                ON CONFLICT(scope) DO UPDATE SET last_at=excluded.last_at,record_id=excluded.record_id
                WHERE email_frequency.record_id=excluded.record_id OR email_frequency.last_at<=?""",
                (key, stamp, rid, stamp - timedelta(hours=24)),
            ).rowcount:
                return "suppressed"
    db.execute("UPDATE email_dispatch SET claim_at=? WHERE record_id=?", (stamp, rid))
    return "claimed"


def suppression_pages(client):
    params = {"PageSize": 400}
    seen = set()
    while True:
        page = client.list_suppressed_destinations(**params)
        yield page
        token = page.get("NextToken")
        if not token:
            return
        if token in seen:
            raise ValueError("Repeated SES continuation token")
        seen.add(token)
        params["NextToken"] = token


def destinations_ready(client):
    config = client.get_configuration_set_event_destinations(
        ConfigurationSetName=os.environ["SES_CONFIGURATION_SET"].strip()
    )
    events = set()
    for destination in config["EventDestinations"]:
        if (
            destination.get("Enabled")
            and destination.get("SnsDestination", {}).get("TopicArn") in trusted_topics()
        ):
            events.update(destination["MatchingEventTypes"])
    return {"BOUNCE", "COMPLAINT", "SEND", "DELIVERY"} <= events


def sync(db, client):
    """Paginated additive reconciliation. Only a completed pass refreshes readiness."""
    stamp = now()

    def mark(value, count):
        db.execute(
            """INSERT INTO email_guard_sync(scope,checked_at,state,scanned) VALUES(?,?,?,?)
            ON CONFLICT(scope) DO UPDATE SET checked_at=excluded.checked_at,state=excluded.state,
            scanned=excluded.scanned WHERE excluded.checked_at>=email_guard_sync.checked_at""",
            (scope(), stamp, value, count),
        )
        db.commit()

    total = 0
    try:
        status = client.get_account()
        state = (
            status.get("EnforcementStatus", "UNKNOWN") if status.get("SendingEnabled") else "DISABLED"
        )
        if state != "HEALTHY":
            mark(state, 0)
        for page in suppression_pages(client):
            items = page["SuppressedDestinationSummaries"]
            if not items:
                continue
            keys = {
                (
                    item["EmailAddress"].strip().lower(),
                    "complaint" if item["Reason"] == "COMPLAINT" else "account",
                )
                for item in items
            }
            ph = ",".join("?" for _ in keys)
            found = db.execute(
                f"SELECT email,reason FROM email_recipient_blocks WHERE email IN ({ph})",
                [addr for addr, _ in keys],
            ).fetchall()
            for email, reason in sorted(keys - {(r["email"], r["reason"]) for r in found}):
                if not email:
                    raise ValueError("Empty address")
                add_block(db, email, reason)
                db.commit()
            total += len(items)
            db.commit()
        if state == "HEALTHY" and not destinations_ready(client):
            state = "FEEDBACK_DISABLED"
        mark(state, total)
        return state, total
    except Exception:
        db.rollback()
        mark("ERROR", total)
        raise
