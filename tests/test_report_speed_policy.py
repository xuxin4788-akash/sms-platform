"""Exercise both DB engines with overlapping destinations and unequal grants."""

from datetime import datetime
import json
from unittest.mock import patch

import access_policy
import test_access_policy as base


class ReportSpeed(base.PolicyTest):
    def check_policy(self, a):
        with a.app.app_context():
            db = a.get_db()

            def add(name, team=None):
                role = "team_member" if team else "team_admin"
                db.execute(
                    """INSERT INTO users(username,password_hash,country,role,team_creator_id)
                    VALUES (?,?,'mx',?,?)""",
                    (name, a.hash_password("sample123"), role, team),
                )
                return db.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()["id"]

            add("auditboss")
            db.execute("UPDATE users SET role='admin' WHERE username='auditboss'")
            lead, other = add("blue"), add("red")
            uid, archived, outside = add("one", lead), add("old", lead), add("two", other)
            db.execute("UPDATE users SET deleted_at=CURRENT_TIMESTAMP WHERE id=?", (archived,))
            phone = "+52 (123) 456-7890"

            def sms(owner, number, status="sent", msg="", history="[]", stamp="2026-04-01 04:00:00"):
                db.execute(
                    """INSERT INTO sms_records(created_by,phone,content,status,billed_segments,
                    api_msg,retry_history,created_at) VALUES (?,?,'x',?,2,?,?,?)""",
                    (owner, number, status, msg, history, stamp),
                )

            sms(uid, phone, history=json.dumps([dict(api_code=3, submitted_at="2026-04-01 04:00:01")]))
            sms(uid, phone, "delivered", "SiMuLaDo")
            sms(uid, "", "pending")
            sms(uid, "123", stamp="2026-04-02 04:00:00")
            sms(uid, "999", stamp="2025-01-02 04:00:00")
            sms(archived, phone)
            sms(outside, phone, stamp="2026-04-02 03:59:59")
            sms(None, phone)
            for address in ("  TEST@ExAmple.Org ", "Ü@example.org"):
                db.execute(
                    """INSERT INTO email_records(created_by,recipient_email,status,created_at)
                    VALUES (?,?,'sent','2026-04-01 06:10:00')""",
                    (uid, address),
                )
            a.set_sms_unit_price(0.25, db)
            db.commit()
            keys = [
                dict(created_by=uid, _key=k, _email=m)
                for k, m in [("1234567890", "test@example.org"), ("999", "ü@example.org")]
            ]
            phones, mails = a._quality_touches(db, [], keys, datetime(2026, 4, 3))
            self.assertEqual(phones, {(uid, "1234567890"): "2026-04-01 00:00:01"})
            self.assertEqual(mails, {(uid, k["_email"]): "2026-04-01 02:10:00" for k in keys})

            def overview(**kwargs):
                return access_policy.overview_data(
                    db,
                    lead,
                    lead,
                    "2026-04-01 04:00:00",
                    "2026-04-02 04:00:00",
                    lambda: [],
                    True,
                    manager=True,
                    **kwargs
                )[0]

            people = overview(selected=[str(uid)])
            self.assertEqual(set(people), {uid})
            self.assertEqual(
                [people[uid][k] for k in ("sms", "sms_ok", "sms_failed", "segments", "unique_sms", "mail")],
                [4, 2, 1, 4, 1, 2],
            )
            with self.assertRaises(PermissionError):
                overview(selected=[str(outside)])
            with patch.object(db, "execute", wraps=db.execute) as calls:
                counts = overview(counts_only=True)
                self.assertEqual(set(counts), {uid})
                self.assertEqual((counts[uid]["sms"], counts[uid]["mail"]), (4, 2))
                self.assertFalse(any("billed_segments" in call.args[0] for call in calls.call_args_list))

        client = a.app.test_client()
        self.assertEqual(
            client.post("/api/auth/login", json=dict(username="blue", password="sample123")).status_code,
            200,
        )
        url = "/api/admin/unified-stats?refresh=1&date_from=2026-04-01&date_to=2026-04-01"
        self.assertEqual(client.get(url + "&user_id=" + str(outside)).status_code, 403)
        data = client.get(url).get_json()
        self.assertIsNone(data["all_teams"])
        team = data["my_team"]
        self.assertEqual(
            [
                team[k]
                for k in ("total", "sent", "failed", "pending", "today", "billed_segments", "member_count")
            ],
            [5, 3, 1, 1, 5, 6, 2],
        )
        self.assertEqual(team["total_cost"], 1.50)
        self.assertEqual(client.get(url + "&user_id=" + str(uid)).get_json()["my_team"]["total"], 4)

        stats = "/api/sms/statistics?date_from=2026-04-01&date_to=2026-04-01"
        execute = a.DBWrapper.execute
        for hourly in (False, True):
            def interrupt(db, sql, params=None):
                if 'FROM sms_attempts r' in sql and ('AS bucket' in sql) == hourly:
                    if db.db_type == 'postgres':
                        execute(db, "DO $$ BEGIN RAISE EXCEPTION 'cancel' USING ERRCODE='57014'; END $$")
                    raise TimeoutError()
                return execute(db, sql, params)

            with patch.object(a.DBWrapper, 'execute', interrupt):
                result = client.get(stats + '&refresh=1')
                self.assertEqual(result.status_code, 200)
                self.assertTrue(result.json['degraded'])
                self.assertTrue(result.json['hourly' if hourly else 'reconciliation']['error_id'])
                self.assertNotIn('cost', result.text)
            fresh = client.get(stats)
            self.assertFalse(fresh.json['degraded'])
            self.assertTrue(client.get(stats).json['cached'])
        for tz in ('local', 'carrier', 'utc'):
            report = client.get(stats + '&report_tz=' + tz).json
            self.assertEqual(report['reconciliation']['total'], sum(r['total'] for r in report['reconciliation']['by_day']))
            self.assertEqual(sum(r['total'] for r in report['hourly']['slots']), report['total_all'])
        root = a.app.test_client()
        self.assertEqual(
            root.post("/api/auth/login", json=dict(username="auditboss", password="sample123")).status_code,
            200,
        )
        full = root.get(url).get_json()
        filtered = root.get(url + "&user_id=" + str(uid)).get_json()
        self.assertEqual(filtered["my_team"]["total"], 4)
        self.assertEqual(filtered["all_teams_list"], full["all_teams_list"])
        self.assertEqual(full["all_teams"]["total"], 7)
        self.assertEqual(full["all_teams"]["billed_segments"], 10)
        self.assertEqual(full["all_teams"]["total_cost"], 2.5)

        from io import BytesIO
        from openpyxl import load_workbook
        DBWrapper = a.DBWrapper

        def measure():
            counts = []
            for path in ('/api/admin/team-stats', url, url.replace('unified-stats','export-teams')):
                with patch.object(DBWrapper, 'execute', autospec=True, side_effect=DBWrapper.execute) as calls:
                    response = root.get(path)
                    self.assertEqual(response.status_code, 200)
                    counts.append(calls.call_count)
                if 'export' in path:
                    sheet = list(load_workbook(BytesIO(response.data)).active.values)
                    self.assertEqual(sheet[0], (
                        'Equipo','Administrador','Miembros','Total SMS','SMS facturados (segmentos)',
                        'Enviados','Fallidos','Costo','Hoy','Exito %','Costo enviados','Costo fallidos',
                        'Precio promedio','Correos enviados','Costo correos','Precio medio correo'))
                    line = next(r for r in sheet if r[1]=='blue')
                    self.assertEqual(line, ('blue','blue',2,5,6,3,1,1.5,blue['today_sms'],'60.0%',
                                            1,0.5,0.25,2,0,0))
                    self.assertEqual(sum(r[7] for r in sheet[1:]), 2.0)
                    self.assertEqual(sum(r[3] for r in sheet[1:]), 6)
                elif 'unified' in path:
                    self.assertEqual(response.get_json()['all_teams']['total_cost'], 2.5)
                else:
                    blue = next(r for r in response.get_json()['teams'] if r['username']=='blue')
                    self.assertEqual((blue['total_sms'],blue['member_count']), (7,1))
            print('SQL', db.db_type, counts)
            return counts

        before = measure()
        with a.app.app_context():
            db = a.get_db()
            for i in range(10):
                db.execute("INSERT INTO users(username,password_hash,country,role) VALUES (?,'unused',?,'team_admin')", ('extra'+str(i),'x'+str(i)))
            db.commit()
        self.assertEqual(measure(), before)
