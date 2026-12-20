"""Offline port policy and dock tests. No physical port or user settings access."""
import tempfile
import unittest
from unittest.mock import patch

from qtpy.QtCore import QSettings
from qtpy.QtWidgets import QApplication
from serial.tools.list_ports_common import ListPortInfo

from codex import DeviceManager, SerialDevice, DeviceStates
from codex.device_controls import DeviceControlsWidget, DeviceTree, DeviceManagerSettings, NewDeviceWidget
from codex.device_manager import PortRule
from codex.drivers import DummySerial


class Instrument(SerialDevice):
    profile_name = 'PortFixture'


class Wire(DummySerial):
    def __init__(self, port, baudrate):
        super().__init__(port)
        self.closed = False

    def close(self):
        self.closed = True


class TestPorts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(['test-ports', '-platform', 'offscreen'])
        cls.app.setOrganizationName('CodexTest')
        cls.app.setApplicationName('PortTests')
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, cls.tmp.name)

    def setUp(self):
        QSettings().clear()
        self.ports = []
        listing = patch('codex.device_manager.comports', return_value=self.ports)
        wire = patch('codex.devices.serial_device_base.LocalSerial', side_effect=Wire)
        listing.start()
        self.open = wire.start()
        self.addCleanup(listing.stop)
        self.addCleanup(wire.stop)
        self.manager = self.make_manager()

    def make_manager(self, **kwargs):
        manager = DeviceManager(**kwargs)
        manager.scan_timer.stop()
        manager.update_timer.stop()
        self.addCleanup(manager.close)
        return manager

    def test_saved_assignment_late_arrival_and_reconnect(self):
        self.manager.set_starting_devices(['bad entry', 'PortFixture:COM2:38400'])
        self.manager.set_ignored_ports(['COM2', 'COM3'])
        m = self.make_manager()
        m.scan()
        self.assertEqual(m.port_status('COM2'), 'Disconnected')
        self.ports.extend([ListPortInfo('COM2'), ListPortInfo('COM3')])
        m.scan()
        self.assertEqual(m.port_status('COM3'), 'Ignored')
        self.open.assert_called_once_with(port='COM2', baudrate=38400)
        first, = m.devices.values()
        self.ports.clear()
        m.scan()
        self.assertTrue(first.ser.closed)
        self.assertFalse(m.devices)
        self.ports.append(ListPortInfo('COM2'))
        m.scan()
        second, = m.devices.values()
        self.assertIsNot(first, second)
        self.assertEqual(second.baud, 38400)
        self.assertFalse(m.new_devices)

    def test_ignore_and_automatic_retire_pending_probes(self):
        m = self.manager
        self.ports.append(ListPortInfo('COM1'))
        m.scan()
        first, = m.new_devices
        self.assertEqual(m.port_status('COM1'), 'Probing at 9600')
        first.filter.buffer = '{"update":{"device_info":{"product_name":"PortFixture"}}}'
        self.ports.clear()
        m.scan()
        m.update()
        self.assertTrue(first.ser.closed)
        self.assertFalse(m.new_devices or m.devices)
        self.ports.append(ListPortInfo('COM1'))
        m.scan()
        second, = m.new_devices
        m.set_port_rule('COM1', PortRule('Ignore'))
        m.scan()
        self.assertTrue(second.ser.closed)
        self.assertEqual(m.port_status('COM1'), 'Ignored')
        m.set_port_rule('COM1', PortRule())
        m.scan()
        third, = m.new_devices
        third.state = DeviceStates.enumeration_failed
        m.update()
        m.scan()
        self.assertEqual(m.port_status('COM1'), 'Unrecognized')
        self.assertTrue(third.ser.closed)
        self.assertFalse(m.starting_devices or m.ignored_ports)

    def test_remember_discovered_profile_skips_probe_after_restart(self):
        m = self.manager
        self.ports.append(ListPortInfo('COM4'))
        m.scan()
        probe, = m.new_devices
        probe.ser.read_buffer = '{"update":{"device_info":{"product_name":"PortFixture"}}}'
        probe.last_handshake_time = 0
        m.update()
        live, = m.devices.values()
        self.assertIsInstance(live, Instrument)
        m.set_port_rule(live.port, PortRule('Assigned', live.profile_name, live.baud))
        m.scan()
        self.assertIs(m.devices[live.guid], live)
        m.close()
        restarted = self.make_manager()
        restarted.scan()
        self.assertFalse(restarted.new_devices)
        restored, = restarted.devices.values()
        self.assertIsInstance(restored, Instrument)
        self.assertEqual((restored.port, restored.baud), ('COM4', 9600))

    def test_failed_assignment_does_not_probe_or_publish(self):
        m = self.manager
        self.ports.extend([ListPortInfo('COM1'), ListPortInfo('COM2')])
        m.starting_devices = ['Missing:COM2', 'PortFixture:COM1:9600']
        self.open.side_effect = ValueError('simulated failure')
        with self.assertLogs('codex.device_manager', level='ERROR'):
            m.scan()
        m.scan()
        self.assertEqual(self.open.call_count, 1)
        self.assertFalse(m.devices or m.new_devices)
        self.assertEqual(m.port_status('COM1'), 'Open failed')
        self.assertIn('Missing', m.port_status('COM2'))

    def test_daemon_filter_and_assignment_opt_out(self):
        self.manager.set_starting_devices(['PortFixture:COM1', 'PortFixture:COM2', 'PortFixture:DummyPort'])
        m = self.make_manager(port_filter=lambda p: p.device == 'COM1')
        m.starting_devices = []
        self.ports.extend([ListPortInfo('COM1'), ListPortInfo('COM2')])
        m.scan()
        self.assertEqual(m.ports, ['COM1'])
        probe, = m.new_devices
        m.close()
        self.assertTrue(probe.ser.closed)
        self.assertFalse(m.devices)

    def test_dock_and_remember_live_device(self):
        m = self.manager
        self.app.device_manager = m
        dock = DeviceControlsWidget()
        self.addCleanup(dock.deleteLater)
        editor = dock.findChild(DeviceManagerSettings)
        tree = dock.findChild(DeviceTree)
        manual = dock.findChild(NewDeviceWidget)
        info = ListPortInfo('COM8')
        info.vid, info.pid = 0x1234, 0xABCD
        info.serial_number = 'fixture-8'
        self.ports.append(info)
        for _ in range(3):
            m.scan()
        self.assertIn('fixture-8', editor.details.text())
        self.assertIn('ABCD', editor.details.text())
        editor.behavior.setCurrentText('Assigned')
        editor.profile.setCurrentText('PortFixture')
        editor.baud.setCurrentText('broken')
        self.assertFalse(editor.apply.isEnabled())
        editor.baud.setCurrentText('57600')
        m.scan()
        editor.apply.click()
        m.scan()
        self.assertEqual(editor.rows['COM8'].text(2), 'Connected')
        dev, = m.devices.values()
        self.assertEqual(dev.baud, 57600)
        editor.behavior.setCurrentText('Ignore')
        editor.apply.click()
        m.scan()
        self.assertFalse(tree.nodes)
        self.assertTrue(dev.ser.closed)
        manual.profile.setCurrentText('PortFixture')
        manual.port.setCurrentText('COM8')
        manual.baud.setCurrentText('19200')
        manual.add.click()
        live, = m.devices.values()
        tree.remember_requested.emit(live)
        m.scan()
        self.assertIs(m.devices[live.guid], live)
        self.assertFalse(live.ser.closed)
        self.assertEqual(m.starting_devices, ['PortFixture:COM8:19200'])
        self.assertEqual(m.ignored_ports, [])
        self.ports.clear()
        m.scan()
        self.assertEqual(editor.rows['COM8'].text(2), 'Disconnected')
        editor.behavior.setCurrentText('Automatic')
        editor.apply.click()
        m.scan()
        self.assertFalse(editor.rows)


if __name__ == '__main__':
    unittest.main()
