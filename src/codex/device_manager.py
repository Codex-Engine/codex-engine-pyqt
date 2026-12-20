from dataclasses import dataclass
import logging
from typing import Optional

from serial.tools.list_ports import comports
from qtstrap import *
from codex import SerialDevice, UnknownDevice, DeviceStates
from .bundles import SigBundle, SlotBundle
from .subscriptions import SubscriptionManager


@dataclass(frozen=True)
class PortRule:
    behavior: str = 'Automatic'
    profile: str = ''
    baud: Optional[int] = None

    def matches(self, device):
        return (self.behavior == 'Assigned' and device.profile_name == self.profile
                and (self.baud is None or int(device.baud) == self.baud))


class DeviceManager(QObject):
    # forward these method calls, for backwards compatibility
    subscribe = SubscriptionManager.subscribe
    subscribe_to = SubscriptionManager.subscribe_to
    ports_changed = Signal()

    @staticmethod
    def profiles():
        return {p.profile_name: p for p in SerialDevice.__subclasses__()}

    @staticmethod
    def profile_names():
        return sorted({p.profile_name: p for p in SerialDevice.__subclasses__()})

    def __init__(self, parent=None, *, port_filter=None):
        super().__init__(parent=parent)
        self.port_filter = port_filter
        self.log = logging.getLogger(__name__)
        self.log.info('Initializing DeviceManager...')

        self.signals = SigBundle({'device_added': [SerialDevice], 'device_removed': [str]})
        self.slots = SlotBundle({'add_device': [SerialDevice], 'remove_device': [str]})
        self.slots.link_to(self)

        self.devices = {}
        self.new_devices = []
        self.first_scan = True
        self.ports = []
        self.port_info = {}
        self.rules = {}
        self.port_errors = {}

        self.sub_manager = SubscriptionManager(self)

        prev = QSettings().value('codex/starting_devices', [])
        if isinstance(prev, str):
            prev = [prev]
        self.starting_devices = prev

        prev = QSettings().value('codex/ignored_ports', [])
        if isinstance(prev, str):
            prev = [prev]
        self.ignored_ports = prev

        self.scan_timer = QTimer()
        self.scan_timer.timeout.connect(lambda: self.scan())
        self.scan_timer.start(250)

        self.update_timer = QTimer()
        self.update_timer.timeout.connect(lambda: self.update())
        self.update_timer.start(1)

        self.sub_manager.check_for_new_subscribers()

        UnknownDevice.register_autodetect_info(self.profiles())

    def set_starting_devices(self, devices):
        self.starting_devices = devices
        QSettings().setValue('codex/starting_devices', devices)

    def set_ignored_ports(self, ports):
        self.ignored_ports = ports
        QSettings().setValue('codex/ignored_ports', ports)

    def set_port_rule(self, port, rule):
        """Replace both legacy settings for just this port. Apply on the next scan."""
        if not port or ':' in port or port == 'DummyPort':
            raise ValueError('Expected a local serial port')
        assigned = [s for s in self.starting_devices if s.split(':')[1:2] != [port]]
        ignored = [p for p in self.ignored_ports if p != port]
        if rule.behavior == 'Assigned':
            if rule.profile not in self.profiles() or (rule.baud is not None and rule.baud <= 0):
                raise ValueError('Invalid device profile or baud rate')
            entry = f'{rule.profile}:{port}'
            assigned.append(entry if rule.baud is None else f'{entry}:{rule.baud}')
        elif rule.behavior == 'Ignore':
            ignored.append(port)
        elif rule.behavior != 'Automatic':
            raise ValueError('Unknown port behavior')
        self.set_starting_devices(assigned)
        self.set_ignored_ports(ignored)

    def _saved_rules(self):
        # Explicit startup assignments historically ran before the ignore list.
        rules = {port: PortRule('Ignore') for port in self.ignored_ports if port}
        for entry in self.starting_devices:
            profile, _, tail = entry.partition(':')
            port, _, baud = tail.partition(':')
            if not port:
                continue
            try:
                rule = PortRule('Assigned', profile, int(baud) if baud else None)
            except ValueError:
                rule = PortRule('Assigned', profile, 0)
            if port == 'DummyPort':
                # Multiple simulated instruments can share this name.
                if self.first_scan:
                    self._open_profile(port, rule)
            else:
                rules[port] = rule
        return rules

    def port_status(self, port):
        if port not in self.port_info:
            return 'Disconnected'
        for device in self.devices.values():
            if device.port == port:
                return 'Connected' if device.active else 'Open failed'
        for probe in self.new_devices:
            if probe.port == port:
                return f'Probing at {probe.baud}'
        if self.rules.get(port, PortRule()).behavior == 'Ignore':
            return 'Ignored'
        return self.port_errors.get(port, 'Not connected')

    def close(self):
        self.scan_timer.stop()
        self.update_timer.stop()
        for probe in self.new_devices:
            probe.close()
        self.new_devices.clear()
        for device in self.devices.values():
            device.close()

    def on_add_device(self, device):
        self.port_errors.pop(device.port, None)
        self.devices[device.guid] = device
        self.signals.device_added.emit(device)

    def on_remove_device(self, guid):
        self.signals.device_removed.emit(guid)
        self.devices[guid].close()
        self.devices.pop(guid)

    def _open_profile(self, port, rule, probe=None):
        driver = self.profiles().get(rule.profile)
        if driver is None or driver is UnknownDevice:
            self.port_errors[port] = f'Unknown profile: {rule.profile}'
            return
        if rule.baud is not None and rule.baud <= 0:
            self.port_errors[port] = 'Invalid baud'
            return
        try:
            if probe is not None:
                device = driver(device=probe)
            elif rule.baud is None:
                device = driver(port=port)
            else:
                device = driver(port=port, baud=rule.baud)
        except Exception:
            self.log.exception('Could not create %s on %s', rule.profile, port)
            self.port_errors[port] = 'Open failed'
            return
        if device.active:
            self.on_add_device(device)
        else:
            self.port_errors[port] = 'Open failed'

    def _apply_port(self, port):
        self.port_errors.pop(port, None)
        for probe in self.new_devices[:]:
            if probe.port == port:
                self.new_devices.remove(probe)
                probe.close()

        rule = self.rules.get(port, PortRule())
        for device in list(self.devices.values()):
            if device.port != port:
                continue
            if port in self.port_info and device.active and rule.matches(device):
                return  # Remembering a live device must not interrupt it.
            self.on_remove_device(device.guid)

        if port not in self.port_info or rule.behavior == 'Ignore':
            return
        if rule.behavior == 'Assigned':
            self._open_profile(port, rule)
            return
        try:
            self.new_devices.append(UnknownDevice(port=port))
        except Exception:
            self.log.exception('New device setup failed at (%s)', port)
            self.port_errors[port] = 'Open failed'

    def scan(self):
        self.sub_manager.check_for_new_subscribers()
        old_info, old_rules = self.port_info, self.rules
        self.port_info = {p.device: p for p in sorted(comports())
                          if self.port_filter is None or self.port_filter(p)}
        self.ports = list(self.port_info)
        self.rules = self._saved_rules()
        self.first_scan = False

        for port in old_info.keys() - self.port_info.keys():
            self._apply_port(port)
        for port in self.ports:
            if port not in old_info or self.rules.get(port) != old_rules.get(port):
                self._apply_port(port)
        # Publish at scan cadence, not on every 1 ms communication tick.
        self.ports_changed.emit()

    def update(self):
        for device in self.new_devices[:]:
            device.communicate()
            if device.state == DeviceStates.enumeration_pending:
                continue
            self.new_devices.remove(device)
            device.close()
            if device.state == DeviceStates.enumeration_failed:
                self.port_errors[device.port] = 'Unrecognized'
            else:
                self._open_profile(device.port, PortRule('Assigned', device.name), probe=device)

        for guid in self.devices.keys():
            self.devices[guid].communicate()
