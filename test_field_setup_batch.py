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
from test_field_lens import load_field_script, attach_lens_capabilities


class FieldBatchTests(unittest.TestCase):
    def setUp(self):
        self.script = load_field_script()
        self.ips = [ip for ip, _ in self.script['TARGETS']]
        self.devices = {ip: FakeCamera() for ip in self.ips}
        for device in self.devices.values():
            device.identity['Model'] = self.script['MODEL']
            attach_lens_capabilities(device)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        Path('recording.json').write_text(record.render_json_config(), encoding='utf-8')

    def run_batch(self, offline=(), write_disconnect=None, auth_failure=None, choice='1', lens_failure=None):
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

        def lens_request(lens, cgi, menu, action, **args):
            if lens.client.host == lens_failure and args.get('Zoom') == '4':
                raise TimeoutError('simulated lost zoom response')
            return 'Success'

        self.script['ask'] = lambda _: choice
        with mock.patch('getpass.getpass', return_value='test-only'), \
                mock.patch.object(record, 'WisenetProfileClient', side_effect=client), \
                mock.patch.object(self.script['Lens'], 'request', autospec=True, side_effect=lens_request), \
                mock.patch('time.sleep'), \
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

    def test_lens_only_skips_offline_and_preserves_profiles_and_configuration(self):
        original = Path('recording.json').read_bytes()
        self.run_batch(offline=[self.ips[1]], choice='3')
        self.assertEqual(self.visited, self.ips)
        self.assertEqual(Path('recording.json').read_bytes(), original)
        self.assertFalse(Path('.camera-profile-backups').exists())
        for device in self.devices.values():
            self.assertFalse(device.writes)
        self.assertIn('프로필 적용 확인: 없음', self.log.getvalue())
        self.assertIn('줌 구동·정지 및 자동 초점 요청 수락: ' + ', '.join([self.ips[0], *self.ips[2:]]), self.log.getvalue())

    def test_zoom_connection_loss_is_reported_and_remaining_cameras_continue(self):
        with self.assertRaises(SystemExit) as outcome:
            self.run_batch(choice='3', lens_failure=self.ips[1])
        self.assertNotEqual(outcome.exception.code, 0)
        self.assertEqual(self.visited, self.ips)
        self.assertIn('렌즈 요청 미완료 · 확인 필요: ' + self.ips[1], self.log.getvalue())
        self.assertIn('줌 구동·정지 및 자동 초점 요청 수락: ' + ', '.join([self.ips[0], *self.ips[2:]]), self.log.getvalue())

    def test_unsupported_zoom_is_not_reported_as_success(self):
        self.devices[self.ips[1]].attributes = self.devices[self.ips[1]].attributes.replace(
            'name="Continuous.Zoom" type="bool" value="True"', 'name="Continuous.Zoom" type="bool" value="False"')
        with self.assertRaises(SystemExit):
            self.run_batch(choice='3')
        self.assertIn('렌즈 요청 미완료 · 확인 필요: ' + self.ips[1], self.log.getvalue())
        self.assertIn('줌 구동·정지 및 자동 초점 요청 수락: ' + ', '.join([self.ips[0], *self.ips[2:]]), self.log.getvalue())

    def test_old_recorder_blocks_profile_setup_before_camera_access(self):
        with mock.patch.object(record, 'CAMERA_PROFILE_PRESET_VERSION', 0):
            with self.assertRaisesRegex(SystemExit, 'record.py'):
                self.run_batch()
        self.assertEqual(self.visited, [])
        self.assertTrue(all(not camera.writes for camera in self.devices.values()))

    def test_lens_only_still_works_with_old_profile_module(self):
        with mock.patch.object(record, 'CAMERA_PROFILE_PRESET_VERSION', 0):
            self.run_batch(choice='3')
        self.assertEqual(self.visited, self.ips)
        self.assertTrue(all(not camera.writes for camera in self.devices.values()))


if __name__ == '__main__':
    unittest.main()
