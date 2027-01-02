"""Dated award and lead commission parity across both database engines."""
import test_access_policy as base
from test_payroll_policy import seed


class DatedPay(base.PolicyTest):
    def check_policy(self, a):
        ids = seed(a, incentives=True)
        client = a.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=ids['boss'], session_token='pay')
        rows = []
        for cc in ('ve', 'bo'):
            tier = dict(min=2, min_op='>=', max=None, max_op=None, bonus_micros=80)
            entry = dict(bucket='S1', country=cc, metric='collected_count', tiers=[tier])
            if cc == 've':
                tier.update(tl_bonus_micros=5)
                entry.update(tl_mode='fixed')
            else:
                entry.update(tl_mode='percent', tl_rate_bps=1000)
            rows.append(entry)
        day = '2026-01-06'
        post = client.post('/api/cases/rules', json=dict(client_id='client', kind='bonus_tiers',
            name='January', effective_from=day, activate_new=True, spec=dict(mode='interval', entries=rows)))
        self.assertEqual(post.status_code, 201, post.json)
        cut = client.post('/api/cases/bonus-overrides', json=dict(
            client_id='client', work_date_ve=day, reduction_bps=5000))
        self.assertEqual(cut.status_code, 201, cut.json)
        for cc, previous, commission in [('ve', -12, 5), ('bo', -13, 8)]:
            days = client.get('/api/payroll/employees/'+cc+'/days?cycle=weekly&period=2026-W02').json['items']
            self.assertEqual([d['bonus_micros'] for d in days[:2]], [previous, 80])
            self.assertEqual(days[1]['tl_bonus_micros'], commission)
            detail, = days[1]['bonus_detail']
            self.assertEqual((detail['effective_from'], detail['reduction_bps']), (day, 5000))
            report = client.get('/api/cases/performance?client_id=client&date_from=2026-01-05&date_to='+day+'&country='+cc)
            self.assertEqual(report.json['summary']['daily_bonus_micros'], previous+80)
