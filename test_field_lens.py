"""Regression coverage for the PG field capture: no absolute/query zoom API."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
import xml.etree.ElementTree as ET


# Relevant command/attribute fragments from the operator's camera response.
# In particular, Image.ZoomContinuousAdjust=False does NOT describe PTZ zoom.
FIELD_CGIS = '''<cgis>
<cgi name="image"><submenu name="focus"><action name="control" accesslevel="suser">
<parameter name="Channel" request="true" response="true"><dataType><int min="0" max="0" /></dataType></parameter>
<parameter name="Focus" request="true" response="false"><dataType><enum><entry value="-100" /><entry value="-10" /><entry value="-1" /><entry value="1" /><entry value="10" /><entry value="100" /></enum></dataType></parameter>
<parameter name="Zoom" request="true" response="false"><dataType><enum><entry value="-100" /><entry value="-10" /><entry value="-1" /><entry value="1" /><entry value="10" /><entry value="100" /></enum></dataType></parameter>
<parameter name="Mode" request="true" response="false"><dataType><enum><entry value="SimpleFocus" /><entry value="Reset" /></enum></dataType></parameter>
</action></submenu></cgi>
<cgi name="ptzcontrol"><submenu name="continuous"><action name="control" accesslevel="suser">
<parameter name="Pan" request="true" response="false"><dataType><int min="-6" max="6" /></dataType></parameter>
<parameter name="Tilt" request="true" response="false"><dataType><int min="-6" max="6" /></dataType></parameter>
<parameter name="Zoom" request="true" response="false"><dataType><int min="-4" max="4" /></dataType></parameter>
<parameter name="NormalizedSpeed" request="true" response="false"><dataType><bool true="True" false="False" /></dataType></parameter>
<parameter name="Channel" request="true" response="false"><dataType><int min="0" max="0" /></dataType></parameter>
<parameter name="Duration" request="true" response="false"><dataType><int min="1" max="10" /></dataType></parameter>
</action></submenu></cgi></cgis>'''

FIELD_ATTRIBUTES = '''<attributes>
<group name="Image"><category name="Support"><channel number="0">
<attribute name="SimpleFocus" type="bool" value="True" />
<attribute name="AutoFocus" type="bool" value="False" />
<attribute name="ZoomAdjust" type="bool" value="True" />
<attribute name="ZoomContinuousAdjust" type="bool" value="False" />
</channel></category></group>
<group name="PTZSupport"><category name="Support"><channel number="0">
<attribute name="DigitalZoom" type="bool" value="False" />
<attribute name="Query.Zoom" type="bool" value="False" />
<attribute name="Absolute.Zoom" type="bool" value="False" />
<attribute name="Continuous.Zoom" type="bool" value="True" />
<attribute name="Continuous.ZoomSpeed" type="bool" value="True" />
</channel></category></group></attributes>'''


def load_field_script():
    root = Path(__file__).resolve().parent
    shell = (root / 'tools/setup_pg_abs08041402.sh').read_bytes()
    paste = (root / 'manual/setup_pg_abs08041402_paste.txt').read_bytes()
    assert shell.split(b'\n', 1)[1] == paste, 'Shell and paste script differ'
    body = paste.decode('utf-8').splitlines()
    assert body[-2:] == ['main()', 'CAMERA_SETUP_PY']
    script = {}
    exec(compile('\n'.join(body[1:-2]), 'field_setup', 'exec'), script)
    return script


def attach_lens_capabilities(camera):
    for key, extra in (('cgis', FIELD_CGIS), ('attributes', FIELD_ATTRIBUTES)):
        root = ET.fromstring(getattr(camera, key))
        root.extend(ET.fromstring(extra))
        setattr(camera, key, ET.tostring(root, encoding='unicode'))


class FieldLensTests(unittest.TestCase):
    def setUp(self):
        self.script = load_field_script()
        client = SimpleNamespace(get=mock.Mock(side_effect=[FIELD_CGIS, FIELD_ATTRIBUTES]))
        self.lens = self.script['Lens'](client)
        self.lens.request = mock.Mock(return_value='Success')
        self.sleep = mock.patch.object(self.script['time'], 'sleep').start()
        self.addCleanup(mock.patch.stopall)
        mock.patch('builtins.print').start()

    def test_captured_camera_drives_native_tele_then_stops_then_focuses(self):
        self.assertIsNone(self.lens.optical_limit())
        status = self.lens.zoom_then_focus()
        move = mock.call('ptzcontrol', 'continuous', 'control', Zoom='4',
                         NormalizedSpeed='False', Duration='10')
        stop = mock.call('ptzcontrol', 'continuous', 'control', Zoom='0', NormalizedSpeed='False')
        focus = mock.call('image', 'focus', 'control', Mode='SimpleFocus')
        self.assertEqual(self.lens.request.call_args_list, [move, move, move, stop, focus])
        self.assertEqual(self.sleep.call_args_list, [mock.call(10)] * 3 + [mock.call(2), mock.call(5)])
        self.assertIn('최대 도달은 영상 확인 필요', status)
        self.assertIn('자동 초점 요청 수락', status)
        self.assertNotIn('배 확인', status)

    def test_budget_and_device_duration_range_bound_each_burst(self):
        bounds = self.lens.param('ptzcontrol', 'continuous', 'control', 'Duration').find('dataType/int')
        bounds.set('max', '4')
        self.lens.zoom_then_focus(seconds=9)
        durations = [c.kwargs['Duration'] for c in self.lens.request.call_args_list if 'Duration' in c.kwargs]
        self.assertEqual(durations, ['4', '4', '1'])

    def test_unsupported_feature_does_not_move_even_with_generic_cgi_schema(self):
        for key, value in (('Continuous.Zoom', 'False'), ('Continuous.ZoomSpeed', 'False'), ('DigitalZoom', 'True')):
            with self.subTest(key=key):
                self.lens.attributes = ET.fromstring(FIELD_ATTRIBUTES)
                self.lens.attributes.find(".//attribute[@name='%s']" % key).set('value', value)
                with self.assertRaisesRegex(ValueError, '렌즈를 변경하지'):
                    self.lens.zoom_then_focus()
                self.lens.request.assert_not_called()

    def test_stop_timeout_and_channel_must_be_supported_before_any_move(self):
        cases = [('Zoom', 'min', '1'), ('Duration', 'min', '2'), ('Duration', 'max', '0'),
                 ('Channel', 'min', '1'), ('Zoom', 'max', 'NaN')]
        for key, bound, value in cases:
            with self.subTest(key=key, bound=bound):
                self.lens.schema = ET.fromstring(FIELD_CGIS)
                self.lens.param('ptzcontrol', 'continuous', 'control', key).find('dataType/int').set(bound, value)
                with self.assertRaises(ValueError):
                    self.lens.zoom_then_focus()
                self.lens.request.assert_not_called()

    def test_autofocus_support_required_before_moving(self):
        self.lens.attributes.find(".//attribute[@name='SimpleFocus']").set('value', 'False')
        with self.assertRaisesRegex(ValueError, 'SimpleFocus'):
            self.lens.zoom_then_focus()
        self.lens.request.assert_not_called()

    def test_invalid_budget_does_not_move(self):
        for seconds in (0, 61, True, 1.5):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                self.lens.zoom_then_focus(seconds=seconds)
        self.lens.request.assert_not_called()

    def test_lost_move_reply_still_sends_stop_and_never_focuses(self):
        self.lens.request.side_effect = [TimeoutError('lost reply'), 'Success']
        with self.assertRaises(TimeoutError):
            self.lens.zoom_then_focus()
        self.assertEqual(len(self.lens.request.call_args_list), 2)
        self.assertEqual(self.lens.request.call_args_list[-1].kwargs['Zoom'], '0')

    def test_stop_failure_does_not_autofocus(self):
        self.lens.request.side_effect = ['Success', ConnectionResetError('stop reply lost')]
        with self.assertRaises(ConnectionResetError):
            self.lens.zoom_then_focus(seconds=1)
        self.assertEqual(len(self.lens.request.call_args_list), 2)
        self.assertEqual(self.lens.request.call_args_list[-1].kwargs['Zoom'], '0')

    def test_ctrl_c_stops_and_is_preserved_even_if_stop_fails(self):
        self.sleep.side_effect = KeyboardInterrupt
        self.lens.request.side_effect = ['Success', TimeoutError('stop unreachable')]
        with self.assertRaises(KeyboardInterrupt):
            self.lens.zoom_then_focus()
        self.assertEqual(len(self.lens.request.call_args_list), 2)
        self.assertEqual(self.lens.request.call_args_list[-1].kwargs['Zoom'], '0')

    def test_absolute_query_devices_keep_verified_ratio_path(self):
        ptz = self.lens.schema.find("cgi[@name='ptzcontrol']")
        ptz.append(ET.fromstring('''<submenu name="absolute"><action name="control">
          <parameter name="Zoom" request="true"><dataType><float min="1" max="8"/></dataType></parameter>
          </action></submenu>'''))
        ptz.append(ET.fromstring('''<submenu name="query"><action name="view">
          <parameter name="Query" request="true"><dataType><enum><entry value="Zoom"/></enum></dataType></parameter>
          </action></submenu>'''))
        for key in ('Absolute.Zoom', 'Query.Zoom'):
            self.lens.attributes.find(".//attribute[@name='%s']" % key).set('value', 'True')
        ET.SubElement(self.lens.attributes, 'attribute', name='MaxOpticalZoomRatio', value='3.5')
        self.lens.request.side_effect = ['Success', 'Channel.0.Zoom=3.5', 'Success']
        status = self.lens.zoom_then_focus()
        self.assertIn('최대 줌 3.5배 확인', status)
        self.assertEqual(self.lens.request.call_args_list, [
            mock.call('ptzcontrol', 'absolute', 'control', Zoom='3.5'),
            mock.call('ptzcontrol', 'query', 'view', Query='Zoom'),
            mock.call('image', 'focus', 'control', Mode='SimpleFocus')])


if __name__ == '__main__':
    unittest.main()
