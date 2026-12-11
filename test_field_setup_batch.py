"""Exercise the pasteable field script against four simulated cameras."""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit

import record
from test_camera_profiles import FakeCamera


class FieldBatchTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parent
        shell = (root / 'tools/setup_pg_abs08041402.sh').read_bytes()
        paste = (root / 'manual/setup_pg_abs08041402_paste.txt').read_bytes()
        self.assertEqual(shell.split(b'\n', 1)[1], paste)
        body = paste.decode('utf-8').splitlines()
        self.assertEqual(body[-2:], ['main()', 'CAMERA_SETUP_PY'])
        self.script = {}
        exec(compile('\n'.join(body[1:-2]), 'field_setup', 'exec'), self.script)
        self.ips = [ip for ip, _ in self.script['TARGETS']]
        self.devices = {ip: FakeCamera() for ip in self.ips}
        for device in self.devices.values():
            device.identity['Model'] = self.script['MODEL']
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        Path('recording.json').write_text(record.render_json_config(), encoding='utf-8')

    def run_batch(self, offline=(), write_disconnect=None, auth_failure=None):
        self.log = io.StringIO()
        self.visited = []
        real_client = record.WisenetProfileClient

        def client(url):
            ip = urlsplit(url).hostname
            self.visited.append(ip)
            if ip in offline:
                return real_client(url)  # Normal record.py network-error wrapping.
            simulated = self.devices[ip].client(url)
            normal_get = simulated.get

            def get(path, params=None):
                if ip == auth_failure:
                    raise record.CameraProfileError('인증 거부')
                if ip == write_disconnect and (params or {}).get('action') in ('update', 'add'):
                    raise ConnectionResetError('simulated disconnect during write')
                return normal_get(path, params)

            simulated.get = get
            return simulated

        self.script['ask'] = lambda _: '1'
        with mock.patch('getpass.getpass', return_value='test-only'), \
                mock.patch.object(record, 'WisenetProfileClient', side_effect=client), \
                mock.patch.object(record._cp_http, 'HTTPSConnection') as https, \
                contextlib.redirect_stdout(self.log):
            https.return_value.connect.side_effect = TimeoutError('simulated unavailable camera')
            self.script['main']()

    def test_offline_middle_camera_skipped_before_writing(self):
        self.run_batch(offline=[self.ips[1]])
        self.assertEqual(self.visited, self.ips)
        self.assertFalse(self.devices[self.ips[1]].writes)
        for ip in (self.ips[0], self.ips[2], self.ips[3]):
            self.assertEqual(self.devices[ip].policy['Channel.0.DefaultProfile'], '4')
        self.assertIn('연결 실패로 건너뜀: ' + self.ips[1], self.log.getvalue())

    def test_disconnect_during_apply_reported_as_uncertain_and_others_finish(self):
        with self.assertRaises(SystemExit) as outcome:
            self.run_batch(write_disconnect=self.ips[1])
        self.assertNotEqual(outcome.exception.code, 0)
        self.assertEqual(self.visited, self.ips)
        self.assertEqual(self.devices[self.ips[3]].policy['Channel.0.DefaultProfile'], '4')
        self.assertIn('작업 중 연결 끊김 · 확인 필요: ' + self.ips[1], self.log.getvalue())

    def test_all_offline_reports_no_success(self):
        with self.assertRaises(SystemExit) as outcome:
            self.run_batch(offline=self.ips)
        self.assertNotEqual(outcome.exception.code, 0)
        self.assertEqual(self.visited, self.ips)
        self.assertIn('프로필 적용 확인: 없음', self.log.getvalue())

    def test_shared_auth_failure_still_stops_batch(self):
        with self.assertRaisesRegex(SystemExit, '인증 거부'):
            self.run_batch(auth_failure=self.ips[1])
        self.assertEqual(self.visited, self.ips[:2])


if __name__ == '__main__':
    unittest.main()
