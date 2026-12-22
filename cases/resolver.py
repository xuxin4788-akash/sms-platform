from collections import defaultdict
from datetime import datetime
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

    def resolve(self, ref, at, extension=False, number_only=False):
        ref = key(ref)
        if not ref:
            return None
        matches = [(p, None) for p in self.numbers.get(ref, ())]
        if not matches and not number_only:
            links = self.names.get(ref, self.ext.get(ref, ()) if extension else ())
            matches = [(p, u) for start, end, p, u in links if start <= at < end]
        if len(matches) != 1:
            return None
        pid, uid = matches[0]
        lead = next((l for t, l in reversed(self.reviews[pid]) if t <= at), self.leads[pid])
        return dict(staff_profile_id=pid, account_id=uid, lead_id=lead)
