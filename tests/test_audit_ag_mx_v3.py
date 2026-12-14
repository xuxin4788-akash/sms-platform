import itertools
import random
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from audit_ag_mx_v3 import START, MINUTE, Group, combine, possible_external
sys.path.pop(0)


class PhaseThreeTest(unittest.TestCase):
    def test_all_feasible_pairings(self):
        rng = random.Random(2026)
        for n in range(1, 7):
            for _ in range(40):
                times = sorted(START+timedelta(seconds=s) for s in rng.sample(range(120),n))
                stamps = sorted(t+timedelta(seconds=rng.randint(1,60)) for t in times)
                outside = set(rng.sample(range(n), rng.randint(1,n)))
                expected = set()
                for order in itertools.permutations(range(n)):
                    if all(t<stamps[j]<=t+MINUTE for t,j in zip(times,order)):
                        expected.update(i for i,j in enumerate(order) if j in outside)
                self.assertEqual(possible_external(times,stamps,outside),expected)

    def test_combine_across_sources_not_days(self):
        a = Group(START,'strict_hold',10,11)
        b = Group(START+MINUTE,'team_hold',4,4)
        c = Group(START+timedelta(days=1),'forced_AG',5,6)
        self.assertEqual(combine([c,b,a],lambda d:d),([a,b],[c]))

    def test_monthly_alternative(self):
        a = Group(START,'strict_hold',10,11)
        b = Group(START+timedelta(days=1),'team_hold',4,4)
        self.assertEqual(combine([a,b],lambda d:d)[0],[])
        self.assertEqual(combine([a,b],lambda d:d.month)[0],[a,b])
