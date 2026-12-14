"""Historical evidence and fail-closed checks. No production connection."""
import contextlib
from datetime import datetime
import io
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import restore_sms_v5 as v
sys.path.pop(0)


class HistoricalEvidence(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.rows = {3:(datetime(2026,10,19),'123','hi\nthere',2,1)}

    def dump(self,team='AG-MX',owner='4',updated='2026-09-01'):
        return (f'V5_BEGIN\nCOPY public.sms_records (id, created_at, phone, content, created_by) FROM stdin;\n'
                f'3\t2026-10-19\t123\thi\\nthere\t{owner}\n\\.\n'
                'COPY public.users (id, username, role, team_creator_id, country, created_at, updated_at) FROM stdin;\n'
                f'4\tRcnS1-02\tteam_member\t2\tmx\t2026-08-01\t{updated}\n'
                f'2\t{team}\tteam_admin\t\\N\tmx\t2026-01-01\t2026-01-01\n\\.\n'
                'V5_END\n').encode()

    def history(self,*data):
        return v.read_history(io.BytesIO(b''.join(data)+b'V5_COMPLETE\n'),self.rows)

    def test_identical_snapshots_deduplicated(self):
        proof = self.history(self.dump(),self.dump())
        self.assertEqual(len(proof[3]),1)
        self.assertEqual(next(iter(proof[3]))[:4],(4,'RcnS1-02',2,'AG-MX'))

    def test_account_changed_after_send_not_proven(self):
        self.assertEqual(self.history(self.dump(updated='2026-10-20'))[3],{None})

    def test_conflicting_snapshots_not_unique(self):
        self.assertEqual(len(self.history(self.dump(),self.dump(team='OTHER'))[3]),2)

    def test_no_backup_or_post_deletion_only(self):
        self.assertFalse(self.history())
        self.assertFalse(self.history(self.dump(owner=r'\N')))

    def test_foreign_record_id_rejected(self):
        with self.assertRaisesRegex(RuntimeError,'identity conflict'):
            self.history(self.dump().replace(b'123',b'456'))

    def test_truncated_input_rejected(self):
        with self.assertRaisesRegex(RuntimeError,'stream failed'):
            v.read_history(io.BytesIO(self.dump()),self.rows)

    def test_scope_arithmetic(self):
        self.assertEqual(sum(v.GAP.values()),4715)
        self.assertEqual(sum(sum(pair) for pair in v.UNKNOWN.values()),2623)
