"""Exercise the actual staged probe without DNS, real keys or OSS."""
import contextlib
import io
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from botocore.exceptions import ClientError


def error(code, status=403):
    return ClientError({'Error': {'Code': code, 'Message': 'PRIVATE'},
                        'ResponseMetadata': {'HTTPStatusCode': status}}, 'test')


class Probe(unittest.TestCase):
    def setUp(self):
        text = (Path(__file__).resolve().parents[1]/'deploy/prepare-staff-1b.sh').read_text()
        code = text.split('PROBE = r"""')[1].split('"""')[0]
        compile(code, 'probe', 'exec')
        self.ns = {}
        # Only load the probe helpers, never its network entry point.
        with patch('logging.disable'):
            exec(code.split("phase='configuration'")[0], self.ns)
        self.store = Mock()
        self.log = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.log))
        self.enterContext(patch('staff.storage.seal', return_value=(('key','application/pdf',1,'hash','v'),b'cipher')))

    def test_no_delete_before_put(self):
        with patch('staff.storage.seal',side_effect=ValueError('PRIVATE')):
            self.assertFalse(self.ns['probe'](self.store,'host'))
        self.store.delete.assert_not_called()
        self.assertEqual(self.log.getvalue(),'STOP seal Other HTTP=NA\n')

    def test_primary_survives_cleanup(self):
        self.store.put.side_effect = error('SignatureDoesNotMatch')
        self.store.delete.side_effect = error('AccessDenied')
        self.assertFalse(self.ns['probe'](self.store,'host'))
        self.assertEqual(self.log.getvalue().splitlines()[:2], [
            'STOP PUT SignatureDoesNotMatch HTTP=403','CLEANUP DELETE1 AccessDenied HTTP=403'])
        self.assertNotIn('PRIVATE',self.log.getvalue())

    def test_unknown_error_redacted(self):
        self.store.get.side_effect = [error('PRIVATE',400),error('NoSuchKey',404)]
        self.assertFalse(self.ns['probe'](self.store,'host'))
        self.assertEqual(self.store.delete.call_count,2)
        self.assertEqual(self.log.getvalue(),'STOP GET Other HTTP=400\n')

    def test_absence_needs_no_such_key(self):
        self.store.get.side_effect=error('NoSuchBucket',404)
        self.assertFalse(self.ns['previous'](self.store))
        self.store.get.side_effect=error('AccessDenied')
        self.assertFalse(self.ns['previous'](self.store))
        self.store.delete.assert_not_called()

    def test_previous_idempotent(self):
        self.store.get.side_effect=[b'cipher',error('NoSuchKey',404),error('NoSuchKey',404)]
        self.assertTrue(self.ns['previous'](self.store))
        self.assertTrue(self.ns['previous'](self.store))
        self.store.delete.assert_called_once_with(self.ns['OLD'])

    def test_signed_and_anonymous_then_cleanup(self):
        from urllib.error import HTTPError
        opener = Mock()
        opener.open.side_effect = HTTPError('hidden',403,'denied',{},None)
        self.store.get.side_effect = [b'cipher',error('NoSuchKey',404),
                                      b'cipher',error('AccessDenied')]
        with patch.dict(self.ns,build_opener=Mock(return_value=opener)), \
                patch('secrets.token_hex',return_value='fixture'), \
                patch('staff.storage.seal') as seal:
            raw=b'%PDF-1.4\n%synthetic-fixture\n%%EOF'
            seal.return_value=(('key','application/pdf',len(raw),'hash','v'),b'cipher')
            with patch('staff.storage.read',return_value=(raw,'application/pdf')):
                self.assertTrue(self.ns['probe'](self.store,'host'))
                self.assertFalse(self.ns['probe'](self.store,'host'))
        self.assertEqual(self.store.delete.call_count,4)
        self.assertIn('CLEANUP absence AccessDenied HTTP=403',self.log.getvalue())
