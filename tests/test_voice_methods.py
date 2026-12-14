"""Exercise the real GetBill request path, including pagination and VE boundaries."""
from datetime import datetime
import unittest
from unittest.mock import Mock, patch

import voice_test_util as V


class FixedTime(datetime):
    @classmethod
    def utcnow(cls):
        return cls(2026, 12, 14, 17)


class CallMethods(unittest.TestCase):
    def test_mixed_calls(self):
        a = V.setup_db()
        self.addCleanup(V.teardown_db)
        with a.app.app_context():
            db = a.get_db()
            db.execute("""UPDATE voice_configs SET provider='infin8linx', api_domain='example.invalid',
                          voice_appid='test', voice_accesskey='test', is_active=1 WHERE country='mx'""")
            db.commit()

        def reply(method, start):
            bill = dict(starttime=start, callmethod=method, extnumber='9001',
                        answertime=start if method == 2 else '', billsec=12 if method == 2 else 0)
            response = Mock(status_code=200, content=b'test')
            response.json.return_value = {'ret': 200, 'data': {'status': 0, 'result': {
                'bills': [bill], 'totalitems': 2}}}
            return response

        client = a.app.test_client()
        with patch.object(a, 'datetime', FixedTime), patch.object(a, '_voice_server_tz_hours', return_value=8), \
                patch.object(a, 'infin8linx_get_token', return_value=('test', '')), \
                patch.object(a.http_requests, 'post') as post:
            for path in ('cdr', 'extension-stats', 'extension-summary', 'cdr?metodo=2'):
                post.reset_mock()
                post.side_effect = [reply(3, '2026-12-08 12:00:00'), reply(2, '2026-12-15 01:00:00')]
                route, _, method = path.partition('?')
                res = client.get('/api/voice/' + route + '?country=mx&refresh=1&' + method)
                self.assertEqual(res.status_code, 200, res.json)
                self.assertEqual(post.call_count, 2)
                for page, call in enumerate(post.call_args_list, 1):
                    payload = call.kwargs['data']
                    self.assertEqual(payload['callmethod'], 0)
                    self.assertEqual(payload['currentpage'], page)
                    self.assertEqual(payload['starttime'], '2026-12-08 12:00:00')
                    self.assertEqual(payload['endtime'], '2026-12-15 11:59:59')
                if route == 'cdr':
                    self.assertEqual([r['metodo'] for r in res.json['records']], [2] if method else [2, 3])
                else:
                    rows = res.json['rows']
                    self.assertEqual(sum(r['total'] for r in rows), 2)
                    self.assertEqual(sum(r['contestadas'] for r in rows), 1)
                    self.assertEqual(sum(r['duracion_total_seg'] for r in rows), 12)


if __name__ == '__main__':
    unittest.main()
