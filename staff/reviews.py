"""Scoped review projections and Caracas time conversion for staff milestones."""
from datetime import datetime, timezone
import re
from zoneinfo import ZoneInfo

from core.time_utils import ve_day_utc_bounds
from .risk import StaffError, redact_note

VE = ZoneInfo('America/Caracas')
DATES = ('training_issued_at', 'confirmed_at')
GROUPS = {
    'approved': ('hr_approve', 'training_confirm', 'training_pass', 'lead_approve', 'final_confirm'),
    'returned': ('return_to_hr', 'return_to_training', 'final_return'),
    'rejected': ('reject',),
}
DECISIONS = sum(GROUPS.values(), ()) + ('retrain',)
ACTOR = "COALESCE(NULLIF(TRIM(a.full_name),''),a.username) AS actor_name"
EVENT = f"e.action,e.from_stage,e.to_stage,e.note,e.issued_number,e.occurred_at,{ACTOR}"


def date_fields(user, data, *, roster=False):
    fields = data.keys() & DATES
    if fields and user['role']!='admin' and not (roster and user['role']=='team_admin'):
        raise StaffError(403)
    return fields


def local(value):
    if value is None:
        return None
    utc = datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc)
    return utc.astimezone(VE).replace(tzinfo=None).isoformat(' ', timespec='seconds')


def parse(value):
    if value in (None, ''):
        return None
    if isinstance(value, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?', value):
        try:
            return datetime.fromisoformat(value).replace(tzinfo=VE).astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, OverflowError):
            pass
    raise StaffError(400, 'Fecha VE inválida / 委内时间无效')


def edit_dates(profile, data):
    updates = {k: parse(data.pop(k)) for k in DATES if k in data}
    start, end = (updates.get(k, profile[k]) for k in DATES)
    if start and end and datetime.fromisoformat(str(end)) < datetime.fromisoformat(str(start)):
        raise StaffError(400, 'La contratación no puede preceder a la capacitación / 入职时间不能早于培训开始时间')
    note = 'VE ' + ' / '.join(f"{k}: {local(profile[k]) or '—'} → {local(v) or '—'}" for k,v in updates.items())
    return updates, note


def visible_event(row, restricted):
    item = dict(row)
    if restricted and item['note']:
        item['note'] = redact_note(item['note'])
    return item


def events(db, pid, role):
    # Never expose risk, document, account or other administrative audit notes.
    allowed = DECISIONS + ('apply', 'create', 'edit', 'reassign_lead')
    return [visible_event(r, role in ('trainer','hr_recruiter')) for r in db.execute(f"""SELECT {EVENT} FROM staff_review_log e
        LEFT JOIN users a ON a.id=e.actor WHERE e.profile_id=?
        AND e.action IN ({','.join('?' for _ in allowed)})
        AND (e.from_stage IS NULL OR e.from_stage<>'confirmed')
        ORDER BY e.occurred_at,e.id""", (pid,*allowed)).fetchall()]


def feedback(db, team):
    rows = db.execute(f"""SELECT e.profile_id,e.action,e.note,e.occurred_at,{ACTOR}
        FROM staff_profiles p JOIN users r ON r.id=p.recruiter_id
        JOIN staff_review_log e ON e.id=(SELECT id FROM staff_review_log
          WHERE profile_id=p.id AND action IN ('return_to_training','training_confirm','retrain','training_pass')
          ORDER BY occurred_at DESC,id DESC LIMIT 1)
        LEFT JOIN users a ON a.id=e.actor
        WHERE p.stage='in_training' AND r.team_creator_id=? AND e.action='return_to_training'
        AND (e.target_team_id IS NULL OR e.target_team_id=?)""", (team,team)).fetchall()
    latest = {}
    for row in rows:
        item = visible_event(row, True)
        pid = item.pop('profile_id')
        latest[pid] = item
    return latest


def history(db, user, params):
    role = user['role']
    if role not in ('trainer','team_admin','admin'):
        raise StaffError(403)
    trainer = role=='trainer'
    allowed = DECISIONS if trainer else DECISIONS + ('edit_dates','reassign_lead','edit','apply','create')
    group = params.get('action','all')
    if group!='all':
        if group not in GROUPS:
            raise StaffError()
        allowed = GROUPS[group]
    where = [f"e.action IN ({','.join('?' for _ in allowed)})"]
    args = list(allowed)
    team = None
    if trainer:
        team = user['team_creator_id']
    elif role=='team_admin':
        team = user['id']
    if 'team_id' in params:
        raw = params['team_id']
        if not re.fullmatch('[1-9][0-9]{0,9}',raw) or int(raw)>2147483647:
            raise StaffError()
        if role!='admin' and int(raw)!=team:
            raise StaffError(403)
        team = int(raw)
    if team is not None:
        where.append('COALESCE(e.target_team_id,p.team_id,r.team_creator_id)=?')
        args.append(team)
    if trainer:
        if not team:
            raise StaffError(403)
        where.append("""r.team_creator_id=? AND (p.team_id IS NULL OR p.team_id=?)
            AND EXISTS (SELECT 1 FROM staff_review_log mine WHERE mine.profile_id=p.id
                AND mine.actor=? AND mine.action IN ('training_confirm','training_pass','retrain','return_to_hr','reject'))""")
        args.extend((team,team,user['id']))
    start,end = params.get('date_from'),params.get('date_to')
    if any(d is not None and not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}',d) for d in (start,end)) or (start and end and start>end):
        raise StaffError()
    try:
        lo,hi = ve_day_utc_bounds(start,end)
    except (ValueError, OverflowError):
        raise StaffError() from None
    if lo:
        where.append('e.occurred_at>=?')
        args.append(lo)
    if hi:
        where.append('e.occurred_at<?')
        args.append(hi)
    q = params.get('q','').strip()
    if q:
        if len(q)>500 or not q.isprintable():
            raise StaffError()
        fields = ('p.full_name','p.training_number','p.number','e.issued_number','e.note')
        where.append('('+' OR '.join(f"LOWER({k}) LIKE LOWER(?) ESCAPE '!'" for k in fields)+')')
        args.extend(['%'+q.replace('!','!!').replace('%','!%').replace('_','!_')+'%']*len(fields))
    rows = db.execute(f"""SELECT e.profile_id,p.full_name,p.training_number,p.number,
            p.training_issued_at,p.confirmed_at,p.stage AS current_stage,{EVENT},
            COALESCE(NULLIF(TRIM(r.full_name),''),r.username) AS recruiter_name,
            COALESCE(NULLIF(TRIM(l.full_name),''),l.username) AS target_lead_name
        FROM staff_review_log e JOIN staff_profiles p ON p.id=e.profile_id
        LEFT JOIN users r ON r.id=p.recruiter_id LEFT JOIN users a ON a.id=e.actor
        LEFT JOIN users l ON l.id=COALESCE(e.target_lead_id,p.lead_id)
        WHERE {' AND '.join(where)} ORDER BY e.occurred_at DESC,e.id DESC LIMIT 500""",tuple(args)).fetchall()
    result = [visible_event(r,trainer) for r in rows]
    if trainer and q:
        # A search must not reveal a token hidden in the displayed feedback.
        keys = ('full_name','training_number','number','issued_number','note')
        result = [r for r in result if any(q.casefold() in (r[k] or '').casefold() for k in keys)]
    return result
