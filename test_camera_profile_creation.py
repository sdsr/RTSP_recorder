"""Missing/existing profile 2/4, strict creation firmware, and diagnostic privacy."""
import copy
import json
import unittest
from unittest import mock

from test_camera_profiles import FakeCamera, ProfileFixture, record


class StrictCreationCamera(FakeCamera):
    def __init__(self):
        super().__init__()
        self.drop_add = False
        self.add_error = None
        self.return_profile = '4'
        self.creation_defaults = None

    def client(self, url):
        client = super().client(url)
        original_get = client.get

        def get(path, params=None):
            params = dict(params or {})
            if params.get('action') == 'add':
                self.assert_minimal(params)
                if self.drop_add or self.add_error:
                    self.writes.append(copy.deepcopy(params))
                    return self.add_error or 'OK'
                reply = original_get(path, params)
                if self.creation_defaults is not None:
                    self.profiles[params['Profile']].update(self.creation_defaults)
                if self.return_profile is not None:
                    return 'Profile=' + self.return_profile + '\nOK'
                return reply
            return original_get(path, params)

        client.get = get
        return client

    def assert_minimal(self, params):
        if set(params) != {'msubmenu', 'action', 'Channel', 'Profile', 'Name', 'EncodingType'}:
            raise AssertionError('Encoder fields must be configured after creation')
        names = {row.get('Name', '').casefold() for row in self.profiles.values()}
        if params['Name'].casefold() in names:
            raise AssertionError('Profile names must be unique')


class ProfileCreationTests(ProfileFixture):
    def setUp(self):
        super().setUp()
        self.camera = StrictCreationCamera()

    def test_default_ten_and_existing_4k_name_do_not_block_two_four(self):
        self.camera.profiles['10'] = dict(self.camera.profiles['2'], Name='4K', IsFixedProfile='False')
        self.camera.policy['Channel.0.DefaultProfile'] = '10'
        original = copy.deepcopy(self.camera.profiles)
        plan = self.plan()
        self.assertEqual(plan['targets']['4']['Name'], '4K-4')
        self.manager.apply(plan['token'])
        self.assertEqual(self.camera.profiles['2']['Resolution'], '1280x720')
        self.assertEqual(self.camera.profiles['2']['FrameRate'], '15')
        self.assertEqual(self.camera.profiles['4']['Resolution'], '3840x2160')
        self.assertEqual(self.camera.profiles['4']['FrameRate'], '30')
        for pid in ('1', '3', '10'):
            self.assertEqual(self.camera.profiles[pid], original[pid])
        self.assertEqual(self.camera.policy['Channel.0.DefaultProfile'], '4')
        self.assertEqual([w.get('Profile') for w in self.camera.writes], ['4', '4', '2', None])
        self.assertFalse(any('ViewModeType' in w or 'RTPMulticastEnable' in w for w in self.camera.writes))

    def test_missing_two_and_four_are_both_created_without_copy_source(self):
        del self.camera.profiles['2']
        self.camera.return_profile = None
        self.manager.apply(self.plan()['token'])
        self.assertEqual([(w['action'], w.get('Profile')) for w in self.camera.writes],
                         [('add', '4'), ('update', '4'), ('add', '2'), ('update', '2'), ('set', None)])
        self.assertEqual(self.camera.profiles['2']['FrameRate'], '15')
        self.assertEqual(self.camera.profiles['4']['FrameRate'], '30')

    def test_existing_target_names_and_unrequested_target_fields_are_preserved(self):
        self.camera.profiles['4'] = dict(self.camera.profiles['2'], Name='Existing-four', IsFixedProfile='False',
                                        ViewModeType='ExistingView', AudioInputEnable='True')
        self.camera.profiles['2'].update(Name='Existing-two', RTPMulticastEnable='True')
        plan = self.plan()
        self.assertNotIn('Name', plan['targets']['2'])
        self.assertNotIn('Name', plan['targets']['4'])
        self.manager.apply(plan['token'])
        self.assertFalse(any(w['action'] == 'add' for w in self.camera.writes))
        self.assertEqual(self.camera.profiles['4']['Name'], 'Existing-four')
        self.assertEqual(self.camera.profiles['4']['ViewModeType'], 'ExistingView')
        self.assertEqual(self.camera.profiles['4']['AudioInputEnable'], 'True')
        self.assertEqual(self.camera.profiles['2']['Name'], 'Existing-two')
        self.assertEqual(self.camera.profiles['2']['RTPMulticastEnable'], 'True')

    def test_name_collision_chain_is_resolved_and_second_plan_is_idempotent(self):
        self.camera.profiles['7'] = dict(self.camera.profiles['2'], Name='4K')
        self.camera.profiles['8'] = dict(self.camera.profiles['2'], Name='4k-4')
        plan = self.plan()
        self.assertEqual(plan['targets']['4']['Name'], '4K-4-2')
        self.manager.apply(plan['token'])
        self.camera.writes.clear()
        self.manager.apply(self.plan()['token'])
        self.assertEqual(self.camera.writes, [])

    def test_capacity_limit_fails_before_writing_or_deleting(self):
        self.camera.attributes = self.camera.attributes.replace('name="MaxProfile" value="10"', 'name="MaxProfile" value="3"')
        with self.assertRaisesRegex(record.CameraProfileError, '개수 한도'):
            self.plan()
        self.assertFalse(self.camera.writes)

    def test_missing_number_requires_device_support_and_fixed_codec_is_not_overridden(self):
        self.camera.attributes = self.camera.attributes.replace('name="ProfileAddByIndex" value="True"', 'name="ProfileAddByIndex" value="False"')
        with self.assertRaisesRegex(record.CameraProfileError, '지정해서 생성'):
            self.plan()
        self.camera = StrictCreationCamera()
        self.camera.profiles['2']['EncodingType'] = 'H265'
        with self.assertRaisesRegex(record.CameraProfileError, '고정 프로파일'):
            self.plan()
        self.assertFalse(self.camera.writes)

    def test_camera_rejection_reports_safe_code_stage_and_field_without_echoing_body(self):
        self.camera.add_error = 'NG [InvalidParameter] Name PRIVATE_SECRET http://admin:PRIVATE_PASSWORD@192.0.2.1'
        with self.assertRaises(record.CameraProfileError) as caught:
            self.manager.apply(self.plan()['token'])
        message = str(caught.exception)
        for expected in ('4번 프로파일 생성 요청', 'CGI InvalidParameter', 'Name'):
            self.assertIn(expected, message)
        _, journal = self.journal()
        self.assertEqual(journal['failure']['stage'], '프로파일 생성 요청')
        self.assertEqual(journal['failure']['profile'], '4')
        self.assertNotIn('PRIVATE_', message + json.dumps(journal))
        self.assertEqual(len(self.camera.writes), 1)
        self.assertNotIn('4', self.camera.profiles)

    def test_ack_without_created_profile_reports_missing_profile_and_does_not_retry(self):
        self.camera.drop_add = True
        with self.assertRaisesRegex(record.CameraProfileError, '4번 프로파일이 재조회 목록에 없습니다'):
            self.manager.apply(self.plan()['token'])
        _, journal = self.journal()
        self.assertEqual(journal['failure']['stage'], '프로파일 생성 검증')
        self.assertFalse(journal['steps'][0]['verified'])
        self.assertNotIn('4', journal['steps'][0]['after_profiles'])
        self.assertEqual(len(self.camera.writes), 1)

    def test_wrong_returned_number_stops_before_update_or_default_change(self):
        self.camera.return_profile = '5'
        with self.assertRaisesRegex(record.CameraProfileError, '다른 프로필 번호'):
            self.manager.apply(self.plan()['token'])
        self.assertEqual(len(self.camera.writes), 1)
        self.assertEqual(self.camera.policy['Channel.0.DefaultProfile'], '2')

    def test_reported_4k30_gov30_profile_is_not_reconfigured(self):
        # Relevant values from the 2026-12-11 field response. 4K/30 is already
        # correct; GOP=30 is not part of the user's requested preset.
        self.camera.profiles['4'] = {
            'Name': '4K', 'EncodingType': 'H264', 'Resolution': '3840x2160',
            'FrameRate': '30', 'Bitrate': '8192', 'H264.GOVLength': '30',
            'H264.Profile': 'High', 'H264.SmartCodecEnable': 'False',
            'H264.DynamicFPSEnable': 'False', 'H264.DynamicGOVEnable': 'False',
            'H264.DynamicGOVLength': '240', 'IsFixedProfile': 'False'}
        original_four = copy.deepcopy(self.camera.profiles['4'])
        plan = self.plan()
        self.assertEqual([change['profile'] for change in plan['changes']], ['2'])
        self.manager.apply(plan['token'])
        self.assertEqual(self.camera.profiles['4'], original_four)
        self.assertEqual(self.camera.writes, [
            {'msubmenu': 'videoprofile', 'action': 'update', 'Channel': '0',
             'Profile': '2', 'Resolution': '1280x720', 'FrameRate': '15'},
            {'msubmenu': 'videoprofilepolicy', 'action': 'set', 'Channel': '0', 'DefaultProfile': '4'}])
        _, journal = self.journal()
        self.assertEqual(journal['steps'][0]['requested_settings'],
                         {'Resolution': '1280x720', 'FrameRate': '15'})

    def test_new_profile_already_created_at_target_needs_no_update(self):
        self.camera.creation_defaults = {'Resolution': '3840x2160', 'FrameRate': '30',
                                         'Bitrate': '8192', 'H264.GOVLength': '30'}
        self.manager.apply(self.plan()['token'])
        self.assertEqual([(w['action'], w.get('Profile')) for w in self.camera.writes],
                         [('add', '4'), ('update', '2'), ('set', None)])
        self.assertEqual(self.camera.profiles['4']['H264.GOVLength'], '30')

    def test_already_matching_profiles_keep_all_optional_encoder_controls(self):
        self.camera.profiles['4'] = dict(self.camera.profiles['2'], Name='4K', IsFixedProfile='False',
                                        **{'H264.GOVLength': '30'})
        self.camera.profiles['2'].update(Resolution='1280x720', FrameRate='15',
                                         **{'H264.GOVLength': '17', 'H264.DynamicGOVEnable': 'True'})
        self.camera.policy['Channel.0.DefaultProfile'] = '4'
        original = copy.deepcopy(self.camera.profiles)
        plan = self.plan()
        self.assertEqual(plan['changes'], [])
        self.manager.apply(plan['token'])
        self.assertEqual(self.camera.writes, [])
        self.assertEqual(self.camera.profiles, original)

    def test_preset_does_not_require_optional_bitrate_or_gov_controls(self):
        snapshot = self.manager.read('cam1')
        snapshot['capabilities']['parameters'] = ['EncodingType', 'Resolution', 'FrameRate', 'Name']
        snapshot['capabilities'].update(bitrate=[], gov=[])
        targets, _ = record._camera_profile_targets(snapshot)
        self.assertEqual(set(targets['4']), {'EncodingType', 'Resolution', 'FrameRate', 'Name'})
        self.assertEqual(set(targets['2']), {'EncodingType', 'Resolution', 'FrameRate'})

    def test_different_initial_presets_converge_to_the_same_requested_result(self):
        starts = (
            ('H264', '3840x2160', '30', 'H265', '1920x1080', '10', '10'),
            ('MJPEG', '640x480', '5', 'H264', '1280x720', '15', '1'),
            ('H264', '1920x1080', '25', 'MJPEG', '640x480', '1', '2'),
            ('H264', '1280x720', '15', 'H264', '3840x2160', '30', '4'),
        )
        for two_codec, two_res, two_fps, four_codec, four_res, four_fps, default in starts:
            with self.subTest(initial=(two_codec, two_res, four_codec, four_res, default)):
                self.camera = StrictCreationCamera()
                self.camera.profiles['2'].update(EncodingType=two_codec, Resolution=two_res,
                                                FrameRate=two_fps, IsFixedProfile='False')
                self.camera.profiles['4'] = dict(self.camera.profiles['2'], Name='Existing-four',
                    EncodingType=four_codec, Resolution=four_res, FrameRate=four_fps)
                self.camera.profiles['10'] = dict(self.camera.profiles['2'], Name='Unrelated-ten')
                self.camera.policy['Channel.0.DefaultProfile'] = default
                untouched = {p: copy.deepcopy(self.camera.profiles[p]) for p in ('1', '3', '10')}
                self.manager.apply(self.plan()['token'])
                for pid, resolution, fps in (('2', '1280x720', '15'), ('4', '3840x2160', '30')):
                    row = self.camera.profiles[pid]
                    self.assertEqual((row['EncodingType'], row['Resolution'], row['FrameRate']),
                                     ('H264', resolution, fps))
                self.assertEqual(self.camera.policy['Channel.0.DefaultProfile'], '4')
                for pid, original in untouched.items():
                    self.assertEqual(self.camera.profiles[pid], original)
                for write in self.camera.writes:
                    if write['msubmenu'] == 'videoprofile':
                        self.assertTrue(set(write) <= {'msubmenu', 'action', 'Channel', 'Profile',
                                                       'EncodingType', 'Resolution', 'FrameRate'})


class ProfileResponseTests(unittest.TestCase):
    def test_standard_multiline_sunapi_code_and_details_are_decoded(self):
        for status in (200, 400):
            error = record._camera_profile_response_error(status,
                'NG\r\nError Code: 608\r\nError Details:\r\nH264.DynamicGOVEnable PRIVATE_SECRET\r\n')
            self.assertIn('CGI 608', str(error))
            self.assertIn('지원하지 않는 기능', str(error))
            self.assertIn('H264.DynamicGOVEnable', str(error))
            self.assertNotIn('PRIVATE_', str(error))
        error = record._camera_profile_response_error(200, 'Error Code: 604\nError Details:\nFrameRate')
        self.assertIn('CGI 604', str(error))
        self.assertIn('설정값 오류', str(error))

    def test_standard_json_error_and_acknowledgement(self):
        value = json.dumps({'Response': 'Fail', 'Error': {'Code': 613, 'Details': 'FrameRate PRIVATE_SECRET'}})
        error = record._camera_profile_response_error(200, value)
        self.assertIn('CGI 613', str(error))
        self.assertIn('동시 설정 불가', str(error))
        self.assertNotIn('PRIVATE_', str(error))
        with self.assertRaisesRegex(record.CameraProfileError, 'CGI 613'):
            record._camera_profile_write_ack(value)
        record._camera_profile_write_ack('{"Response":"Success","Profile":4}', '4')
        with self.assertRaisesRegex(record.CameraProfileError, '다른 프로필 번호'):
            record._camera_profile_write_ack('{"Response":"Success","Profile":5}', '4')

    def test_http_and_cgi_rejection_include_only_allowlisted_details(self):
        for status in (200, 400, 403, 422, 500):
            error = record._camera_profile_response_error(status, 'NG [Invalid Value] H264.GOVLength PRIVATE_ERROR')
            self.assertIn('HTTP ' + str(status), str(error))
            self.assertIn('InvalidValue', str(error))
            self.assertIn('H264.GOVLength', str(error))
            self.assertNotIn('PRIVATE_', str(error))
        self.assertIn('CGI -17', str(record._camera_profile_response_error(200, 'ErrorCode=-17\nErrorMessage=PRIVATE_ERROR')))

    def test_ack_accepts_documented_text_and_rejects_errors_unknowns_or_wrong_ids(self):
        for value in ('OK', 'Success', 'Profile=4\nOK', 'Channel.0.Profile=4\nOK'):
            record._camera_profile_write_ack(value, '4')
        for value in ('', 'UNKNOWN PRIVATE', 'Error=InvalidParameter', 'NG [400] Name', 'Profile=5\nOK'):
            with self.assertRaises(record.CameraProfileError):
                record._camera_profile_write_ack(value, '4')

    def test_real_transport_extracts_cgi_error_from_http_400_without_retry(self):
        connection = mock.Mock()
        connection.sock.getpeercert.return_value = b'TEST_CERT'
        response = mock.Mock(status=400)
        response.read.return_value = b'NG [InvalidParameter] Name PRIVATE_SECRET'
        connection.getresponse.return_value = response
        with mock.patch.object(record._cp_http, 'HTTPSConnection', return_value=connection) as factory:
            client = record.WisenetProfileClient('rtsp://admin:PRIVATE_PASSWORD@192.0.2.1/profile4/media.smp')
            with self.assertRaises(record.CameraProfileError) as caught:
                client.get('/stw-cgi/media.cgi', {'msubmenu': 'videoprofile', 'action': 'add'})
            self.assertIn('HTTP 400', str(caught.exception))
            self.assertIn('InvalidParameter', str(caught.exception))
            self.assertNotIn('PRIVATE_', str(caught.exception))
            self.assertEqual(factory.call_count, 1)
            connection.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
