"""Narrow read interface for case attribution, including expired bindings."""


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
        AND u.role='team_member' AND u.team_creator_id=p.team_id""",
        (team,),
    ).fetchall()
    reviews = db.execute(
        """SELECT r.profile_id,r.target_lead_id,r.occurred_at
        FROM staff_review_log r JOIN staff_profiles p ON p.id=r.profile_id
        JOIN users l ON l.id=r.target_lead_id AND l.team_creator_id=p.team_id
        WHERE p.team_id=? AND r.target_team_id=p.team_id ORDER BY r.occurred_at""",
        (team,),
    ).fetchall()
    return profiles, bindings, reviews


def case_staff(db, team):
    """Only display fields for the selected team's confirmed staff."""
    return {
        r['id']: dict(r)
        for r in db.execute(
            """SELECT id,number,full_name FROM staff_profiles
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
