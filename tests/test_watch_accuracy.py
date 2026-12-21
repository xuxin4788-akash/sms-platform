"""Regression tests for work-watch accuracy: offline closure, call-end scanning,
idle-interval bounds, whitespace extension handling, and team deactivation."""
from datetime import datetime, timezone
from unittest.mock import patch

import test_access_policy as base
import work_watch


def _utc_stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M:%S')


class WatchAccuracyTest(base.PolicyTest):
    def check_policy(self, a):
        from scripts.idle_intervals import intervals

        start = 1800000000000  # 2027-01-15 08:00:00 UTC (04:00 VE)
        with a.app.app_context():
            db = a.get_db()

            def seed(name, role, team=None):
                return db.execute(
                    """INSERT INTO users(username,role,team_creator_id,password_hash,session_token,permissions)
                    VALUES(?,?,?,'x','test','["agent-report"]') RETURNING id""",
                    (name, role, team),
                ).fetchone()['id']

            admin = seed('accadmin', 'admin')
            team = seed('accteam', 'team_admin')
            db.execute(
                "INSERT INTO business_access(uid,team_id,settings) VALUES (?,?,?)",
                (team, team, '{"work_watch":true}'),
            )
            observer = seed('accobs', 'data_agent', team)
            uid = seed('accworker', 'team_member', team)
            ws_uid = seed('accws', 'team_member', team)
            db.execute("UPDATE users SET extnumber='   ' WHERE id=?", (ws_uid,))
            bundle = [[key, str(m)] for m in (uid, ws_uid) for key in a.access_policy.MEMBER_BUNDLE]
            a.access_policy.replace(db, team, observer, team, bundle)
            db.commit()

        def client(i):
            c = a.app.test_client()
            with c.session_transaction() as sess:
                sess.update(user_id=i, session_token='test')
            return c

        employee = client(uid)
        ws_employee = client(ws_uid)
        reader = client(observer)
        boss = client(admin)

        def tick():
            with a.app.app_context():
                work_watch.scan(a.get_db(), a._real_infin8linx_rows, a._parse_cdr_datetime)

        def stats_for(target_uid, day='2027-01-15'):
            resp = reader.get(f'/api/agent/report?kind=overview&day={day}')
            self.assertEqual(resp.status_code, 200, resp.data)
            return next(r for r in resp.json['rows'] if r['id'] == target_uid)

        with patch.object(work_watch, 'now_ms', return_value=start) as clock:
            # 1) Yesterday's unclosed lost event must NOT be stamped with today's recovery time.
            yesterday_anchor = start - work_watch.DAY
            with a.app.app_context():
                db = a.get_db()
                work_watch.emit(db, uid, team, 'lost', yesterday_anchor, yesterday_anchor + 180000)
                db.commit()

            self.assertEqual(employee.post('/api/work/shift', json={'phase': 'working'}).status_code, 200)

            # Disconnect for 4 minutes -> scanner emits lost at +3 min.
            clock.return_value = start + 180000
            tick()
            # Employee clicks lunch directly at +4 min without sending a recovery heartbeat.
            clock.return_value = start + 240000
            self.assertEqual(employee.post('/api/work/shift', json={'phase': 'lunch'}).status_code, 200)

            with a.app.app_context():
                db = a.get_db()
                today_lost = db.execute(
                    "SELECT recovered FROM work_event WHERE uid=? AND kind='lost' AND anchor=?",
                    (uid, start),
                ).fetchone()
                old_lost = db.execute(
                    "SELECT recovered FROM work_event WHERE uid=? AND kind='lost' AND anchor=?",
                    (uid, yesterday_anchor),
                ).fetchone()
                self.assertEqual(today_lost['recovered'], start + 240000)
                self.assertIsNone(old_lost['recovered'])

            # Return from lunch 60 minutes later and keep working 2 more hours.
            clock.return_value = start + 240000 + 3600000
            with a.app.app_context():
                db = a.get_db()
                db.execute("UPDATE users SET session_token='test' WHERE id=?", (uid,))
                db.commit()
            employee = client(uid)
            self.assertEqual(employee.post('/api/work/shift', json={'phase': 'working'}).status_code, 200)
            resume_ms = clock.return_value
            for _ in range(4):
                clock.return_value += 120000
                self.assertEqual(employee.post('/api/work/pulse').status_code, 200)
            # Offline must stay strictly 240s (4 min), NOT including lunch or afternoon work.
            self.assertEqual(stats_for(uid)['offline'], 240)

            # 2) Longer earlier Infinity call must NOT be masked by a newer short unanswered dial.
            with a.app.app_context():
                db = a.get_db()
                cfg = dict(country='mx', api_domain='example.invalid', voice_appid='acc')
                source = a.infinity_archive.source(cfg)
                db.execute(
                    """INSERT INTO voice_configs(name,country,provider,api_domain,voice_appid,voice_accesskey,is_active)
                    VALUES('mex','mx','infin8linx','example.invalid','acc','secret',TRUE)
                    ON CONFLICT(country) DO UPDATE SET provider='infin8linx',api_domain='example.invalid',
                    voice_appid='acc',voice_accesskey='secret',is_active=1"""
                )
                db.execute(
                    "INSERT INTO infinity_progress VALUES(?, 'mx', ?, ?)",
                    (source, _utc_stamp(start), _utc_stamp(resume_ms + 30 * 60000)),
                )
                db.execute(
                    """INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                    VALUES(?,'long-call','mx',?,'51',1,660,'{"direction":2}','matched',?,?)""",
                    (source, _utc_stamp(resume_ms + 60000), uid, team),
                )
                db.execute(
                    """INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                    VALUES(?,'short-dial','mx',?,'51',0,0,'{"direction":2}','matched',?,?)""",
                    (source, _utc_stamp(resume_ms + 120000), uid, team),
                )
                db.commit()

            clock.return_value = resume_ms + 14 * 60000
            self.assertEqual(employee.post('/api/work/pulse').status_code, 200)

            with patch.object(a.business_policy, 'voice_bindings', return_value={uid: (1, 'mx')}):
                tick()
            # At resume + 14m, Call A ended only 2m ago -> zero idle notices/warnings.
            self.assertEqual(stats_for(uid)['idle_notices'], 0)
            self.assertEqual(stats_for(uid)['idle_warnings'], 0)

            # 3) Whitespace-only extnumber without a binding must NOT skip idle alerts.
            clock.return_value = resume_ms + 15 * 60000
            self.assertEqual(ws_employee.post('/api/work/shift', json={'phase': 'working'}).status_code, 200)
            ws_start = clock.return_value
            clock.return_value = ws_start + 6 * 60000
            self.assertEqual(ws_employee.post('/api/work/pulse').status_code, 200)
            tick()
            self.assertEqual(stats_for(ws_uid)['idle_notices'], 1)

            # 4) idle_intervals.py: future endtime clamped, real CDR beats 15m local fallback,
            #    and calls spanning shift start are honored.
            with a.app.app_context():
                db = a.get_db()
                # Insert a call starting 2 min BEFORE ws_start and ending 6 min AFTER ws_start,
                # plus a malformed future endtime (+10h) and an unclosed local voice_record matching a short CDR.
                db.execute(
                    """INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                    VALUES(?,'span-start','mx',?,'52',1,480,'{"direction":2}','matched',?,?)""",
                    (source, _utc_stamp(ws_start - 120000), ws_uid, team),
                )
                # Malformed future endtime on a 0s call at ws_start + 7m must NOT erase subsequent idle slots.
                db.execute(
                    """INSERT INTO infinity_cdr(source,call_key,country,started_at,extension,answered,seconds,raw_json,binding,account_id,team_id)
                    VALUES(?,'bad-future-end','mx',?,'52',0,0,'{"direction":2,"endtime":"2027-01-16 05:00:00"}','matched',?,?)""",
                    (source, _utc_stamp(ws_start + 7 * 60000), ws_uid, team),
                )
                # Local answered call without finished_at that already has a matching CDR at ws_start + 7m.
                db.execute(
                    """INSERT INTO voice_records(phone,script,status,provider,initiated_at,finished_at,created_by)
                    VALUES('+525511112222','','answered','infin8linx',?,NULL,?)""",
                    (_utc_stamp(ws_start + 7 * 60000 + 10000), ws_uid),
                )
                db.commit()

                check_now = ws_start + 22 * 60000
                ws_slots = list(
                    intervals(
                        db,
                        '2027-01-15',
                        check_now,
                        a._real_infin8linx_rows,
                        a._parse_cdr_datetime,
                        members=[ws_uid],
                    )
                )
                # Spanning call covers [ws_start, ws_start+6m], bad-future-end is 0s at +7m,
                # and local fallback is superseded by CDR -> 5 slots of 3m from +7m to +22m!
                self.assertEqual(len(ws_slots), 5)
                self.assertEqual([s[3] - ws_start for s in ws_slots], [7 * 60000 + i * 180000 for i in range(5)])
                self.assertEqual([s[5] for s in ws_slots], ['verified'] * 4 + ['pending_delay'])

            # 5) Deactivating a team_admin stops active shifts of its team_members and records stop marks.
            clock.return_value = ws_start + 25 * 60000
            resp = boss.put(f'/api/users/{team}', json={'is_active': 0})
            self.assertEqual(resp.status_code, 200, resp.data)
            with a.app.app_context():
                db = a.get_db()
                phases = {
                    r['uid']: r['phase']
                    for r in db.execute(
                        "SELECT uid, phase FROM work_watch WHERE uid IN (?,?)", (uid, ws_uid)
                    ).fetchall()
                }
                self.assertEqual(phases, {uid: 'off', ws_uid: 'off'})
                stops = db.execute(
                    "SELECT COUNT(*) AS n FROM work_activity_mark WHERE uid IN (?,?) AND kind='stop' AND at_ms=?",
                    (uid, ws_uid, clock.return_value),
                ).fetchone()['n']
                self.assertEqual(stops, 2)
