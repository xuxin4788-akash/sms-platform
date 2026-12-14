"""Offline regression tests for the manual October-November transfer."""
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import restore_sms_v2 as recovery
sys.path.pop(0)


class SettlementTest(unittest.TestCase):
    def setUp(self):
        self.price = {None: .004, 3: .004, 7: .01}
        self.before = {(10,None):(10101,10503), (11,None):(11500,11671),
                       (11,3):(200,210), (10,7):(50,60)}
        self.after = {(10,None):(101,103), (11,None):(220,401),
                      (10,3):(10000,10400), (11,3):(11480,11480), (10,7):(50,60)}
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_apply_and_undo(self):
        recovery.reconcile(self.before,self.after,self.price,3,1)
        recovery.reconcile(self.after,self.before,self.price,3,-1)

    def test_other_team_changed(self):
        self.after[10,7] = (50,61)
        with self.assertRaisesRegex(RuntimeError, 'Another account'):
            recovery.reconcile(self.before,self.after,self.price,3,1)

    def test_wrong_rate(self):
        self.price[None] = .005
        with self.assertRaisesRegex(RuntimeError, 'rates'):
            recovery.reconcile(self.before,self.after,self.price,3,1)

    def test_monthly_difference_even_if_combined_total_matches(self):
        self.after[10,3] = (10000,10401)
        self.after[11,3] = (11480,11479)
        with self.assertRaisesRegex(RuntimeError, 'Platform'):
            recovery.reconcile(self.before,self.after,self.price,3,1)

    def test_duplicate_scope(self):
        result = ({1:'strict'}, {1:'team'},
                  {k:dict(zip(('groups','sms','segments'),v)) for k,v in recovery.REVIEWED.items()},
                  dict(sms=1816,segments=1917), recovery.Counter({'OUT-09':14,'OUT-51':116}))
        with patch.object(recovery,'load',return_value=()), patch.object(recovery,'report',return_value=result):
            with self.assertRaisesRegex(RuntimeError,'Duplicate batch'):
                recovery.plan(None, False)
