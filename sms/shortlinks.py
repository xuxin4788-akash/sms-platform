from flask import g, request, redirect
import os
import secrets
from types import SimpleNamespace


def install(app, deps):
    get_db = deps.get_db

    SHORT_ALPHABET = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'


    def _short_code_for_url(url):
        """Derive a short code from the URL so the same long link reuses one code."""
        import hashlib
        import base64
        digest = hashlib.sha256(url.strip().encode('utf-8')).digest()
        num = int.from_bytes(digest[:8], 'big')
        code = ''
        while num > 0 and len(code) < 8:
            code += SHORT_ALPHABET[num % len(SHORT_ALPHABET)]
            num //= len(SHORT_ALPHABET)
        return (code or 'x0') + ('a' * (6 - len(code)) if len(code) < 6 else '')


    def _short_link_base():
        """Absolute base URL for short links. env overrides; else the request host."""
        override = (os.environ.get('SHORT_LINK_BASE_URL') or '').strip().rstrip('/')
        if override:
            return override
        try:
            return request.host_url.rstrip('/')
        except Exception:
            return ''


    def _random_short_code(length):
        """Cryptographically random collision-resistant short code (no 0/O/1/l/I)."""
        return ''.join(secrets.choice(SHORT_ALPHABET) for _ in range(length))


    def create_or_get_short_link(original_url, db=None, auto_commit=True):
        """Return a full short URL for an original http(s) link (reused if exists).

        P0-02: the send flows hold a row lock on the sender account across the whole
        request and must NOT release it early. The historical implementation called
        db.commit()/db.rollback() here, which COMMITTED the surrounding send
        transaction (releasing the lock) or rolled it back entirely — two concurrent
        sends with a payment link could both pass the quota check. New contract:
        - `db` = the caller's connection to JOIN its transaction (None → fresh
          request-scoped connection),
        - `auto_commit=False` keeps the caller's transaction open; the unique-key
          race on `code` is isolated with a SAVEPOINT so only this INSERT rewinds.

        P1 (collision / phantom codes):
        - The lookup reads `code, original_url`; a code already mapped to a
          DIFFERENT original_url is never reused (no cross-customer redirects).
        - Candidates: the deterministic URL-derived code first (historical codes
          stay valid), then cryptographically random 12-16 char codes on collision.
        - Bounded retries; on persistent failure the ORIGINAL url is returned
          (safe degradation) — never a code that does not exist in the table.
        """
        url = (original_url or '').strip()
        if not url or not url.lower().startswith(('http://', 'https://')):
            return url  # nothing to shorten
        base = deps._short_link_base()
        if not base:
            return url  # cannot build absolute link
        if db is None:
            db = get_db()
        try:
            # --- Candidate 1: deterministic code derived from the URL. ---
            candidate = _short_code_for_url(url)
            row = db.execute(
                "SELECT code, original_url FROM short_links WHERE code=?", (candidate,)
            ).fetchone()
            if row and row['original_url'] == url:
                return f"{base}/l/{row['code']}"
            if getattr(g, 'sms_dry_run', False):
                # No inserts during preview. A true collision is rechecked at commit.
                return f"{base}/l/{candidate if not row else 'x' * 12}"
            if not row:
                # Code free: try to insert it (unique race isolated by a SAVEPOINT).
                in_sp = False
                try:
                    db.execute("SAVEPOINT sp_shortlink")
                    in_sp = True
                except Exception:
                    in_sp = False
                try:
                    db.execute(
                        "INSERT INTO short_links (code, original_url, hit_count) VALUES (?, ?, 0)",
                        (candidate, url)
                    )
                    if in_sp:
                        try:
                            db.execute("RELEASE sp_shortlink")
                        except Exception:
                            pass
                    if auto_commit:
                        db.commit()
                    return f"{base}/l/{candidate}"
                except Exception:
                    # A concurrent request created this code while we were inserting.
                    if not in_sp:
                        # Without a savepoint the caller's transaction may be aborted;
                        # never keep issuing statements on it. Safe fallback: url.
                        app.logger.warning('[shortlink] unique conflict without savepoint; returning url as-is')
                        return url
                    try:
                        db.execute("ROLLBACK TO sp_shortlink")
                    except Exception:
                        pass
                    # Same URL may have been committed by the racing request.
                    r2 = db.execute(
                        "SELECT code FROM short_links WHERE original_url=?", (url,)
                    ).fetchone()
                    if r2:
                        if auto_commit:
                            db.commit()
                        return f"{base}/l/{r2['code']}"
                    # The deterministic code is genuinely taken by another URL: fall
                    # through to the random long-code path below.
            # --- Candidate 2+: random long codes (12-16 chars), bounded retries. ---
            for attempt in range(5):
                candidate = deps._random_short_code(12 + (attempt % 5))
                row = db.execute(
                    "SELECT code, original_url FROM short_links WHERE code=?", (candidate,)
                ).fetchone()
                if row:
                    if row['original_url'] == url:
                        return f"{base}/l/{row['code']}"
                    continue  # code occupied by a different URL -> try the next one
                in_sp = False
                try:
                    db.execute("SAVEPOINT sp_shortlink")
                    in_sp = True
                except Exception:
                    in_sp = False
                try:
                    db.execute(
                        "INSERT INTO short_links (code, original_url, hit_count) VALUES (?, ?, 0)",
                        (candidate, url)
                    )
                    if in_sp:
                        try:
                            db.execute("RELEASE sp_shortlink")
                        except Exception:
                            pass
                    if auto_commit:
                        db.commit()
                    return f"{base}/l/{candidate}"
                except Exception:
                    if not in_sp:
                        app.logger.warning('[shortlink] unique conflict without savepoint; returning url as-is')
                        return url
                    try:
                        db.execute("ROLLBACK TO sp_shortlink")
                    except Exception:
                        pass
                    # Race lost; loop retries with another random code.
            # Bounded attempts exhausted: never return a code that isn't in the table.
            app.logger.warning(
                '[shortlink] could not allocate a unique code for %s; returning original url (safe fallback)', url)
            return url
        except Exception as e:
            app.logger.warning(f"[shortlink] create failed: {e}")
            return url


    def shorten_payment_link(value, db=None, auto_commit=True):
        """Shorten only real http(s) links; pass through anything else."""
        v = (value or '').strip()
        if v.lower().startswith(('http://', 'https://')):
            return create_or_get_short_link(v, db=db, auto_commit=auto_commit)
        return v


    @app.route('/l/<code>', methods=['GET'])
    def short_link_redirect(code):
        """Public short-link redirect for payment/collection URLs sent in SMS."""
        from urllib.parse import urlparse
        db = get_db()
        clean = (code or '').strip().strip('/')
        try:
            row = db.execute(
                "SELECT original_url FROM short_links WHERE code=?", (clean,)
            ).fetchone()
        except Exception:
            row = None
        if not row:
            return "Enlace no valido", 404
        target = row['original_url'] if 'original_url' in row.keys() else row[0]
        # Only allow http(s) redirect targets to avoid open-redirect abuse.
        if not (target or '').lower().startswith(('http://', 'https://')):
            return "Enlace no valido", 400
        # Best-effort click counting; never block the redirect on it.
        try:
            db.execute(
                "UPDATE short_links SET hit_count = hit_count + 1, last_hit_at = "
                + ("NOW()" if db.db_type == 'postgres' else "datetime('now')")
                + " WHERE code=?",
                (clean,)
            )
            db.commit()
        except Exception:
            db.rollback()
        return redirect(target, code=302)

    return SimpleNamespace(
        SHORT_ALPHABET=SHORT_ALPHABET,
        _short_code_for_url=_short_code_for_url,
        _short_link_base=_short_link_base,
        _random_short_code=_random_short_code,
        create_or_get_short_link=create_or_get_short_link,
        shorten_payment_link=shorten_payment_link,
        short_link_redirect=short_link_redirect,
    )
