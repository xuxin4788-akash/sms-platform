"""One-time binding for an exact, externally reviewed employee list. No app import."""
import hashlib
import json
import os
import sys
from collections import defaultdict

import psycopg2
from psycopg2.extras import RealDictCursor
import sms_audit
import sms_numbers


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse(groups):
    people = {}
    for group in groups:
        team, name, cc, channel, ranges = group.split(':')
        require(cc in ('mx', 'pe'), 'Unexpected country')
        for part in ranges.split(','):
            ends = list(map(int, part.split('-')))
            require(1 <= len(ends) <= 2 and 0 < ends[0] <= ends[-1] < ends[0]+1000, 'Invalid range')
            for uid in range(ends[0], ends[-1]+1):
                require(uid not in people, f'Duplicate member {uid}')
                people[uid] = (int(team), name, cc, int(channel))
    require(people, 'Empty list')
    return people


def fingerprint(people):
    return hashlib.sha256(json.dumps(people, sort_keys=True).encode()).hexdigest()


def save(cur, uid, team, old, patch):
    updated = dict(old, **patch)
    cur.execute("""INSERT INTO business_access(uid,team_id,settings) VALUES (%s,%s,%s)
        ON CONFLICT(uid) DO UPDATE SET settings=excluded.settings
        WHERE business_access.team_id=excluded.team_id AND business_access.settings::jsonb=%s::jsonb
        RETURNING settings""", (uid,team,json.dumps(updated),json.dumps(old)))
    row = cur.fetchone()
    require(row and json.loads(row['settings']) == updated, f'Concurrent change {uid}')
    cur.execute("""INSERT INTO access_history(actor_id,subject_id,team_id,previous,current_grants)
                   VALUES (0,%s,%s,%s,%s)""",(uid,team,json.dumps(old),json.dumps(updated)))


def compare_scope(cur, check, people):
    """Use exactly the same eligible employees as the final release guard."""
    query = check.partition('FOR r IN')[2].partition('\n    LOOP')[0].strip()
    require(query.startswith('WITH channels AS') and query.endswith('FROM routes ORDER BY team,id'),
            'Unexpected route query')
    cur.execute(query)
    extra, voice, excluded = [], [], defaultdict(list)
    for row in cur.fetchall():
        uid = row['id']
        if row['voice_review']:
            voice.append(uid)
        if row['sms_review']:
            if uid not in people:
                extra.append(uid)
            else:
                _, team, cc, _ = people[uid]
                require((row['team'], row['old_sms']) == (team, cc), f'Route drift {uid}')
        elif uid not in people and row['own'].get('channel_id') is None:
            cc = row['old_sms']
            parent = row['parent']
            if row['own'].get('sms') is False:
                reason = 'personal SMS disabled'
            elif 'sms_countries' in parent and cc not in parent['sms_countries']:
                reason = 'outside team SMS countries'
            else:
                reason = 'no matching legacy route'
            excluded[row['team'], reason].append(uid)
    for key, ids in sorted(excluded.items()):
        print('Unchanged unbound', *key, 'count', len(ids), 'IDs', ids)
    require(not extra and not voice, f'Additional review required SMS IDs={extra} voice IDs={voice}')


def pin(conn, people, guard, verify=False):
    """Caller owns the transaction. Run the release guard before allowing commit."""
    begin = 'BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;'
    require(guard.count(begin)==1 and guard.strip().endswith('ROLLBACK;'), 'Unexpected guard')
    check = guard.split(begin)[1].strip()[:-len('ROLLBACK;')]
    require('DO $check$' in check and 'RAISE EXCEPTION' in check,'Incomplete guard')
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='30s'")
        if not verify:
            cur.execute("""LOCK TABLE users, business_access, sms_api_configs, extensions, email_config
                        IN SHARE ROW EXCLUSIVE MODE""")
        cur.execute('SELECT is_active FROM email_config')
        require([row['is_active'] for row in cur.fetchall()] == [False], 'Cannot confirm mail pause')
        cur.execute("""SELECT id,name,country,domain,spid,api_pwd,is_active,sms_format,sms_prefix
                       FROM sms_api_configs WHERE is_active ORDER BY id""")
        channels = defaultdict(list)
        for r in cur.fetchall():
            # Same ISO/name resolution as b44179c for the only two reviewed countries.
            label = (r['country'] or '').strip().lower() or r['name'].strip().lower()
            if label in ('mx','mexico','méxico','méx','mex'):
                channels['mx'].append(r)
            if label in ('pe','peru','per','perú'):
                channels['pe'].append(r)
        for _, _, cc, cid in set(people.values()):
            rows = channels[cc]
            require(len(rows)==1 and rows[0]['id']==cid and sms_audit.ready(rows[0]),
                    f'Unconfirmed or ambiguous channel {cc} #{cid}')
            sms_numbers.settings(rows[0])

        cur.execute("""SELECT u.id,u.username,u.role,u.team_creator_id,u.is_active,u.deleted_at,u.country,
                              b.team_id AS owner,b.settings
                       FROM users u LEFT JOIN business_access b ON b.uid=u.id
                       WHERE u.id=ANY(%s) OR u.team_creator_id=ANY(%s)""",
                    (list(people)+list({v[0] for v in people.values()}), list({v[0] for v in people.values()})))
        users = {r['id']:r for r in cur.fetchall()}
        settings = {uid:json.loads(r['settings'] or '{}') for uid,r in users.items()}
        changes, summary = {}, defaultdict(list)
        for uid,(tid,name,cc,cid) in sorted(people.items()):
            t, u = users.get(tid), users.get(uid)
            require(t and t['role']=='team_admin' and t['username']==name and t['owner']==tid
                    and t['is_active'] and t['deleted_at'] is None, f'Team changed {tid}')
            require(u and u['role']=='team_member' and u['team_creator_id']==tid and u['owner'] in (None,tid)
                    and u['is_active'] and u['deleted_at'] is None, f'Member changed {uid}')
            own, parent = settings[uid], settings[tid]
            home = (t['country'] or '').strip().lower()
            source = next((k for k in ('sms_country','agent_country') if k in own),'team_default')
            require((home if source=='team_default' else own[source])==cc and own.get('sms',True) is True,
                    f'SMS changed or disabled {uid}')
            if 'sms_countries' not in parent:
                # An absent legacy list delegated home only. Never add another country
                # or narrow any other employee's existing personal grant.
                require(home==cc and all(
                    cfg.get('sms',True) is False or cfg.get('sms_country',cfg.get('agent_country',home))==home
                    for k,cfg in settings.items() if users[k]['team_creator_id']==tid
                    and users[k]['role']=='team_member' and users[k]['deleted_at'] is None),
                    f'Cannot preserve implicit team scope {name}')
                changes[tid]=(tid,{'sms_countries':[home]})
            else:
                require(isinstance(parent['sms_countries'],list) and cc in parent['sms_countries'],
                        f'Team does not allow {cc}: {name}')
            cap, shared = parent.get('sms_cap_'+cc,0), parent.get('sms_cap',0)
            require(all(type(n) is int and n>=0 for n in (cap,shared)) and max(cap,shared)>0,
                    f'Check unlimited SMS {name} {cc}')
            bound = own.get('channel_id')
            if bound is None:
                changes[uid]=(tid,{'channel_id':cid,'sms_country':cc})
            else:
                require(type(bound) is int and bound==cid, f'Conflicting binding {uid}')
                source = 'bound'
            summary[name,cc,cid,cap,shared,source].append(uid)

        for key, ids in sorted(summary.items()):
            print('team country channel country_cap shared_cap source',*key,'count',len(ids),'IDs',','.join(map(str,ids)))
        require(not verify or not changes, 'Bindings not complete')
        compare_scope(cur, check, people)
        for uid,(team,patch) in changes.items():
            save(cur,uid,team,settings[uid],patch)
        cur.execute(check)
        return len(people.keys() & changes.keys()), len(changes.keys()-people.keys())


def main():
    mode, expected, *groups = sys.argv[1:]
    require(mode in ('apply','verify') and os.environ.get('SMS_DB_MODE')=='runtime','Requires runtime mode')
    people = parse(groups)
    require(fingerprint(people)==expected, 'Reviewed list does not match')
    guard = sys.stdin.read()
    with psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5) as conn:
        conn.set_session(readonly=mode=='verify',isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SELECT current_user,current_database()")
            require(cur.fetchone()==('sms_runtime','sms_platform'),'Unexpected database')
        conn.rollback()  # Start the binding snapshot only after taking the table locks.
        changed, teams = pin(conn,people,guard,mode=='verify')
    print(mode,'OK, reviewed',len(people),'employees updated',changed,'team lists frozen',teams,'mail paused')


if __name__=='__main__':
    try:
        main()
    except (ValueError, psycopg2.Error) as exc:
        sys.exit('Binding stopped: '+(exc.diag.message_primary or 'database error' if isinstance(exc,psycopg2.Error) else str(exc)))
