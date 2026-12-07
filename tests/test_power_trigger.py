import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / 'power-trigger'


class PowerTriggerTest(unittest.TestCase):
    def setUp(self):
        self.upower = Mock(OnBattery=False, LidIsClosed=False)
        self.profiles = Mock(ActiveProfile='balanced')
        self.session = Mock()
        bus = Mock()
        bus.get.side_effect = self.get_object
        self.modules = {'pydbus': Mock(SystemBus=Mock(return_value=bus)), 'gi.repository': Mock()}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.panel = Path(temp.name) / 'panel'
        self.panel.mkdir()
        (self.panel / 'brightness').write_text('730')
        (self.panel / 'max_brightness').write_text('4095')

    def get_object(self, service, path):
        return {
            '/org/freedesktop/UPower': self.upower,
            '/org/freedesktop/UPower/devices/DisplayDevice': Mock(Percentage=80),
            '/org/freedesktop/UPower/PowerProfiles': self.profiles,
            '/org/freedesktop/login1/session/auto': self.session,
        }[path]

    def start(self):
        with patch.dict(sys.modules, self.modules):
            runpy.run_path(str(SCRIPT))
        self.changed = self.upower.PropertiesChanged.connect.call_args.args[0]
        self.changed.__globals__.update(BACKLIGHT_DIR=self.panel.parent, lock_screen=Mock())

    def signal(self, **properties):
        self.changed('org.freedesktop.UPower', properties, [])

    def test_unplug_then_close_and_reopen(self):
        self.start()
        self.signal(OnBattery=True)
        self.assertEqual(self.profiles.ActiveProfile, 'balanced')
        self.session.SetBrightness.assert_not_called()
        self.signal(LidIsClosed=True)
        self.assertEqual(self.profiles.ActiveProfile, 'power-saver')
        (self.panel / 'brightness').write_text('111')
        self.signal(OnBattery=True, LidIsClosed=True)
        self.changed.__globals__['on_resume']()
        self.signal(LidIsClosed=False)
        self.assertEqual(self.profiles.ActiveProfile, 'balanced')
        self.session.SetBrightness.assert_called_once_with('backlight', 'panel', 730)

    def test_plug_in_overrides_closed_lid_settings(self):
        self.start()
        self.signal(LidIsClosed=True)
        self.assertEqual(self.profiles.ActiveProfile, 'balanced')
        self.signal(OnBattery=True)
        self.assertEqual(self.profiles.ActiveProfile, 'power-saver')
        self.signal(OnBattery=False)
        self.signal(LidIsClosed=False)
        self.assertEqual(self.profiles.ActiveProfile, 'performance')
        self.session.SetBrightness.assert_called_once_with('backlight', 'panel', 4095)

    def test_simultaneous_open_and_plug_in(self):
        self.start()
        self.signal(LidIsClosed=True, OnBattery=True)
        self.signal(LidIsClosed=False, OnBattery=False)
        self.assertEqual(self.profiles.ActiveProfile, 'performance')
        self.session.SetBrightness.assert_called_once_with('backlight', 'panel', 4095)

    def test_plug_in_with_open_lid(self):
        self.upower.OnBattery = True
        self.start()
        self.signal(OnBattery=False)
        self.assertEqual(self.profiles.ActiveProfile, 'performance')
        self.session.SetBrightness.assert_called_once_with('backlight', 'panel', 4095)

    def test_brightness_restored_when_already_in_power_saver(self):
        self.profiles.ActiveProfile = 'power-saver'
        self.start()
        self.signal(LidIsClosed=True, OnBattery=True)
        self.signal(LidIsClosed=False)
        self.assertEqual(self.profiles.ActiveProfile, 'power-saver')
        self.session.SetBrightness.assert_called_once_with('backlight', 'panel', 730)
