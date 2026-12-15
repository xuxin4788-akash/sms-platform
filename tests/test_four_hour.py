import runpy
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

module = runpy.run_path(str(Path(__file__).resolve().parents[1]/'deploy/four-hour.py'))
watch = module['watch']


class Window(unittest.TestCase):
    def simulate(self, delay=0, same=False, stop=False):
        now = [0]
        def advance(n):
            now[0] += n
        run = Mock(side_effect=lambda *a, **kw: advance(delay))
        deploy = Mock()
        stop_file = Mock()
        stop_file.exists.return_value = stop
        def git(*a):
            return 'a' if same or a[-1]=='HEAD' or deploy.called else 'b'
        with patch.dict(watch.__globals__,clock=lambda: now[0],run=run,deploy=deploy,
                        git=git,ready=Mock(),STOP=stop_file), patch('time.sleep',advance):
            watch(14400)
        return run.call_count, deploy.call_count, now[0]

    def test_once(self):
        self.assertEqual(self.simulate(),(240,1,14400))

    def test_no_update(self):
        self.assertEqual(self.simulate(same=True),(240,0,14400))

    def test_expired_during_fetch(self):
        self.assertEqual(self.simulate(delay=14401),(1,0,14401))

    def test_early_stop(self):
        self.assertEqual(self.simulate(stop=True),(0,0,0))


if __name__ == '__main__':
    unittest.main()
