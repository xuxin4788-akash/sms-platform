"""Deferred front-ID review. No access or account state changes."""

import logging
from datetime import datetime, timedelta
from uuid import uuid4

from database.locks import lock_users
from . import risk, records


def today(now=None):
    return ((now or datetime.utcnow()) - timedelta(hours=4)).date().isoformat()


DUE = """p.stage='confirmed' AND p.enabled=1 AND p.resigned_at IS NULL
    AND p.id_recheck_due_ve IS NOT NULL AND p.id_recheck_due_ve<=?
    AND NOT EXISTS (SELECT 1 FROM staff_profile_corrections c WHERE c.profile_id=p.id
                    AND c.status IN ('open','submitted'))
    AND NOT EXISTS (SELECT 1 FROM staff_profile_change_requests r WHERE r.profile_id=p.id
                    AND r.status='pending')"""


def predicate(team_id, profile_id, now):
    where, args = DUE, [today(now)]
    for key, value in [("team_id", team_id), ("id", profile_id)]:
        if value is not None:
            where += " AND p." + key + "=?"
            args.append(value)
    return where, tuple(args)


def materialize_due_id_rechecks(db, team_id=None, profile_id=None, now=None):
    now = now or datetime.utcnow()
    where, args = predicate(team_id, profile_id, now)
    rows = db.execute(
        f"""SELECT id,team_id,portal_user_id,id_recheck_by FROM staff_profiles p
                        WHERE {where} ORDER BY id""",
        args,
    ).fetchall()
    # Acquire all users for the batch in one global order, including the FK actor.
    keys = ("team_id", "portal_user_id", "id_recheck_by")
    if not rows:
        return 0
    lock_users(db, *(r[k] for r in rows for k in keys))
    created = 0
    for row in rows:
        p = records.profile(db, row["id"], True)
        if any(p[k] != row[k] for k in keys):
            continue
        if not db.execute(
            f"SELECT 1 FROM staff_profiles p WHERE {where} AND p.id=?", (*args, p["id"])
        ).fetchone():
            continue
        actor = p["id_recheck_by"] or p["team_id"]
        reason = "Revisión de cédula vencida / 证件复审到期 · " + risk.redact_note(
            p["id_recheck_note"]
        )
        if db.execute(
            """INSERT INTO staff_profile_corrections
                (id,profile_id,team_id,requested_by,status,fields_json,reason,created_at,updated_at,due_date_ve)
                VALUES (?,?,?,?,'open','["front"]',?,?,?,?) ON CONFLICT DO NOTHING""",
            (
                uuid4().hex,
                p["id"],
                p["team_id"],
                actor,
                reason,
                now,
                now,
                p["id_recheck_due_ve"],
            ),
        ).rowcount:
            db.execute(
                "UPDATE staff_profiles SET revision=revision+1,updated_at=? WHERE id=?",
                (now, p["id"]),
            )
            # A due notice is not a lead assignment. Avoid taking another users FK after the profile.
            records.log(
                db,
                dict(id=p["id"], stage=p["stage"], team_id=p["team_id"]),
                p["stage"],
                "id_recheck_due",
                actor,
                reason,
            )
            created += 1
    return created


def ensure_due(db, team_id=None, profile_id=None):
    now = datetime.utcnow()
    where, args = predicate(team_id, profile_id, now)
    if db.execute(
        f"SELECT EXISTS(SELECT 1 FROM staff_profiles p WHERE {where}) AS due", args
    ).fetchone()["due"]:
        materialize_due_id_rechecks(db, team_id, profile_id, now)
        db.commit()
        return True
    return False


def scan(db):
    try:
        if db.db_type == "postgres":
            db.execute("SET LOCAL statement_timeout='3s'")
            db.execute("SET LOCAL lock_timeout='250ms'")
        ensure_due(db)
    except Exception:
        logging.getLogger(__name__).warning("ID recheck scan deferred")
    finally:
        db.rollback()
