"""Regression tests for the two-team settlement and phase-four guardrails."""
import contextlib
import io
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import restore_sms_v4 as v4
sys.path.pop(0)


class TwoTeamRecovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.oct = datetime(2026, 11, 1, 3, 59)
        self.nov = self.oct + timedelta(minutes=1)
        self.ak = self.oct - timedelta(minutes=5)
        self.batches = {
            self.oct: (v4.AG,1234,1265),
            self.ak: (v4.AK,1325,1345),
            self.nov: (v4.AG,1622,1645),
        }
        self.prices = {None:.004,3:.004,18:.004,99:.008}
        a,b = v4.day(self.oct),v4.day(self.nov)
        self.before = {(a,None):(2560,2612),(b,None):(1622,1645),(None,99):(4,6)}
        self.after = {(a,None):(1,2),(a,3):(1234,1265),(a,18):(1325,1345),
                      (b,3):(1622,1645),(None,99):(4,6)}
        days = v4.validate(self.batches)
        self.moves = {3:days[v4.AG],18:days[v4.AK]}

    def test_same_day_pool_and_undo(self):
        v4.reconcile_transfers(self.before,self.after,self.prices,self.moves,1)
        v4.reconcile_transfers(self.after,self.before,self.prices,self.moves,-1)

    def test_wrong_archive_even_if_platform_balances(self):
        d = v4.day(self.oct)
        self.after[d,3],self.after[d,18] = self.after[d,18],self.after[d,3]
        with self.assertRaisesRegex(RuntimeError,'account/day'):
            v4.reconcile_transfers(self.before,self.after,self.prices,self.moves,1)

    def test_rate_drift(self):
        self.prices[18] = .005
        with self.assertRaisesRegex(RuntimeError,'prices'):
            v4.reconcile_transfers(self.before,self.after,self.prices,self.moves,1)

    def test_unrelated_historical_change(self):
        self.after[None,99] = (4,7)
        with self.assertRaisesRegex(RuntimeError,'account/day'):
            v4.reconcile_transfers(self.before,self.after,self.prices,self.moves,1)

    def test_month_drift(self):
        self.batches[self.nov+timedelta(seconds=1)] = self.batches.pop(self.ak)
        with self.assertRaisesRegex(RuntimeError,'Monthly'):
            v4.validate(self.batches)

    def test_daily_rounding_even_when_month_matches(self):
        self.batches[self.oct] = (v4.AG,1233,1264)
        self.batches[self.oct-timedelta(days=1)] = (v4.AG,1,1)
        with self.assertRaisesRegex(RuntimeError,'Daily'):
            v4.validate(self.batches)
