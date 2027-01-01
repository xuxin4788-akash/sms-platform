from collections import defaultdict
from datetime import datetime
from core.time_utils import ve_day_utc_bounds
from staff.attribution import history


def key(v):
    return (v or '').strip().casefold()


class Resolver:
    def __init__(self, db, team):
        self.numbers = defaultdict(list)
        self.names = defaultdict(list)
        self.ext = defaultdict(list)
        self.leads = {}
        self.reviews = defaultdict(list)
        self.accounts, self.extensions = set(), set()
        for account in db.execute("""SELECT username,extnumber FROM users
                WHERE team_creator_id=? AND role='team_member'""", (team,)).fetchall():
            self.accounts.add(key(account['username']))
            self.extensions.add(key(account['extnumber']))
        profiles, bindings, reviews = history(db, team)
        for p in profiles:
            self.numbers[key(p['number'])].append(p['id'])
            self.leads[p['id']] = p['lead_id']
        for r in reviews:
            self.reviews[r['profile_id']].append(
                (datetime.fromisoformat(str(r['occurred_at'])), r['target_lead_id'])
            )
        for b in bindings:
            link = (
                datetime.fromisoformat(str(b['started_at'])),
                datetime.fromisoformat(str(b['ended_at'])) if b['ended_at'] else datetime.max,
                b['profile_id'],
                b['account_id'],
            )
            self.names[key(b['username'])].append(link)
            self.ext[key(b['extnumber'])].append(link)

    def known_team_ref(self, ref, extension=False):
        ref = key(ref)
        return bool(ref and (ref in self.numbers or ref in self.accounts or
                             (extension and ref in self.extensions)))

    def resolve(self, ref, at, extension=False, number_only=False):
        """A VE date string denotes a whole day, a naive UTC datetime an instant."""
        by_day = isinstance(at, str)
        if by_day:
            lo, hi = map(datetime.fromisoformat, ve_day_utc_bounds(at, at))
        ref = key(ref)
        if not ref:
            return None
        matches = [(p, None) for p in self.numbers.get(ref, ())]
        if not matches and not number_only:
            links = self.names.get(ref, self.ext.get(ref, ()) if extension else ())
            accounts = defaultdict(set)
            for start, end, pid, uid in links:
                overlaps = start < hi and end > lo if by_day else start <= at < end
                if overlaps:
                    accounts[pid].add(uid)
            matches = [(pid, next(iter(ids)) if len(ids) == 1 else None) for pid, ids in accounts.items()]
        if len(matches) != 1:
            return None
        pid, uid = matches[0]
        lead = next(
            (l for t, l in reversed(self.reviews[pid]) if (t < hi if by_day else t <= at)), self.leads[pid]
        )
        return dict(staff_profile_id=pid, account_id=uid, lead_id=lead)
