from flask import request
from types import SimpleNamespace
import re


def install(app, deps):
    _team_user_ids = deps._team_user_ids
    get_db = deps.get_db

    # Shared team visibility for contacts, messaging and reports.
    def _team_member_ids(team_admin_id: int) -> list[int]:
        db = get_db()
        return [r['id'] for r in db.execute(
            "SELECT id FROM users WHERE role NOT IN ('hr_recruiter','trainer','staff_member') AND team_creator_id=?", (team_admin_id,)
        ).fetchall()]


    # Built-in roles that own system-level scope; anything else is a custom role
    # (e.g. data agent) that must be treated like a member of the team that created it.
    _BUILTIN_ROLES = ('admin', 'team_admin', 'team_member', 'hr_recruiter', 'trainer', 'staff_member')


    def _is_custom_role(role) -> bool:
        """True when role is not one of the three built-in roles."""
        return role is not None and role not in _BUILTIN_ROLES


    def _team_scope_owner_id(uid: int, role) -> int | None:
        """Resolve the team-admin id whose team the given user belongs to, for
    data-scoping purposes.

    - admin          -> None  (all data, scope not restricted)
    - team_admin     -> uid   (own team)
    - team_member    -> None  (own data only)
    - custom role    -> the team_admin who created this user (via team_creator_id),
                        so a data agent sees the whole team; if none, None
    """
        if role == 'team_admin':
            return uid
        if role == 'data_agent':
            return None
        if not _is_custom_role(role):
            return None
        db = get_db()
        row = db.execute("SELECT team_creator_id FROM users WHERE id=?", (uid,)).fetchone()
        return (row['team_creator_id'] if row and row['team_creator_id'] is not None else None)


    def _scope_where(alias: str, uid: int, role, mode: str = 'auto') -> tuple[str, list]:
        """Return (WHERE fragment, params) for data rows owned by users in the
    current user's scope, mirroring SMS/voice/contact visibility:

    admin       -> 1=1 (always, regardless of mode; no data restriction)
    mode='own'  -> the current user's own rows only
    mode='team' -> the current user's managed scope (team_admin: own + members;
                   custom role/data agent: the team that created it)
    mode='auto' -> normal per-role rule:
                   team_admin  -> own + own team members
                   custom role -> the team of the team_admin who created this user
                   team_member -> own only
    """
        if role in ('hr_recruiter','trainer','staff_member'):
            return '1=0', []
        if mode == 'own':
            return f"{alias}.created_by = ?", [uid]
        if role == 'admin':
            return "1=1", []
        if role == 'team_admin':
            # team_admin always scopes to their whole team
            owner = uid
        else:
            # member / custom role: 'auto' and 'team' both resolve the managing
            # team-admin via team_creator_id (data agent sees the whole team),
            # falling back to the user themself when there is no team.
            owner = _team_scope_owner_id(uid, role)
        if owner is not None:
            return (f"({alias}.created_by = ? OR {alias}.created_by IN "
                    f"(SELECT id FROM users WHERE role NOT IN ('hr_recruiter','trainer','staff_member') AND team_creator_id = ?))", [owner, owner])
        return f"{alias}.created_by = ?", [uid]


    def _record_scope_ids(uid, role):
        """Intersect the authenticated scope with every requested team and account.
    Only None is unrestricted. An empty intersection must produce no rows.
    """
        visible = None if role == 'admin' else set(_scope_user_ids(uid, role))
        for key in ('team', 'sender', 'account'):
            for raw in request.args.getlist(key):
                value = raw.strip()
                if not value:
                    continue
                if not re.fullmatch(r'[1-9][0-9]{0,9}', value) or int(value) > 2147483647:
                    return []
                ids = set(_team_user_ids(value)) if key == 'team' else {int(value)}
                visible = ids if visible is None else visible & ids
        return None if visible is None else sorted(visible)


    def _scope_where_unnamed(uid: int, role, mode: str = 'auto') -> tuple[str, list]:
        """Like _scope_where but for tables queried without an alias (the fragment
    references `created_by` directly). Admin returns ("1=1", []). See _scope_where
    for the semantics of mode ('auto' | 'own' | 'team')."""
        if role in ('hr_recruiter','trainer','staff_member'):
            return '1=0', []
        if mode == 'own':
            return "created_by = ?", [uid]
        if role == 'admin':
            return "1=1", []
        if role == 'team_admin':
            # team_admin always scopes to their whole team
            owner = uid
        else:
            # member / custom role: resolve the managing team-admin via
            # team_creator_id; fall back to themself when there is no team.
            owner = _team_scope_owner_id(uid, role)
        if owner is not None:
            return (f"(created_by = ? OR created_by IN "
                    f"(SELECT id FROM users WHERE role NOT IN ('hr_recruiter','trainer','staff_member') AND team_creator_id = ?))", [owner, owner])
        return "created_by = ?", [uid]


    def _scope_user_ids(uid: int, role) -> list[int]:
        """Return the list of user ids whose data is visible to the current user
    (for `IN (...)` filters). Admin returns [] meaning "all" (caller chooses)."""
        if role in ('hr_recruiter','trainer','staff_member'):
            return [-1]  # Empty list means unrestricted to some callers.
        if role == 'admin':
            return []
        db = get_db()
        if role == 'team_admin':
            ids = [uid] + [r['id'] for r in db.execute(
                "SELECT id FROM users WHERE role NOT IN ('hr_recruiter','trainer','staff_member') AND team_creator_id=?", (uid,)).fetchall()]
            return ids
        owner = _team_scope_owner_id(uid, role)
        if owner is not None:
            ids = [owner] + [r['id'] for r in db.execute(
                "SELECT id FROM users WHERE role NOT IN ('hr_recruiter','trainer','staff_member') AND team_creator_id=?", (owner,)).fetchall()]
            if uid not in ids:
                ids.append(uid)
            return ids
        return [uid]


    def _phone_digits_tail(phone, n=10):
        """Return the last n digits of a phone number for loose matching."""
        digits = re.sub(r'\D', '', str(phone or ''))
        return digits[-n:] if len(digits) >= n else digits

    return SimpleNamespace(
        _team_member_ids=_team_member_ids, _BUILTIN_ROLES=_BUILTIN_ROLES,
        _is_custom_role=_is_custom_role, _team_scope_owner_id=_team_scope_owner_id,
        _scope_where=_scope_where, _record_scope_ids=_record_scope_ids,
        _scope_where_unnamed=_scope_where_unnamed, _scope_user_ids=_scope_user_ids,
        _phone_digits_tail=_phone_digits_tail
    )
