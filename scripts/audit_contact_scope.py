"""Read-only contact/group/reply comparison. Run via python -B - from /app."""
import ast
import os
from collections import Counter

import psycopg2
from flask import Flask, g, jsonify, request, session
from scripts.audit_overview_scope import definitions, helpers


def load(conn):
    api = helpers(conn)
    names = set("""_team_member_ids _scope_where _scope_where_unnamed _team_scope_owner_id _is_custom_role
        _contact_visible_where _group_shared_owner _group_visible_where _contact_scope_for_group
        _email_scope_where _row_with_dates _last_call_map _phone_digits_tail
        _call_result_label _call_ts list_contacts list_groups email_replies_api""".split())
    nodes = []
    for node in definitions('contacts/routes.py', 'mailer/config.py', 'mailer/routes.py'):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            nodes.append(node)
            names.remove(node.name)
        elif isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == '_BUILTIN_ROLES':
            nodes.append(node)
    if names:
        raise SystemExit('Version mismatch')
    app = Flask('local-audit')
    app.secret_key = os.urandom(32)
    api.update(app=app, session=session, g=g, request=request, jsonify=jsonify)
    exec(compile(ast.Module(nodes, []), 'app.py', 'exec'), api)
    return api


def check(api, user, owners, group_owners):
    db = api['get_db']()
    label = f"{user['role']} {user['id']}"

    def require(ok, field):
        if not ok:
            raise SystemExit('Mismatch ' + label + ' ' + field)

    def run(endpoint, **args):
        with api['app'].test_request_context('/', query_string=args):
            session.update(user_id=user['id'], role=user['role'])
            g.user = user
            return api[endpoint]().get_json()

    def reference(sql, ids):
        return db.execute(sql.replace('SCOPE', 'TRUE' if ids is None else 'created_by=ANY(?)'),
                          [] if ids is None else [ids]).fetchall()

    contacts = reference("""SELECT id,group_id,trim(coalesce(email,''))<>'' AS mail
        FROM contacts WHERE SCOPE ORDER BY created_at DESC,id DESC""", owners)
    counts = Counter(c['group_id'] for c in contacts)
    group_ids = [x['id'] for x in reference(
        'SELECT id FROM contact_groups WHERE SCOPE ORDER BY created_at DESC,id DESC', group_owners)]
    groups = run('list_groups')['groups']
    require([(r['id'], r['contact_count']) for r in groups] ==
            [(k, counts[k]) for k in group_ids], 'group counts')
    # Limit materialization of recipient details on very large installations.
    selected = max(group_ids, key=lambda k: counts[k], default=None)
    for group in ([None, selected] if selected else [None]):
        subset = [c for c in contacts if group is None or c['group_id'] == group]
        if len(subset) > 30000:
            print(label, 'SKIP large picker', len(subset))
            continue
        for mode in ('sms', 'email'):
            params = {} if group is None else dict(group_id=group)
            data = run('list_contacts', picker=mode, **params)
            expected = [c['id'] for c in subset if mode == 'sms' or c['mail']]
            require(data['total'] == len(expected) and [r['id'] for r in data['contacts']] == expected,
                    mode + ' picker')
    # The normal contact list also computes 180-day activity. Bound that work.
    if user['role'] != 'admin':
        page = run('list_contacts', sort='newest', per_page=25)
        require(page['total'] == len(contacts) and page['total_pages'] == (len(contacts)+24)//25
                and [r['id'] for r in page['contacts']] == [c['id'] for c in contacts[:25]], 'contacts page')

    replies = reference('SELECT id,is_read FROM email_replies WHERE SCOPE ORDER BY id DESC', owners)
    unread = [r for r in replies if r['is_read'] is False]
    sampled = 0
    for only, expected in [(0,replies),(1,unread)]:
        pages = (len(expected)+24)//25
        for number in sorted({1, min(2,max(1,pages)), max(1,pages)}):
            result = run('email_replies_api', unread_only=only, per_page=25, page=number)
            rows = result['replies']
            require((result['total'],result['unread'],result['total_pages'],result['page']) ==
                    (len(expected),len(unread),pages,number), 'reply counts')
            require([r['id'] for r in rows] == [r['id'] for r in expected[(number-1)*25:number*25]],
                    'reply page')
            sampled += len(rows)
            for key, table in [('contact_id','contacts'),('original_record_id','email_records')]:
                linked = {r[key] for r in rows if r[key] is not None}
                if linked:
                    found = db.execute(f'SELECT id,created_by FROM {table} WHERE id=ANY(?)',
                                       [list(linked)]).fetchall()
                    require(len(found)==len(linked) and all(owners is None or r['created_by'] in owners
                            for r in found), 'linked '+table)
    print(label, 'contacts',len(contacts),'groups',len(groups),'replies',len(replies),
          'unread',len(unread),'page rows incl. unread',sampled,'OK',flush=True)


def audit(conn):
    api = load(conn)
    db = api['get_db']()
    row = db.execute("""SELECT current_setting('transaction_read_only') AS ro,
        count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
    print('read_only',row['ro'],'mail_paused',row['paused'])
    if row['ro'] != 'on' or not row['paused']:
        raise SystemExit('STOP: check read-only and SMTP')
    users = db.execute("""SELECT id,role,team_creator_id,is_active AND deleted_at IS NULL AS active
                          FROM users ORDER BY id""").fetchall()
    volumes = {r['created_by']:r['n'] for r in db.execute(
        'SELECT created_by,count(*) AS n FROM contacts GROUP BY created_by').fetchall()}
    leaders = [u for u in users if u['active'] and u['role']=='team_admin']
    admin = next((u for u in users if u['active'] and u['role']=='admin'),None)
    if not admin or not leaders:
        raise SystemExit('No active admin or teams')
    check(api,admin,None,None)
    for leader in leaders:
        team = [u for u in users if u['team_creator_id']==leader['id']]
        ids = [leader['id']] + [u['id'] for u in team]
        check(api,leader,ids,ids)
        members = [u for u in team if u['active'] and u['role']=='team_member']
        if members:
            member = max(members,key=lambda u:volumes.get(u['id'],0))
            check(api,member,[member['id']],ids)
        else:
            print('No active member sample for team',leader['id'])
    print('Contact, group and reply scope comparisons OK')


if __name__ == '__main__':
    conn = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='45s'")
            cur.execute("SET LOCAL lock_timeout='3s'")
        audit(conn)
    except psycopg2.Error as exc:
        raise SystemExit('SQLSTATE '+str(exc.pgcode)) from None
    finally:
        conn.rollback()
        conn.close()
        print('ROLLBACK')
