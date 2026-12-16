"""Read-only MX/PE release reconciliation. Run via python -B - in /app."""
import os
from datetime import datetime, timedelta
from decimal import Decimal as D

import psycopg2
from scripts.audit_settlement_windows import check, load_api

ROUTES = {1: ('mx', 4000), 4: ('pe', 10000)}
WATCH = (118, 457, 458, 459, 460, 461, 496)


def run(conn):
    api = load_api(conn)
    db = api.get_db()
    # The production release had completed its nginx reload by 21:55 UTC.
    fence = datetime.fromisoformat(os.getenv('CHECK_FROM_UTC', '2026-12-16T21:55:00'))
    with conn.cursor() as cur:
        cur.execute("""SELECT current_setting('transaction_read_only'),
            count(*)=1 AND bool_and(is_active IS FALSE), CURRENT_TIMESTAMP AT TIME ZONE 'UTC'
            FROM email_config""")
        ro, paused, now = cur.fetchone()
        check(ro == 'on' and paused, 'read-only / mail pause')
        check(fence <= now, 'cutover in future')
        first = (fence - timedelta(hours=4)).date()
        last = (now - timedelta(hours=4)).date()
        print('VE', first, last, 'snapshot UTC', now, 'mail paused, read only')
        cur.execute("""SELECT lower(country),unit_price*1000000 FROM sms_billing_prices
            WHERE is_active AND lower(country) IN ('mx','pe') ORDER BY 1""")
        check(cur.fetchall() == sorted(ROUTES.values()), 'MX/PE official prices')
        lo, hi = api.ve_day_utc_bounds(first.isoformat(), last.isoformat())
        cur.execute("""SELECT created_by,api_config_id,billing_country,billing_micros,
            count(*) FILTER (WHERE billed_segments>0), sum(billed_segments),
            count(*) FILTER (WHERE retry_index>0 AND billed_segments>0),
            count(*) FILTER (WHERE quota_at >= %s AND billed_segments>0),
            count(*) FILTER (WHERE billed_segments>0 AND status='delivered' AND dr_state=1)
            FROM sms_billed_attempts WHERE created_at >= %s AND created_at < %s
            AND COALESCE(api_msg,'') NOT LIKE '%%simulado%%'
            GROUP BY 1,2,3,4 ORDER BY 1,2""", (fence, lo, hi))
        rows = cur.fetchall()

    expected = {}
    totals = {k: [0, 0, 0, 0] for k in ROUTES}
    samples = set()
    for uid, channel, cc, micros, attempts, parts, retries, recent, delivered in rows:
        values = expected.setdefault(uid, [0, 0, 0, 0])
        values[0] += attempts
        values[1] += parts
        if micros is None:
            check(not cc and not (channel in ROUTES and recent), f'missing snapshot user {uid}')
            values[2] += parts
            if channel == 4:
                print('Legacy PE user', uid, 'attempts/segments/archived', attempts, parts, retries)
            continue
        check(ROUTES.get(channel) == (cc, micros), f'channel {channel} rate user {uid}')
        values[3] += parts * ROUTES[channel][1]
        for i, n in enumerate((attempts, parts, retries, delivered)):
            totals[channel][i] += n
        if channel == 4 and parts:
            samples.add(uid)
            print('New PE user', uid, 'segments', parts, 'USD', D(parts*micros)/1000000)
    for channel, counts in totals.items():
        cc, rate = ROUTES[channel]
        print(cc, 'new billable/segments/archived/delivered', counts,
              'USD before rounding', D(counts[1]*rate)/1000000 if counts[1] else 'PENDING')
    print('Pending PE samples', sorted(set(WATCH)-samples))
    with api.app.test_request_context('/', query_string=dict(date_from=first.isoformat(), date_to=last.isoformat())):
        data = api._settlement_report().get_json()
    check(data['review']['balanced'], 'settlement review')
    legacy = api._make_sms_price_resolver(db)
    total = D(0)
    for row in data['accounts'] + [data['pool']]:
        uid = row.get('user_id')
        count, parts, old, fixed = expected.pop(uid, (0, 0, 0, 0))
        price = legacy(uid) if uid is not None else api._unassigned_sms_price(db)
        amount = round(old*price + fixed/1000000, 2)
        check((count, parts, amount) == (row['sms_total'], row['sms_segments'], row['sms_cost']),
              f'account {uid}')
        total += D(str(amount))
        if uid in WATCH:
            print(uid, 'legacy segments/rate', old, price, 'new USD', D(fixed)/1000000, 'posted SMS', amount)
    check(not expected, 'unresolved user')
    for team in data['teams']:
        members = [a for a in data['accounts'] if a['team_id']==team['team_id']]
        for key in ('sms_total','sms_segments','sms_cost','total_cost'):
            check(sum(D(str(a[key])) for a in members)==D(str(team[key])), f'team {key}')
        print('Team', team['team_id'], 'segments/SMS/posted', team['sms_segments'], team['sms_cost'], team['total_cost'])
    s = data['summary']
    check(total == D(str(s['sms_cost'])), 'SMS total')
    base = total + D(str(s['mail_cost'])) + D(str(s['legacy_cost']))
    check(base + D(str(s['voice_cost'])) == D(str(s['total_cost'])), 'posted total')
    p = data['infinity_preview']
    combined = p['combined']
    if combined:
        check(base + D(str(p['total']['estimate_usd'])) == D(str(combined['total']['combined'])), 'preview')
    print('SMS', total, 'posted', s['total_cost'], 'combined preview', combined['total']['combined'] if combined else 'PENDING',
          'incomplete', p['incomplete'])
    print('Existing rows reconciled. PENDING samples remain unverified.')


if __name__ == '__main__':
    conn = psycopg2.connect(os.environ['DATABASE_URL'], connect_timeout=5)
    try:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='90s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
        run(conn)
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
