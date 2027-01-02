"""Point-in-time promise metrics. Only read already archived activity."""
import json
import re
from datetime import datetime, timedelta, timezone

import infinity_archive
from core.time_utils import VE_TZ


def _phone_digits_tail(phone):
    return re.sub(r'\D', '', str(phone or ''))[-10:]


def _utc_to_ve(ts):
    value = str(ts or '').strip()
    try:
        utc = datetime.strptime(value[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return value
    return utc.replace(tzinfo=timezone.utc).astimezone(VE_TZ).strftime('%Y-%m-%d %H:%M:%S')


def contact_keys(row):
    c = dict(row)
    value = c.get('next_follow_up_at')
    if isinstance(value, datetime):
        c['next_follow_up_at'] = value.strftime('%Y-%m-%d %H:%M:%S')
    elif isinstance(value, str) and value[19:20] == '.':
        c['next_follow_up_at'] = value[:19]
    c['_key'] = _phone_digits_tail(c.get('phone'))
    c['_email'] = (c.get('email') or '').strip().lower()
    return c


def quality_touches(db, routes, contacts, utc_now):
    """Match only the contact owner's activity. Never infer a CDR owner from a number."""
    phones, emails = set(), set()
    for c in contacts:
        if c['_key']:
            phones.add((c['created_by'], c['_key']))
        if c['_email']:
            emails.add((c['created_by'], c['_email']))
    last_phone, last_mail = {}, {}
    cutoff = (utc_now - timedelta(days=180)).isoformat(' ', timespec='seconds')
    until = utc_now.isoformat(' ', timespec='microseconds')

    def collect(cursor, keys, result, normalize):
        while (row := cursor.fetchone()) is not None:
            key = (row['uid'], normalize(row['destination']))
            if key in keys:
                result[key] = max(result.get(key, ''), _utc_to_ve(row['ts']))

    def matched(table, column, keys):
        # Only group destinations that can match an existing owner/contact.
        # Preserve Python's Unicode normalization: non-ASCII values use a
        # per-owner sentinel and are verified by collect() without SQL folding.
        join = ''
        args = [cutoff, until]
        if db.db_type == 'postgres':
            normalized = (
                "CASE WHEN translate(r.phone,'0123456789+','')='' THEN right(replace(r.phone,'+',''),10) "
                "ELSE right(regexp_replace(r.phone, '[^0-9]', '', 'g'), 10) END"
                if column == 'phone' else
                "lower(btrim(r.recipient_email, chr(32)||chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||"
                "chr(28)||chr(29)||chr(30)||chr(31)) COLLATE \"C\")"
            )
            wanted = keys | {(uid, '') for uid, _ in keys}
            join = f"""
            JOIN jsonb_to_recordset(?::jsonb) AS k(owner_id integer, destination_key text)
              ON k.owner_id=r.created_by AND k.destination_key =
                 CASE WHEN octet_length(r.{column})=length(r.{column})
                      THEN {normalized} ELSE '' END"""
            args.insert(0, json.dumps([dict(owner_id=u, destination_key=d) for u,d in wanted]))
        return db.execute(f"""SELECT r.created_by AS uid, r.{column} AS destination,
                 MAX(r.created_at) AS ts FROM {table} r {join}
                 WHERE r.created_at>=? AND r.created_at<? AND r.created_by IS NOT NULL
                 GROUP BY r.created_by,r.{column}""", args)

    if emails:
        collect(matched('email_records', 'recipient_email', emails), emails, last_mail,
                lambda value: (value or '').strip().lower())
    if phones:
        collect(matched('sms_attempts', 'phone', phones), phones, last_phone, _phone_digits_tail)
        dest = ("c.raw_json::jsonb->>'destnumber'" if db.db_type == 'postgres'
                else "json_extract(c.raw_json,'$.destnumber')")
        for cfg in routes:
            collect(db.execute(f"""SELECT c.account_id AS uid,{dest} AS destination,MAX(c.started_at) AS ts
                FROM infinity_cdr c JOIN infinity_progress p ON p.source=c.source AND p.country=c.country
                JOIN users u ON u.id=c.account_id AND u.team_creator_id=c.team_id
                WHERE c.source=? AND c.country=? AND c.binding='matched'
                AND TRIM(COALESCE(c.account_name,''))<>'' AND TRIM(COALESCE(c.team_name,''))<>''
                AND c.started_at>=p.first_start AND c.started_at<p.through_utc
                AND c.started_at>=? AND c.started_at<? GROUP BY c.account_id,{dest}""",
                    (infinity_archive.source(cfg), cfg['country'], cutoff, until)),
                    phones, last_phone, _phone_digits_tail)
    return last_phone, last_mail


def classify(db, routes, contacts, utc_now):
    """Use the same VE promise clock for the manager view and count-only export."""
    phones, mails = quality_touches(db, routes, contacts, utc_now)
    now = utc_now - timedelta(hours=4)
    now_s = now.strftime('%Y-%m-%d %H:%M:%S')
    for c in contacts:
        uid = c['created_by']
        touch = max(phones.get((uid, c['_key']), ''), mails.get((uid, c['_email']), ''))
        promise = c.get('next_follow_up_at') or ''
        delay = 0
        if not promise:
            bucket = 'no_promise'
        elif promise > now_s:
            bucket = 'upcoming'
        elif touch >= promise:
            bucket = 'promised_done'
        else:
            bucket = 'overdue'
            try:
                delay = (now - datetime.strptime(promise, '%Y-%m-%d %H:%M:%S')).days
            except ValueError:
                pass
        yield c, touch, bucket, delay


def _batches(member_ids):
    ids = list(member_ids)
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        yield batch, ','.join('?' for _ in batch)


def promise_condition(db):
    """PG stores a timestamp. SQLite also permits whitespace-only text."""
    if db.db_type == 'postgres':
        return 'next_follow_up_at IS NOT NULL'
    # SQLite trim() defaults to ASCII spaces only. Match Python str.strip().
    return ("next_follow_up_at IS NOT NULL AND trim(next_follow_up_at, "
            "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,"
            "8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)) <> ''")


def count_member_promises(db, member_ids):
    result = dict.fromkeys(member_ids, 0)
    for batch, placeholders in _batches(result):
        rows = db.execute(f"""SELECT created_by, COUNT(*) AS n FROM contacts
            WHERE created_by IN ({placeholders}) AND {promise_condition(db)}
            GROUP BY created_by""", batch).fetchall()
        for row in rows:
            result[row['created_by']] = row['n']
    return result


def list_member_promises(db, member_ids):
    """Return existing VE wall times, keeping duplicate times for distinct contacts."""
    result = {uid: [] for uid in member_ids}
    for batch, placeholders in _batches(result):
        rows = db.execute(f"""SELECT created_by, next_follow_up_at FROM contacts
            WHERE created_by IN ({placeholders}) AND {promise_condition(db)}""", batch).fetchall()
        for row in rows:
            stamp = row['next_follow_up_at']
            if isinstance(stamp, str):
                stamp = datetime.fromisoformat(stamp.strip())
            result[row['created_by']].append(stamp.strftime('%Y-%m-%d %H:%M:%S'))
    for times in result.values():
        times.sort()
    return result
