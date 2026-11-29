"""Exercise the WSL GPU watchdog with simulated probes and inference, without CUDA."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if sys.platform.startswith('linux'):
    import unimate_runner as runner


@unittest.skipUnless(sys.platform.startswith('linux'), 'The UniMate supervisor runs in Linux.')
class Monitor(unittest.TestCase):
    @contextmanager
    def stream(self, program, devices='0\n', timeout=1.5):
        with ExitStack() as stack:
            stack.enter_context(patch.object(runner, 'QUERY', [sys.executable, '-u', '-c', program]))
            stack.enter_context(patch.object(runner.subprocess, 'check_output', return_value=devices))
            stack.enter_context(patch.object(runner, 'FRESH_SECONDS', timeout))
            yield runner.gpu_readings(stack)

    def test_two_complete_samples_in_one_read(self):
        source = "print('2026/11/29 18:00:00.000, 12000, 2100, 9900');print('2026/11/29 18:00:00.010, 12000, 11450, 500')"
        with self.stream(source) as readings:
            self.assertEqual(next(readings)[1], (12000, 2100, 9900))
            self.assertEqual(next(readings)[1], (12000, 11450, 500))
            with self.assertRaises(runner.TelemetryError):
                next(readings)

    def test_partial_line_cannot_extend_freshness(self):
        with self.stream("import time,sys;sys.stdout.write('2026/11/29');sys.stdout.flush();time.sleep(10)", timeout=.25) as readings:
            with self.assertRaisesRegex(runner.TelemetryError, 'fresh'):
                next(readings)

    def test_rejects_multiple_devices_corrupt_or_stale_data(self):
        prefix = '2026/11/29 18:00:00.000, '
        for row in ('nonsense',prefix+'12000, 13000, 0',prefix+'12000, -1, 12000'):
            with self.subTest(row=row), self.stream('print('+repr(row)+')') as readings:
                with self.assertRaises(runner.TelemetryError):
                    next(readings)
        with self.stream('pass',devices='0\n1\n') as readings:
            with self.assertRaisesRegex(runner.TelemetryError, 'single'):
                next(readings)
        row = prefix+'12000, 1500, 10400'
        with self.stream('print('+repr(row)+');print('+repr(row)+')') as readings:
            next(readings)
            with self.assertRaisesRegex(runner.TelemetryError, 'timestamp'):
                next(readings)
        # Both complete lines are buffered, but the second is already too old.
        with self.stream("print('2026/11/29 18:00:00.000, 12000, 2100, 9900');"
                         "print('2026/11/29 18:00:00.010, 12000, 2100, 9900')") as readings:
            next(readings)
            with patch.object(runner.time, 'monotonic', return_value=time.monotonic() + 5):
                with self.assertRaisesRegex(runner.TelemetryError, 'fresh'):
                    next(readings)

    def outcome(self, mode):
        def readings(_):
            yield time.monotonic(), (12282, 2200, 9800)
            yield time.monotonic(), (12282, 2300, 9700)
            if mode=='loss':
                raise runner.TelemetryError('No fresh VRAM data')
            used = 11450 if mode=='limit' else 2300
            yield time.monotonic(), (12282, used, 12282-used)
        with TemporaryDirectory() as folder, ExitStack() as stack:
            here=Path(folder);scratch=here/'.unimate';scratch.mkdir()
            runner.save(here/'unimate-runtime.json',{'state':folder,'runtime':folder,'python':sys.executable,
                                                     'timeout_seconds':60,'board_limit_mib':11450})
            runner.save(here/'manifest.json',{'prompt':'Test','seed':7})
            runner.save(scratch/'torch-result.json',{})
            child=Mock(pid=4321,returncode=0)
            child.poll.side_effect=[None,0,0] if mode=='ok' else [None,None,None]
            stack.enter_context(patch.object(runner,'gpu_readings',readings))
            stack.enter_context(patch.object(runner,'identity',return_value='123'))
            stack.enter_context(patch.object(runner,'runtime_environment',return_value={}))
            stack.enter_context(patch.object(runner.subprocess,'Popen',return_value=child))
            kill=stack.enter_context(patch.object(runner,'kill_group'))
            code=runner.supervise(here); receipt=runner.load(here/'unimate-telemetry.json')
            return code, receipt, kill.call_count

    def test_inference_stops_on_loss_or_limit_and_succeeds_with_fresh_samples(self):
        for mode,reason in [('loss','telemetry'),('limit','board_limit'),('ok',None)]:
            with self.subTest(mode=mode):
                code,receipt,kills=self.outcome(mode)
                self.assertEqual((code,receipt['failure'],kills), (0,None,0) if mode=='ok' else (1,reason,1))
                if mode=='limit':
                    self.assertEqual(receipt['board_peak_mib'], 11450)


if __name__=='__main__':
    unittest.main()
