"""Offline checks for the phase 3 daily attribution and billing guards."""
import contextlib
import io
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import restore_sms_v3 as v3
from audit_ag_mx_v3 import Group
sys.path.pop(0)


class DailyTransferTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.oct = date(2026,10,12)
        self.nov = date(2026,11,2)
        self.days = {self.oct:(3700,3795),self.nov:(9042,9165)}
        self.prices = {None:.004,3:.004,7:.009}
        self.before = {(self.oct,None):(3702,3798),(self.nov,None):(9042,9165),
                       (self.nov,3):(10,11),(None,7):(90,91),(None,None):(9,11)}
        self.after = {(self.oct,None):(2,3),(self.oct,3):(3700,3795),
                      (self.nov,3):(9052,9176),(None,7):(90,91),(None,None):(9,11)}

    def test_transfer_and_reversal(self):
        v3.reconcile(self.before,self.after,self.prices,3,self.days,1)
        v3.reconcile(self.after,self.before,self.prices,3,self.days,-1)

    def test_same_month_different_day(self):
        self.after[self.nov,3] = (9051,9171)
        self.after[self.nov+timedelta(days=1),3] = (1,5)
        with self.assertRaisesRegex(RuntimeError,'account/day'):
            v3.reconcile(self.before,self.after,self.prices,3,self.days,1)

    def test_unrelated_history(self):
        self.after[None,7] = (90,92)
        with self.assertRaisesRegex(RuntimeError,'account/day'):
            v3.reconcile(self.before,self.after,self.prices,3,self.days,1)

    def test_changed_price(self):
        self.prices[None] = .005
        with self.assertRaisesRegex(RuntimeError,'prices'):
            v3.reconcile(self.before,self.after,self.prices,3,self.days,1)

    def test_group_expansion_and_daily_rounding(self):
        a,b = datetime(2026,10,12,4),datetime(2026,11,2,4)
        minute = timedelta(minutes=1)
        groups = [Group(a,'forced_AG',3700,3795), Group(b,'strict_hold',527,569),
                  Group(b+minute,'team_hold',1327,1389),Group(b+2*minute,'forced_AG',7188,7207)]
        for i,(source,n,s) in enumerate([('strict_hold',406,422),('team_hold',489,528),
                                         ('forced_AG',243,247),('overlap',1272,1303),
                                         ('record_check',180,180),('unbalanced',6,6)]):
            groups.append(Group(b+timedelta(days=i+1),source,n,s))
        details = {g.ts:(g.sms,g.segments,g.sms,True) for g in groups}
        details[a] = (1850,1900,1850,True)
        details[a+minute] = (1850,1895,1850,True)

        def collect(cur,data,done,members):
            members.update({g.ts:(g.ts,) for g in groups})
            members[a] = (a,a+minute)
            return groups

        done = {}
        with patch.object(v3,'replay',return_value=((None,None,details),done)), \
             patch.object(v3,'collect',side_effect=collect):
            batches,days = v3.plan(None,False)
            self.assertEqual(days,self.days)
            self.assertEqual(len(batches),5)
            done[a+minute] = 'team'
            with self.assertRaisesRegex(RuntimeError,'recovered'):
                v3.plan(None,False)

    def test_month_balanced_but_day_unsafe(self):
        a,b = datetime(2026,10,12,4),datetime(2026,11,2,4)
        rows = [(a,'forced_AG',3700,3795),(b,'strict_hold',527,569),
                (b+timedelta(days=1),'team_hold',1327,1389),(b,'forced_AG',7188,7207)]
        with self.assertRaisesRegex(RuntimeError,'Daily rounding'):
            v3.validated_days(rows)
