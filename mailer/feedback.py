import hashlib
import re
from datetime import datetime
from types import SimpleNamespace

from flask import jsonify

import mail_guard


def install(app, deps, config):
    _short_link_base = deps._short_link_base
    get_db = deps.get_db
    EMAIL_RE = config.EMAIL_RE
    _email_scope_where = config._email_scope_where

    def _unsub_signature(email: str) -> str:
        """HMAC signature for unsubscribe links — blocks suppressing arbitrary
    addresses by guessing the URL."""
        import hmac
        return hmac.new(app.secret_key.encode(), (email or '').strip().lower().encode(),
                        hashlib.sha256).hexdigest()[:20]


    def _unsub_url(email: str) -> str:
        """Absolute one-click unsubscribe URL for a recipient. '' when the public
    base URL is unknown (no SHORT_LINK_BASE_URL env and no request context)."""
        base = _short_link_base()
        email = (email or '').strip().lower()
        if not base or not email:
            return ''
        token = _unsub_cipher().encrypt(email.encode()).decode()
        return f"{base}/api/email/unsubscribe?t={token}"


    def _unsub_cipher():
        import base64
        from cryptography.fernet import Fernet
        key = hashlib.sha256(b'unsubscribe-v1\0' + app.secret_key.encode()).digest()
        return Fernet(base64.urlsafe_b64encode(key))


    # ----- Suppression list (SES bounces/complaints) + SNS webhook -------------
    def _add_suppression(email, reason, detail=''):
        email = (email or '').strip().lower()
        if not email or not EMAIL_RE.match(email):
            return False
        db = get_db()
        try:
            mail_guard.lock(db,email)
            db.execute(
                "INSERT INTO email_suppressions (email, reason, detail, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT(email) DO NOTHING",
                (email, reason, (detail or '')[:500], datetime.utcnow())
            )
            mail_guard.add_block(db,email,reason)
            db.commit()
            return True
        except Exception:
            db.rollback()
            app.logger.exception('Failed to persist mail suppression')
            return False


    def _parse_inbound_email(raw_mime):
        """Parse a raw RFC-822 message (str or bytes) delivered by SES inbound via
    SNS 'content'. Return a dict with sender email/name, recipient, subject,
    body (plain preferred, simple HTML fallback), message_id."""
        from email import message_from_bytes, message_from_string
        from email.utils import parseaddr, getaddresses

        if isinstance(raw_mime, bytes):
            em = message_from_bytes(raw_mime)
        else:
            em = message_from_string(raw_mime)

        sname, saddr = parseaddr(em.get('From', ''))
        to_list = [a for _, a in getaddresses(em.get_all('To', []) or []) if a]
        rcpt = to_list[0] if to_list else ''
        subject = em.get('Subject', '') or ''
        try:
            from email.header import decode_header, make_header
            subject = str(make_header(decode_header(subject)))
        except Exception:
            pass
        message_id = (em.get('Message-ID') or '').strip()

        plain_parts, html_parts = [], []

        def decode_part(part):
            try:
                payload = part.get_payload(decode=True)
                if payload is None:
                    return ''
                charset = part.get_content_charset() or 'utf-8'
                return payload.decode(charset, errors='replace')
            except Exception:
                return ''

        if em.is_multipart():
            for part in em.walk():
                ctype = part.get_content_type()
                disp = (part.get('Content-Disposition') or '').lower()
                if 'attachment' in disp:
                    continue
                if ctype == 'text/plain':
                    plain_parts.append(decode_part(part))
                elif ctype == 'text/html':
                    html_parts.append(decode_part(part))
        else:
            if em.get_content_type() == 'text/html':
                html_parts.append(decode_part(em))
            else:
                plain_parts.append(decode_part(em))

        if plain_parts:
            body = '\n'.join(p for p in plain_parts if p is not None)
        elif html_parts:
            html = '\n'.join(h for h in html_parts if h)
            body = re.sub(r'<\s*br\s*/?\s*>', '\n', html, flags=re.I)
            body = re.sub(r'</\s*p\s*>', '\n', body, flags=re.I)
            body = re.sub(r'<[^>]+>', '', body)
        else:
            body = ''
        body = body.strip()

        return {
            'human_reply': bool(
                (em.get('In-Reply-To') or em.get('References')) and body
                and len(em.get_all('From', [])) == 1
                and em.get('Auto-Submitted', 'no').strip().lower() == 'no'
                and em.get('Precedence', '').lower() not in ('bulk', 'list', 'junk')
                and not any(em.get(h) for h in ('List-Id', 'X-Autoreply', 'X-Autorespond'))
                and em.get_content_type() != 'multipart/report'
                and em.get('Return-Path', '').strip() != '<>'
                and not saddr.lower().startswith(('mailer-daemon@', 'postmaster@'))
            ),
            'sender_email': (saddr or '').strip(),
            'sender_name': (sname or '').strip(),
            'recipient_email': rcpt.strip(),
            'subject': subject.strip(),
            'body': body,
            'message_id': message_id,
        }


    def _store_email_reply(db, info, verified=None):
        """Insert one inbound reply, correlating to the most recent outbound record
    from this sender and inheriting its owner scope. Idempotent by message_id.

    With per-APP sender addresses, the reply's To (the mailbox the customer wrote
    back to) pins the exact outbound record — and therefore the account that sent
    it — by matching email_records.from_email. A recipient-only fallback keeps
    legacy/single-sender rows working. Returns the new row id, or None if it was
    a duplicate."""
        sender = info['sender_email'].lower()
        if not sender:
            return None
        mail_guard.lock(db, sender)
        if info['message_id']:
            dup = db.execute(
                "SELECT id FROM email_replies WHERE message_id=?",
                (info['message_id'],)).fetchone()
            if dup:
                return None
        # Priority: the mailbox the customer replied TO matches our outgoing From,
        # so the reply is attributed to the exact account that sent that email.
        to_lower = (info.get('recipient_email') or '').strip().lower()
        orig = None
        if to_lower:
            orig = db.execute(
                "SELECT id, created_by, app_name FROM email_records "
                "WHERE LOWER(from_email)=? AND LOWER(recipient_email)=? "
                "ORDER BY id DESC LIMIT 1",
                (to_lower, sender)).fetchone()
        if not orig:
            # Fallback: single global sender / legacy rows with empty from_email.
            orig = db.execute(
                "SELECT id, created_by, app_name FROM email_records "
                "WHERE LOWER(recipient_email)=? ORDER BY id DESC LIMIT 1",
                (sender,)).fetchone()
        original_record_id = orig['id'] if orig else None
        created_by = orig['created_by'] if orig else None
        orig_app = (orig['app_name'] or '') if orig else ''
        # Auto-link the contact whose email matches the reply sender. Order of
        # preference: (1) same app as the original outbound email AND owned by the
        # same account that sent it, (2) same app, (3) same owner, (4) most recent.
        contact_id = None
        if sender:
            cands = db.execute(
                "SELECT id, created_by, app_name FROM contacts WHERE LOWER(email)=? AND email<>'' "
                "ORDER BY id DESC",
                (sender,)).fetchall()
            if cands:
                def _same_app(c):
                    return (c['app_name'] or '') == orig_app
                for c in cands:
                    if _same_app(c) and created_by is not None and c['created_by'] == created_by:
                        contact_id = c['id']
                        break
                if contact_id is None:
                    for c in cands:
                        if _same_app(c):
                            contact_id = c['id']
                            break
                if contact_id is None:
                    for c in cands:
                        if created_by is not None and c['created_by'] == created_by:
                            contact_id = c['id']
                            break
                if contact_id is None:
                    contact_id = cands[0]['id']
        now = datetime.utcnow()
        cur = db.execute(
            "INSERT INTO email_replies (sender_email, sender_name, recipient_email, subject, body, "
            "original_record_id, created_by, contact_id, is_read, message_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
            (info['sender_email'], info['sender_name'], info['recipient_email'],
             info['subject'][:500], info['body'], original_record_id, created_by,
             contact_id, False, info['message_id'], now))
        rid = cur.fetchone()['id']
        if verified:
            mail_guard.register_reply(db, info, *verified)
        db.commit()
        return rid


    def _reply_visible_or_404(db, user, reply_id):
        """Return the reply row iff the current user may see it, else (None, error response)."""
        row = db.execute("SELECT * FROM email_replies WHERE id=?", (reply_id,)).fetchone()
        if not row:
            return None, (jsonify({'error': 'Respuesta no encontrada'}), 404)
        where, params = _email_scope_where(user, 'x')
        allowed = db.execute(
            f"SELECT 1 AS ok FROM email_replies x WHERE x.id=? AND {where}",
            [reply_id] + params).fetchone()
        if not allowed:
            return None, (jsonify({'error': 'No autorizado'}), 403)
        return row, None

    return SimpleNamespace(
        _add_suppression=_add_suppression,
        _parse_inbound_email=_parse_inbound_email,
        _reply_visible_or_404=_reply_visible_or_404,
        _store_email_reply=_store_email_reply,
        _unsub_cipher=_unsub_cipher,
        _unsub_signature=_unsub_signature,
        _unsub_url=_unsub_url,
    )
