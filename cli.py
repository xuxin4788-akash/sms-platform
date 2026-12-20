"""Maintenance commands. The application entry point supplies bound callbacks."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import json
import os
import sys

import business_policy
import mail_guard
import sms_audit

COMMANDS = ('import-mail-permissions', 'audit-routes', 'audit-infinity',
            'sync-ses', 'watch-work', 'scan-work', 'sync-infinity')


def audit_member_routes(db, *, normalize_country, get_sms_config_for_country, member_sms_quota,
                        get_team_sms_config, normalize_extnumber, resolve_voice_config,
                        voice_binding_valid, infinity_ready):
    """Current permissions and quota headroom. No provider requests or background threads."""
    from collections import Counter
    db.rollback()
    try:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        db.execute("SET LOCAL statement_timeout='60s'")
        if db.execute('SHOW transaction_read_only').fetchone()['transaction_read_only'] != 'on':
            raise RuntimeError('Read-only transaction required')
        if db.execute('SELECT bool_or(is_active) AS active FROM email_config').fetchone()['active'] is not False:
            raise RuntimeError('Cannot verify mail pause')
        today = (datetime.now(timezone.utc)-timedelta(hours=4)).date().isoformat()
        print('READ ONLY, mail paused, VE',today)
        latest = db.execute('SELECT bindings FROM infinity_bindings ORDER BY observed_at DESC LIMIT 1').fetchone()
        bindings = json.loads(latest['bindings']) if latest else {}
        active = {r['id']:dict(r) for r in db.execute("""SELECT u.id,u.role,u.team_creator_id,
            t.is_active AS team_active,t.deleted_at AS team_deleted FROM users u
            LEFT JOIN users t ON t.id=u.team_creator_id AND t.role='team_admin'
            WHERE u.is_active=1 AND u.deleted_at IS NULL AND u.role='team_member'""").fetchall()}
        for leader in db.execute("SELECT id,country FROM users WHERE role='team_admin' AND is_active=1 AND deleted_at IS NULL ORDER BY id").fetchall():
            policy = business_policy.load(db,leader['id'])
            home = normalize_country(leader['country'])
            caps = {cc:policy.get('sms_cap_'+cc,0) for cc in business_policy.COUNTRIES}
            print('team',leader['id'],'home',home,'SMS',business_policy.countries(policy,'sms'),
                  'voice',business_policy.countries(policy,'voice'),'country caps',caps)
        groups = Counter()
        mismatches = []
        for staff in business_policy.staff_routes(SimpleNamespace(get_sms_config_for_country=get_sms_config_for_country), db):
            uid = staff['id']
            if uid not in active:
                continue
            user = active.pop(uid)
            team = user['team_creator_id']
            route = business_policy.member(db,user)
            cc,vc = route['sms_country'],route['voice_country']
            quota = member_sms_quota(db,user)
            ceiling = quota.get('total_limit',quota['limit'])
            cap = quota.get('country_limit',0)
            used = quota.get('total_used',quota['used'])
            local = quota.get('country_used',0)
            balances = [n-n_used for n,n_used in [(ceiling,used),(cap,local)] if n]
            remaining = max(0,min(balances)) if balances else None
            actual = max(0,quota['limit']-quota['used']) if quota['limit'] else None
            if (actual != remaining or ceiling != staff['total_cap'] or cap != staff['country_cap']
                    or any(route[k]!=staff[k] for k in ('sms','voice','sms_country','voice_country'))):
                mismatches.append(uid)
            channel = get_team_sms_config(uid)
            sms = ('blocked' if not route['sms'] else 'no_channel' if not channel else
                   'country_conflict' if normalize_country(channel['country']) not in ('',cc) else
                   'incomplete' if not sms_audit.ready(channel) else 'configured')
            number = normalize_extnumber(staff['extnumber'])
            user['extnumber'] = number
            config = resolve_voice_config(vc) if vc else None
            voice = ('blocked' if not route['voice'] else 'no_extension' if not number else
                     'binding_conflict' if not voice_binding_valid(db,user,vc,route) else
                     'no_provider' if not infinity_ready(config) or config['country']!=vc else 'configured')
            owner = bindings.get(vc+':'+number.lower())
            snapshot = ('none' if not number else 'matched' if isinstance(owner,list)
                        and owner[0]==uid and owner[2]==team else 'review')
            groups[(team,cc,sms,channel['id'] if channel else 0,ceiling,cap,vc,voice,snapshot)] += 1
            if sms!='configured':
                remaining = 0
            if not cc or (number and not vc):
                print('unbound team/member', team, uid, 'SMS', cc or '-', 'voice', vc or '-')
            if used or remaining == 0:
                print('quota team/member',team,uid,cc,'total used',used,'country used',local if cap else '-',
                      'remaining',remaining if remaining is not None else 'unlimited')
            if not user['team_active'] or user['team_deleted'] or snapshot=='review' or sms=='country_conflict':
                print('review team/member',team,uid,'SMS',sms,'voice',voice,'snapshot',snapshot)
        for key,n in sorted(groups.items()):
            print('team/sms/status/channel/shared_cap/country_cap/voice/status/snapshot',*key,'members',n)
        if (datetime.now(timezone.utc)-timedelta(hours=4)).date().isoformat()!=today:
            raise RuntimeError('VE date changed, repeat the audit')
        print('Members checked',sum(groups.values()),'without team',sorted(active),'policy mismatches',mismatches)
        return int(bool(mismatches))
    finally:
        db.rollback()


def main(argv, *, prepare, get_db, audit_routes, audit_infinity, watch, scan, close, sync):
    os.environ['ENABLE_IN_PROCESS_WORKERS'] = '0'
    command = argv[0] if argv else ''
    if command not in COMMANDS or len(argv) > (2 if command == 'audit-infinity' else 1):
        print('Usage: python cli.py {' + '|'.join(COMMANDS) + '}', file=sys.stderr)
        return 2

    if command == 'import-mail-permissions':
        # Maintenance credentials only. Never initialize or migrate the schema here.
        db = get_db()
        for line in sys.stdin:
            mail_guard.import_permission(db, json.loads(line))
            db.commit()
        return 0

    mode = os.getenv('SMS_DB_MODE', 'legacy')
    if mode != 'runtime':
        if command in ('audit-routes', 'audit-infinity'):
            raise RuntimeError('Audit requires runtime mode')
        if command in ('watch-work', 'scan-work'):
            raise RuntimeError('Runtime only')
    prepare(mode)
    if command == 'audit-routes':
        return audit_routes()
    if command == 'audit-infinity':
        day = (datetime.utcnow() - timedelta(hours=4) if len(argv) == 1
               else datetime.fromisoformat(argv[1]))
        return audit_infinity(day.date().isoformat())
    if command == 'sync-ses':
        import boto3
        client = boto3.client('sesv2', region_name=os.getenv('SES_GUARD_REGION', 'us-east-1'))
        state, scanned = mail_guard.sync(get_db(), client)
        print(state, scanned)
        return 0 if state == 'HEALTHY' else 2
    if command == 'watch-work':
        close()
        watch()
        return 0
    if command == 'scan-work':
        scan()
        return 0
    if command == 'sync-infinity':
        return sync()


if __name__ == '__main__':
    # Use the same composition root without importing a WSGI application here.
    from pathlib import Path
    if not sys.argv[1:]:
        raise SystemExit('Specify a maintenance command')
    os.environ['ENABLE_IN_PROCESS_WORKERS'] = '0'
    os.execv(sys.executable, [sys.executable, '-B', str(Path(__file__).with_name('app.py')), *sys.argv[1:]])
