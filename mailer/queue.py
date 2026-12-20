import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import mail_guard
from database.locks import job_lock


def install(app, deps, config, feedback):
    _contact_scope_for_group = deps._contact_scope_for_group
    _contact_visible_where = deps._contact_visible_where
    _job_wait = deps._job_wait
    get_db = deps.get_db
    EMAIL_PAUSED = config.EMAIL_PAUSED
    EMAIL_RE = config.EMAIL_RE
    _app_senders_map = config._app_senders_map
    _test_recipient_allowed = config._test_recipient_allowed
    _unsub_url = feedback._unsub_url
    email_paused = config.email_paused
    get_email_config = config.get_email_config
    get_email_fixed_template = config.get_email_fixed_template
    is_email_configured = config.is_email_configured

    def _apply_unsub_headers(msg, sender_email, to_email, body_html):
        """Add RFC 8058 one-click unsubscribe headers + a visible footer link.
    Returns the (possibly extended) body_html; no-op when the public base URL
    is unknown. Shared by the bulk worker (_build_email_message) and the
    config-page test send (send_email_via_smtp) so both emit exactly the
    headers Gmail checks."""
        unsub = _unsub_url(to_email)
        if not unsub:
            return body_html
        msg['List-Unsubscribe'] = f'<{unsub}>' + (f', <mailto:{sender_email}?subject=unsubscribe>' if sender_email else '')
        msg['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'
        return (body_html or '') + (
            '<p style="font-size:12px;color:#888;margin-top:24px;">'
            'Si no deseas recibir mas correos, puedes '
            f'<a href="{unsub}">cancelar la suscripcion aqui</a>.</p>')


    def send_email_via_smtp(cfg, to_email, subject, body_html, from_email=None, from_name=None):
        """Send one email through SMTP. Raises on failure. Returns (ok, error).

    from_email/from_name optionally override the configured default sender
    (used when testing a per-APP sender address)."""
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        sender_name = (from_name if from_name is not None else (cfg.get('from_name') or '')).strip()
        sender_email = (from_email or cfg.get('from_email') or '').strip()
        msg['From'] = f'{sender_name} <{sender_email}>' if sender_name else sender_email
        msg['To'] = to_email
        msg['Subject'] = subject
        # Same RFC 8058 one-click unsubscribe headers as bulk sends, so the config
        # page test button verifies exactly what Gmail checks.
        body_html = _apply_unsub_headers(msg, sender_email, to_email, body_html)
        # SES Configuration Set tag, mirroring bulk sends (see _build_email_message).
        ses_cfg = (os.environ.get('SES_CONFIGURATION_SET') or '').strip()
        ses_host = (cfg.get('host') or '').strip().lower()
        if ses_cfg and ('amazonses.com' in ses_host or ses_host.startswith('email-smtp')):
            msg['X-SES-CONFIGURATION-SET'] = ses_cfg
        # Plain text fallback: strip tags minimally.
        plain = re.sub(r'<br\s*/?>', '\n', body_html or '')
        plain = re.sub(r'</p\s*>', '\n', plain, flags=re.I)
        plain = re.sub(r'<[^>]+>', '', plain)
        msg.set_content(plain.strip() or body_html or '')
        msg.add_alternative(body_html or '', subtype='html')

        host = cfg['host'].strip()
        port = int(cfg.get('port') or 587)
        use_ssl = bool(cfg.get('use_ssl'))
        use_tls = bool(cfg.get('use_tls'))
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=25)
        else:
            server = smtplib.SMTP(host, port, timeout=25)
        try:
            server.ehlo()
            if use_tls and not use_ssl:
                server.starttls()
                server.ehlo()
            server.login(cfg['username'].strip(), cfg.get('password') or '')
            if email_paused(get_email_config()):
                raise RuntimeError(EMAIL_PAUSED)
            if not _test_recipient_allowed(cfg,to_email):
                raise RuntimeError('Destinatario de prueba no permitido')
            server.send_message(msg)
        finally:
            try:
                server.quit()
            except Exception:
                pass
        return True, ''


    def _email_html_body(plain):
        """Turn plain-text-with-vars into a simple styled HTML email."""
        esc = (plain or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        esc = esc.replace('\n', '<br>')
        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
            'color:#1E293B;line-height:1.6;">' + esc + '</div>'
        )


    def _resolve_email_send_targets(user, mode, contact_ids, group_id):
        """Resolve bulk-email targets (contacts with a valid, deduped email).

    Shared by /api/email/send and /api/email/sender-preview so both always see
    the exact same recipient set. Returns (targets, None) or (None, (msg, code));
    targets is a list of (contact dict, email)."""
        db = get_db()
        if mode == 'group' and group_id:
            where, params = _contact_scope_for_group('c', user['id'], user['role'], group_id)
            rows = db.execute(
                f"SELECT c.id, c.name, c.phone, c.email, c.app_name, c.amount, c.discount_amount, c.payment_link, c.notes, c.remark, c.created_by "
                f"FROM contacts c WHERE c.group_id=? AND COALESCE(c.email,'')<>'' AND {where}",
                [int(group_id)] + params
            ).fetchall()
        else:
            if not isinstance(contact_ids, list) or not contact_ids:
                return None, ('Selecciona al menos un contacto con correo', 400)
            where, params = _contact_visible_where('c')
            ph = ','.join(['?'] * len(contact_ids))
            rows = db.execute(
                f"SELECT c.id, c.name, c.phone, c.email, c.app_name, c.amount, c.discount_amount, c.payment_link, c.notes, c.remark, c.created_by "
                f"FROM contacts c WHERE c.id IN ({ph}) AND COALESCE(c.email,'')<>'' AND {where}",
                [int(x) for x in contact_ids] + params
            ).fetchall()

        targets = []
        seen = set()
        for r in rows:
            email = (r['email'] or '').strip()
            if not EMAIL_RE.match(email) or email.lower() in seen:
                continue
            seen.add(email.lower())
            targets.append((dict(r), email))
        if not targets:
            return None, ('Ningun contacto valido con correo electronico', 400)
        return targets, None


    def _make_email_sender_resolver(db, user, cfg):
        """Per-contact From-address resolver, shared by /api/email/send (enqueue)
    and /api/email/sender-preview so the preview always matches the real send.

    Precedence per contact: the contact-owner team's APP mapping -> the global
    (NULL-team) APP mapping -> the SMTP default From."""
        global_senders = _app_senders_map(None)
        team_cache = {}

        def _owner_team(owner_id):
            """Team-unit id that owns a contact: the team_admin's own id for any
        contact in their team. None => no team (only global mappings apply)."""
            if user['role'] == 'admin':
                # Admin-owned contacts have no team; only global applies.
                if owner_id is None:
                    return None
                if owner_id in team_cache:
                    return team_cache[owner_id]
                # A member owner's unit is their team_creator_id; a team_admin
                # owner IS the unit root (team_creator_id NULL) -> their own id.
                own = db.execute(
                    "SELECT team_creator_id FROM users WHERE id=?", (owner_id,)
                ).fetchone()
                tid = (own['team_creator_id'] or owner_id) if own else None
                team_cache[owner_id] = tid
                return tid
            if user['role'] == 'team_admin':
                return user['id']
            # Member/custom role: mappings are keyed by their leader's team id —
            # NOT the member's own id.
            return user.get('team_creator_id')

        def resolve_sender(c):
            key = (c.get('app_name') or '').strip().lower()
            if key:
                team = _owner_team(c.get('created_by'))
                if team is not None:
                    team_map = _app_senders_map(team)
                    if key in team_map:
                        return team_map[key]['from_email'], team_map[key]['from_name']
                if key in global_senders:
                    return global_senders[key]['from_email'], global_senders[key]['from_name']
            if cfg:
                return ((cfg.get('from_email') or '').strip(), (cfg.get('from_name') or '').strip())
            return '', ''

        return resolve_sender


    def _email_job_dict(row):
        d = dict(row)
        d['processed'] = (d['sent'] or 0) + (d['failed'] or 0) + (d['suppressed'] or 0)
        deliverable = max(0, (d['total'] or 0) - (d['suppressed'] or 0))
        d['progress'] = round(100.0 * ((d['sent'] or 0) + (d['failed'] or 0)) / deliverable, 1) if deliverable else 100.0
        d['simulated'] = bool(d['simulated'])
        return d


    # ----- Background email queue worker ---------------------------------------
    EMAIL_QUEUE_LOCK_ID = 73190452


    EMAIL_QUEUE_POLL_SECONDS = int(os.environ.get('EMAIL_QUEUE_POLL_SECONDS', '10') or 10)


    EMAIL_WORKERS = max(1, int(os.environ.get('EMAIL_WORKERS', '4') or 4))


    EMAIL_MAX_ATTEMPTS = max(1, int(os.environ.get('EMAIL_MAX_ATTEMPTS', '3') or 3))


    # Conservative global send rate (emails/second) shared across the thread pool.
    EMAIL_RATE_PER_SEC = max(1, int(os.environ.get('EMAIL_RATE_PER_SEC', '12') or 12))


    class _PersistentSmtp:
        """One authenticated SMTP connection reused across many messages, with
    no automatic replay after an ambiguous SMTP result."""
        def __init__(self, cfg):
            import smtplib
            self._smtplib = smtplib
            self.cfg = cfg
            self.server = None

        def _connect(self):
            cfg = self.cfg
            if cfg.get('use_ssl'):
                server = self._smtplib.SMTP_SSL(cfg['host'].strip(), int(cfg.get('port') or 465), timeout=30)
            else:
                server = self._smtplib.SMTP(cfg['host'].strip(), int(cfg.get('port') or 587), timeout=30)
            server.ehlo()
            if cfg.get('use_tls') and not cfg.get('use_ssl'):
                server.starttls()
                server.ehlo()
            server.login(cfg['username'].strip(), cfg.get('password') or '')
            self.server = server

        # Bound simultaneous short-lived status reads to one loan per process.
        _status_lock = threading.Lock()

        def _still_active(self):
            # A pause can occur during rate limiting, login or reconnect.
            # Do not share the queue coordinator's connection between threads.
            try:
                with self._status_lock, app.app_context():
                    current = get_email_config()
                    return is_email_configured(current) and current['updated_at'] == self.cfg['updated_at']
            except Exception:
                app.logger.exception('SMTP state unavailable, deferring delivery')
                return False

        def send(self, msg, rid, addr):
            if self.server is None:
                if not self._still_active():
                    return 'deferred'
                self._connect()
            with self._status_lock, app.app_context():
                db = get_db()
                current = get_email_config()
                if not is_email_configured(current) or current['updated_at'] != self.cfg['updated_at']:
                    return 'deferred'
                operator = db.execute(
                    "SELECT b.settings FROM email_records r JOIN business_access b ON b.uid=r.created_by "
                    "WHERE r.id=?", (rid,)).fetchone()
                if operator and json.loads(operator['settings']).get('mail') is False:
                    return 'suppressed'
                decision = mail_guard.claim(db, rid, addr, current, get_email_fixed_template())
                if decision != 'claimed':
                    db.rollback()
                    return decision
                db.commit()
            # The peer may have accepted DATA even when the final ACK was lost.
            # Never reconnect and resubmit an ambiguous delivery.
            try:
                self.server.send_message(msg)
            except (self._smtplib.SMTPDataError, self._smtplib.SMTPRecipientsRefused) as exc:
                # Apply explicit mailbox/policy rejects immediately, even without SNS.
                if isinstance(exc, self._smtplib.SMTPRecipientsRefused):
                    code, detail = next(iter(exc.recipients.values()), (0, b''))
                else:
                    code, detail = exc.smtp_code, exc.smtp_error
                if 500 <= code < 600:
                    diagnostic = str(detail).upper()
                    reason = None
                    if 'HM08' in diagnostic or '5.7.1' in diagnostic:
                        reason = mail_guard.reason_for('Bounce', {}, diagnostic)
                    elif '5.1.1' in diagnostic:
                        reason = 'bounce'
                    elif '5.2.2' in diagnostic:
                        reason = 'full'
                    if reason:
                        with app.app_context():
                            db = get_db()
                            mail_guard.add_block(db, addr.strip().lower(), reason)
                            db.commit()
                raise
            return 'sent'

        def close(self):
            if self.server is not None:
                try:
                    self.server.quit()
                except Exception:
                    pass
                self.server = None


    def _build_email_message(cfg, to_email, subject, body_html, from_email=None, from_name=None):
        from email.message import EmailMessage
        msg = EmailMessage()
        # Per-record From (APP-specific mailbox); fall back to the global SMTP config.
        sender_email = (from_email or cfg.get('from_email') or '').strip()
        sender_name = (from_name if from_name is not None else (cfg.get('from_name') or '')).strip()
        msg['From'] = f'{sender_name} <{sender_email}>' if sender_name else sender_email
        msg['To'] = to_email
        msg['Subject'] = subject
        # One-click unsubscribe (RFC 8058): Gmail/Yahoo REQUIRE it for bulk
        # senders since 2024 and its absence is a strong spam signal for any
        # volume. Both the header and a visible footer link are added.
        body_html = _apply_unsub_headers(msg, sender_email, to_email, body_html)
        # SES Configuration Set: when sending through SES SMTP and a configuration
        # set name is configured, tag the message so SES emits Bounce/Complaint
        # events to the linked SNS topic (which our /api/email/sns/callback auto-
        # suppresses bad addresses). Only applied for SES hosts to avoid leaking a
        # meaningless header to third-party SMTP relays.
        ses_cfg = (os.environ.get('SES_CONFIGURATION_SET') or '').strip()
        ses_host = (cfg.get('host') or '').strip().lower()
        if ses_cfg and ('amazonses.com' in ses_host or ses_host.startswith('email-smtp')):
            msg['X-SES-CONFIGURATION-SET'] = ses_cfg
        # SES VERP-style envelope for bounce attribution via the From address;
        # plain = minimal text fallback.
        plain = re.sub(r'<br\s*/?>', '\n', body_html or '')
        plain = re.sub(r'</p\s*>', '\n', plain, flags=re.I)
        plain = re.sub(r'<[^>]+>', '', plain)
        msg.set_content(plain.strip() or body_html or '')
        msg.add_alternative(body_html or '', subtype='html')
        return msg


    def _process_email_queue_once():
        """Send one batch of pending emails under the cross-worker advisory lock.
    Uses a small thread pool, each thread holds its own persistent SMTP
    connection. Returns number of records processed."""
        db = get_db()
        with job_lock(db, EMAIL_QUEUE_LOCK_ID, 'email_queue') as acquired:
            if not acquired:
                return 0
            return _process_locked_emails(db)


    def _process_locked_emails(db):
        try:
            cfg = get_email_config()
            if not is_email_configured(cfg):
                return 0
            # _still_active checks the same config revision before SMTP submission.
            billed_micros = round(float(cfg['unit_price'] or 0) * 1000000)
            if mail_guard.strict(cfg) and not mail_guard.ready(db,cfg):
                return 0
            pending = db.execute(
                "SELECT r.id, r.job_id, r.created_by, r.recipient_email, r.subject, r.body, r.from_email, r.sender_display_name, r.attempts, "
                "CASE WHEN s.email IS NOT NULL THEN 1 ELSE 0 END AS blocked "
                "FROM email_records r "
                "LEFT JOIN email_suppressions s ON LOWER(s.email) = LOWER(r.recipient_email) "
                "LEFT JOIN email_dispatch d ON d.record_id=r.id "
                "WHERE r.status='pending' AND (d.retry_at IS NULL OR d.retry_at<=?) ORDER BY r.id LIMIT 200",
                (mail_guard.now(),)
            ).fetchall()
            if not pending:
                return 0
            # System-level hard block: never send to a blacklisted address, even if
            # it was suppressed (bounce/complaint) AFTER this job was enqueued. Flip
            # these rows to 'suppressed' up front so they are not handed to SMTP.
            blocked_rows = [r for r in pending if r['blocked']]
            if blocked_rows:
                for r in blocked_rows:
                    db.execute(
                        "UPDATE email_records SET status='suppressed', "
                        "error_msg='Direccion en lista negra (queja/rebote)' WHERE id=? AND status='pending'",
                        (r['id'],))
            revoked = {r['uid'] for r in db.execute('SELECT uid,settings FROM business_access').fetchall()
                       if json.loads(r['settings']).get('mail') is False}
            to_send = []
            for r in pending:
                if r['blocked']:
                    continue
                if r['created_by'] in revoked:
                    db.execute("UPDATE email_records SET status='failed', error_msg='Permiso de correo retirado' "
                               "WHERE id=? AND status='pending'", (r['id'],))
                else:
                    to_send.append(r)
            sendable = to_send
            # Mark job as processing.
            db.execute("UPDATE email_jobs SET status='processing', started_at=COALESCE(started_at, ?) "
                       "WHERE status='queued' AND job_id IN (" + ','.join('?' for _ in pending) + ")",
                       [datetime.utcnow()] + [r['job_id'] for r in pending])
            db.commit()

            import threading
            from concurrent.futures import ThreadPoolExecutor
            rate_interval = 1.0 / EMAIL_RATE_PER_SEC
            gate = threading.Lock()
            next_slot = [time.time()]
            local = threading.local()
            transports = []

            def get_smtp():
                if not hasattr(local, 'smtp'):
                    local.smtp = _PersistentSmtp(cfg)
                    transports.append(local.smtp)
                return local.smtp

            def deliver(rec):
                rid = rec['id']
                to_email = rec['recipient_email']
                subject = rec['subject']
                html = rec['body']
                attempts = rec['attempts'] or 0
                from_email = (rec['from_email'] or '').strip() or cfg['from_email'].strip()
                from_name = rec['sender_display_name']
                # Simple global rate limiter (token start-time spacing).
                with gate:
                    now = time.time()
                    wait = next_slot[0] - now
                    if wait > 0:
                        time.sleep(wait)
                    next_slot[0] = max(now, next_slot[0]) + rate_interval
                import smtplib
                smtp = get_smtp()
                try:
                    msg = _build_email_message(cfg, to_email, subject, html,
                                               from_email=from_email, from_name=from_name)
                    if msg.get('X-SES-CONFIGURATION-SET'):
                        msg['X-SES-MESSAGE-TAGS'] = 'platform_record=' + str(rid)
                    decision = smtp.send(msg,rid,to_email)
                    if decision == 'unknown':
                        return rid, 'failed', 'Resultado SMTP desconocido: revisar antes de reenviar', attempts
                    return rid, decision, '', attempts + int(decision=='sent')
                except Exception as exc:
                    smtp.close()
                    code = getattr(exc,'smtp_code',0)
                    if isinstance(exc,smtplib.SMTPRecipientsRefused):
                        code = next(iter(exc.recipients.values()),(0,))[0]
                    nxt = attempts+1
                    retry = 400<=code<500 and nxt<EMAIL_MAX_ATTEMPTS
                    err = ('SMTP '+str(code)) if code else 'Resultado desconocido: revisar antes de reenviar'
                    app.logger.warning('mail dispatch record=%s error=%s code=%s',rid,type(exc).__name__,code)
                    return rid, 'pending' if retry else 'failed', err, nxt

            results = []
            try:
                with ThreadPoolExecutor(max_workers=deps.email_workers()) as ex:
                    for r in ex.map(deliver, sendable):
                        if r[1] != 'deferred':
                            results.append(r)
            finally:
                for transport in transports:
                    transport.close()

            now = datetime.utcnow()
            sent = failed = 0
            for rid, status, err, att in results:
                if status == 'sent':
                    db.execute("UPDATE email_records SET status='sent', error_msg='', attempts=?, sent_at=?, "
                               "billed_micros=? WHERE id=? AND status='pending'",
                               (att, now, billed_micros, rid))
                    sent += 1
                elif status == 'failed':
                    db.execute("UPDATE email_records SET status='failed', error_msg=?, attempts=? WHERE id=? AND status='pending'",
                               (err, att, rid))
                    failed += 1
                elif status == 'suppressed':
                    db.execute("UPDATE email_records SET status='suppressed', error_msg=? WHERE id=? AND status='pending'",
                               ('Bloqueado por politica de envio',rid))
                else:
                    retry_at = now + timedelta(minutes=min(60,2 ** min(att,6)))
                    db.execute("UPDATE email_dispatch SET claim_at=NULL, retry_at=? WHERE record_id=?", (retry_at,rid))
                    db.execute("UPDATE email_records SET error_msg=?, attempts=? WHERE id=? AND status='pending'",
                               (err,att,rid))
            # Roll up counters for every affected job (native ? placeholders are
            # translated to %s for PostgreSQL by the wrapper).
            for jid in sorted({r['job_id'] for r in pending if r['job_id']}):
                mail_guard.refresh_job(db,jid)
            db.commit()
            return len(results)
        except Exception:
            db.rollback()
            raise


    def email_queue_loop(stop=None):
        """Background tick: drain the pending email queue. Only one gunicorn
    worker runs it at a time via the EMAIL_QUEUE_LOCK advisory lock."""
        while not _job_wait(stop, EMAIL_QUEUE_POLL_SECONDS):
            try:
                with app.app_context():
                    _process_email_queue_once()
            except Exception as e:
                app.logger.warning(f"[email-queue] loop error: {e}")

    return SimpleNamespace(
        EMAIL_MAX_ATTEMPTS=EMAIL_MAX_ATTEMPTS,
        EMAIL_QUEUE_LOCK_ID=EMAIL_QUEUE_LOCK_ID,
        EMAIL_QUEUE_POLL_SECONDS=EMAIL_QUEUE_POLL_SECONDS,
        EMAIL_RATE_PER_SEC=EMAIL_RATE_PER_SEC,
        EMAIL_WORKERS=EMAIL_WORKERS,
        _PersistentSmtp=_PersistentSmtp,
        _build_email_message=_build_email_message,
        _email_html_body=_email_html_body,
        _email_job_dict=_email_job_dict,
        _make_email_sender_resolver=_make_email_sender_resolver,
        _process_email_queue_once=_process_email_queue_once,
        _process_locked_emails=_process_locked_emails,
        _resolve_email_send_targets=_resolve_email_send_targets,
        email_queue_loop=email_queue_loop,
        send_email_via_smtp=send_email_via_smtp,
    )
