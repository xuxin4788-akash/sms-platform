import contextlib
import io
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import audit_sms_v4 as audit
sys.path.pop(0)


class Cursor(list):
    def execute(self, sql, params):
        if not sql.strip().startswith('SELECT'):
            raise AssertionError('Unexpected non-query')


class TeamAudit(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.a = audit.START
        self.b = self.a+timedelta(seconds=10)
        self.owners = {audit.AG:3,audit.AK:18}

    def match(self, first_lag, previous=()):
        times = [self.a,self.b]
        logs = [self.a+timedelta(seconds=first_lag),self.b+timedelta(seconds=2)]
        meta = [(1,'OUT-50','true'), (2,'Leo_S2_408','true')]
        details = {t:(5,5,5,True) for t in times}
        data = ({},{5:times},details,{5:logs},[],({5:meta},[],set(times)))
        with patch.object(audit,'LEFT',{audit.AG:5,audit.AK:5}), patch.object(audit,'check_billing'):
            return audit.candidates(Cursor(),data,set(previous),{(5,0):audit.AG,(5,1):audit.AK})

    def test_cross_team_swap_excluded(self):
        self.assertFalse(any(self.match(11).values()))

    def test_unique_team_for_each_batch(self):
        found = self.match(1)
        self.assertEqual(found[audit.AG][0].ts,self.a)
        self.assertEqual(found[audit.AK][0].ts,self.b)

    def test_previous_overlap_excluded(self):
        self.assertFalse(any(self.match(1,[self.b]).values()))

    def test_combined_daily_pool(self):
        chosen = [audit.Group(self.a,k,5,5) for k in self.owners]
        audit.verify_costs(Cursor([(audit.day(self.a),None,10)]),self.owners,chosen)
        with self.assertRaisesRegex(RuntimeError,'Invalid daily'):
            audit.verify_costs(Cursor([(audit.day(self.a),None,9)]),self.owners,chosen)

    def test_no_rounding_across_teams(self):
        chosen = [audit.Group(self.a,audit.AG,2,2),audit.Group(self.b,audit.AK,3,3)]
        with self.assertRaisesRegex(RuntimeError,'Invalid daily'):
            audit.verify_costs(Cursor([(audit.day(self.a),None,5)]),self.owners,chosen)
