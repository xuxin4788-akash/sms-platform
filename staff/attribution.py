"""Narrow read interface for case attribution, including expired bindings."""

from collections import defaultdict
from datetime import datetime


def case_bindings(db, team, start, end):
    """Read team binding intervals once per report, including historical accounts."""
    rows = db.execute(
        """SELECT b.profile_id,b.account_id,b.started_at,b.ended_at
           FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
           JOIN users u ON u.id=b.account_id AND u.team_creator_id=p.team_id
           WHERE p.team_id=? AND p.stage='confirmed' AND u.role='team_member' AND b.started_at<?
           AND (p.confirmed_at IS NULL OR b.started_at>=p.confirmed_at)
           AND (b.ended_at IS NULL OR (b.ended_at>? AND b.ended_at>b.started_at))""",
        (team, end, start),
    ).fetchall()
    bindings = defaultdict(list)
    for row in rows:
        bindings[row['profile_id']].append(
            (
                datetime.fromisoformat(str(row['started_at'])),
                datetime.fromisoformat(str(row['ended_at'])) if row['ended_at'] else None,
                row['account_id'],
            )
        )
    return bindings


def history(db, team):
    profiles = db.execute(
        """SELECT p.id,p.number,l.id AS lead_id FROM staff_profiles p
        LEFT JOIN users l ON l.id=p.lead_id AND l.team_creator_id=p.team_id
        WHERE p.team_id=? AND p.stage='confirmed'""",
        (team,),
    ).fetchall()
    bindings = db.execute(
        """SELECT b.profile_id,b.account_id,b.started_at,b.ended_at,
        u.username,u.extnumber FROM staff_bindings b JOIN users u ON u.id=b.account_id
        JOIN staff_profiles p ON p.id=b.profile_id WHERE p.team_id=? AND p.stage='confirmed'
        AND (p.confirmed_at IS NULL OR b.started_at>=p.confirmed_at)
        AND u.role='team_member' AND u.team_creator_id=p.team_id""",
        (team,),
    ).fetchall()
    reviews = db.execute(
        """SELECT r.profile_id,r.target_lead_id,r.occurred_at
        FROM staff_review_log r JOIN staff_profiles p ON p.id=r.profile_id
        JOIN users l ON l.id=r.target_lead_id AND l.team_creator_id=p.team_id
        WHERE p.team_id=? AND p.stage='confirmed' AND r.target_team_id=p.team_id ORDER BY r.occurred_at""",
        (team,),
    ).fetchall()
    return profiles, bindings, reviews


def case_staff(db, team):
    """Only display fields for the selected team's confirmed staff."""
    return {
        r['id']: dict(r)
        for r in db.execute(
            """SELECT id,number,full_name,country FROM staff_profiles
           WHERE team_id=? AND stage='confirmed'""",
            (team,),
        ).fetchall()
    }


def active_accounts(db, team):
    """Only the currently bound, employed person's number and team lead."""
    return {
        row['account_id']: dict(row)
        for row in db.execute(
            """SELECT b.account_id,p.number AS staff_number,l.id AS lead_id,
                  coalesce(nullif(l.full_name,''),l.username) AS lead_name
           FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
           LEFT JOIN users l ON l.id=p.lead_id AND l.team_creator_id=p.team_id AND l.role='data_agent'
           WHERE p.team_id=? AND p.enabled=1 AND p.stage='confirmed' AND b.ended_at IS NULL""",
            (team,),
        ).fetchall()
    }


def payroll_people(db, team=None, portal_user=None):
    """Only payroll fields. Former employees remain eligible for earned pay."""
    if portal_user is None and team is None:
        raise ValueError('missing scope')
    scope = 'p.team_id=?' if portal_user is None else 'p.portal_user_id=?'
    if portal_user is not None:
        scope += """ AND NOT EXISTS (SELECT 1 FROM staff_blacklist b WHERE b.lifted_at IS NULL
            AND (b.phone_hash=p.phone_hash OR b.identity_hash=p.identity_hash OR b.source_profile_id=p.id))"""
    return {
        r['id']: dict(r)
        for r in db.execute(
            """SELECT p.id,p.team_id,p.number,p.full_name,p.country,p.lead_id,p.payout_account,
                  p.enabled,p.resigned_at
           FROM staff_profiles p WHERE p.stage='confirmed' AND """ + scope,
            (team if portal_user is None else portal_user,),
        ).fetchall()
    }


def payroll_schedules(db, team, lo, hi, profile_id=None):
    scope = ' AND profile_id=?' if profile_id is not None else ''
    args = (team, lo, hi) + ((profile_id,) if scope else ())
    return {(r['profile_id'], r['work_date_ve']): r['status'] for r in db.execute(
        """SELECT profile_id,work_date_ve,status FROM staff_duty_schedules
           WHERE team_id=? AND work_date_ve BETWEEN ? AND ?""" + scope, args).fetchall()}


def payroll_bindings(db, team, start, end):
    rows = db.execute(
        """SELECT b.profile_id,b.account_id,b.started_at,b.ended_at,b.end_reason,u.username
           FROM staff_bindings b JOIN staff_profiles p ON p.id=b.profile_id
           JOIN users u ON u.id=b.account_id AND u.team_creator_id=p.team_id
           WHERE p.team_id=? AND p.stage='confirmed' AND b.started_at<?
           AND (p.confirmed_at IS NULL OR b.started_at>=p.confirmed_at)
           AND (b.ended_at IS NULL OR (b.ended_at>? AND b.ended_at>b.started_at))
           ORDER BY b.started_at DESC,b.id DESC""",
        (team, end, start),
    ).fetchall()
    return rows


def current_numbers(db, ids):
    """Resolve only live, same-team work assignments. Never expose a person's name."""
    ids = tuple(ids)
    result = {}
    for start in range(0, len(ids), 400):
        result.update(_current_numbers(db, ids[start:start + 400]))
    return result


def _current_numbers(db, ids):
    rows = db.execute(f"""SELECT u.id,u.team_creator_id,p.stage,
        CASE WHEN p.stage='confirmed' THEN p.number ELSE p.training_number END AS number
        FROM users u JOIN staff_bindings b ON b.account_id=u.id AND b.ended_at IS NULL
        JOIN staff_profiles p ON p.id=b.profile_id LEFT JOIN users r ON r.id=p.recruiter_id
        WHERE u.role='team_member' AND u.id IN ({','.join('?' for _ in ids)})
        AND ((p.stage='confirmed' AND p.team_id=u.team_creator_id)
          OR (p.stage='in_training' AND r.team_creator_id=u.team_creator_id))""", tuple(ids)).fetchall()
    return {(r['id'], r['team_creator_id']): (r['number'] or '', r['stage']=='in_training') for r in rows}
