from qtstrap import *
from codex import DeviceManager
from .device_manager import PortRule

try:
    from serial_monitor import SerialMonitorWidget

    serial_monitor_available = True
except:
    serial_monitor_available = False

try:
    from qtstrap.extras.command_palette import CommandPalette, Command

    command_palette_available = True
except:
    command_palette_available = False


class DeviceTreeWidgetItem(QTreeWidgetItem):
    def __init__(self, parent, device):
        super().__init__(parent)

        self.device = device
        self.guid = device.guid

        self.setText(0, device.profile_name)

        parts = device.port.split('link?')
        port = device.port if (len(parts) == 1) else parts[1]

        self.setText(1, port)


@DeviceManager.subscribe
class DeviceTree(QTreeWidget):
    widget_requested = Signal(object)
    settings_requested = Signal(object)
    remove_requested = Signal(object)
    remember_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setUniformRowHeights(True)
        self.setExpandsOnDoubleClick(False)
        self.setItemsExpandable(False)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setColumnCount(2)
        self.setColumnWidth(0, 150)
        self.setHeaderLabels(['Name', 'Port'])
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.nodes = {}
        self.local_device_root = QTreeWidgetItem(self)
        self.local_device_root.setText(0, 'Local Devices')
        self.remote_device_root = QTreeWidgetItem(self)
        self.remote_device_root.setText(0, 'Remote Devices')

        self.open_monitors = {}

    def device_added(self, device):
        if device.port[:5] == 'ws://':
            parent = self.remote_device_root
        else:
            parent = self.local_device_root

        self.nodes[device.guid] = DeviceTreeWidgetItem(parent, device)
        self.expandAll()

    def device_removed(self, guid):
        if guid in self.nodes:
            item = self.nodes.pop(guid)
            parent = item.parent()
            index = parent.indexOfChild(item)
            parent.takeChild(index)

    def contextMenuEvent(self, event):
        pos = event.globalPos()
        item = self.itemAt(self.viewport().mapFromGlobal(pos))

        if item is self.local_device_root:
            menu = QMenu()
            menu.addAction(QAction('Add device', self))
            menu.addAction(QAction('Rescan ports', self))
            menu.addAction(QAction('Configure', self))
            menu.exec_(pos)

        if item is self.remote_device_root:
            menu = QMenu()
            menu.addAction(QAction('Add device', self))
            menu.addAction(QAction('Configure', self))
            menu.exec_(pos)

        if hasattr(item, 'device'):
            menu = QMenu()

            if hasattr(item.device, 'settings'):
                menu.addAction(QAction('Settings', self, triggered=lambda: self.open_settings(item)))

            if hasattr(item.device, 'widget'):
                menu.addAction(QAction('Open Device Controls', self, triggered=lambda: self.open_widget(item)))

            device = item.device
            if item.parent() == self.local_device_root and device.port != 'DummyPort' and device.active:
                menu.addAction(QAction('Remember this device', menu,
                                       triggered=lambda: self.remember_requested.emit(device)))

            if hasattr(item.device, 'locate'):
                menu.addAction(QAction('Locate Device', self, triggered=item.device.locate))

            if serial_monitor_available:
                menu.addAction(QAction('Open Serial Monitor', self, triggered=lambda: self.open_monitor(item)))
                menu.addAction(QAction('Open Serial Port', self, triggered=lambda: self.open_serial_port(item)))
            menu.addAction(QAction('Remove', self, triggered=lambda: self.remove_clicked(item)))
            menu.exec_(pos)

    def open_settings(self, item):
        if hasattr(item, 'device'):
            if hasattr(item.device, 'widget'):
                print('settings:', item.device.profile_name)

    def open_widget(self, item):
        if hasattr(item, 'device'):
            if hasattr(item.device, 'widget'):
                print('widget:', item.device.profile_name)

    def open_monitor(self, item):
        if serial_monitor_available:
            monitor = SerialMonitorWidget()
            monitor.setWindowTitle(item.device.title)
            item.device.connect_stream(monitor)
            self.open_monitors[item.device.guid] = monitor
            monitor.show()

    def open_serial_port(self, item):
        if serial_monitor_available:
            monitor = SerialMonitorWidget()
            monitor.setWindowTitle(item.device.title)
            item.device.connect_stream(monitor, 'rejected')
            self.open_monitors[item.device.guid] = monitor
            monitor.show()

    def remove_clicked(self, item):
        if hasattr(item, 'device'):
            self.signals.remove_device.emit(item.device.guid)


class CustomListWidget(QWidget):
    list_changed = Signal(list)

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.title = QLabel(title)
        self.list = QListWidget()
        self.line = QLineEdit(self)
        self.line.returnPressed.connect(self.on_add)
        self.add = QPushButton('Add', clicked=self.on_add)

        with CVBoxLayout(self, margins=0) as layout:
            with layout.hbox(margins=0) as layout:
                layout.add(self.title)
            with layout.hbox(margins=0) as layout:
                layout.add(self.line, 1)
                layout.add(self.add)
            layout.add(self.list)

    def contextMenuEvent(self, event: QtGui.QContextMenuEvent) -> None:
        pos = event.globalPos()
        item = self.list.itemAt(self.list.viewport().mapFromGlobal(pos))
        index = self.list.indexFromItem(item).row()

        menu = QMenu()
        menu.addAction(QAction('Remove', self, triggered=lambda: self.on_remove(index)))
        menu.exec_(pos)

    def on_remove(self, index):
        self.list.takeItem(index)
        self.on_change()

    def on_add(self):
        item = self.line.text()
        self.line.clear()
        self.list.addItem(item)
        self.list.sortItems()
        self.on_change()

    def on_change(self):
        new_items = []
        for i in range(self.list.count()):
            new_items.append(self.list.item(i).text())

        self.list_changed.emit(new_items)

    def addItems(self, items):
        if items:
            self.list.addItems(items)


BAUD_RATES = ['9600', '19200', '38400', '115200', '230400', '460800', '1000000']


class DeviceManagerSettings(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.dm = QApplication.instance().device_manager

        self.table = QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(['Port', 'Behavior', 'Status'])
        self.table.header().setStretchLastSection(False)
        self.table.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.setMinimumHeight(95)
        self.rows = {}
        self.selection = None
        self.details = QLabel()
        self.details.setTextFormat(Qt.PlainText)
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.behavior = QComboBox()
        self.behavior.addItems(['Automatic', 'Assigned', 'Ignore'])
        self.profile = QComboBox()
        self.profile.addItems([p for p in self.dm.profile_names() if p != 'no profile'])
        self.baud = QComboBox()
        self.baud.setEditable(True)
        self.baud.addItems(['Default', *BAUD_RATES])
        self.apply = QPushButton('Apply', clicked=self.apply_rule)
        self.editor = QGroupBox('Port settings')
        form = QFormLayout(self.editor)
        form.addRow('Behavior', self.behavior)
        form.addRow('Profile', self.profile)
        form.addRow('Baud', self.baud)
        form.addRow(self.apply)
        with CVBoxLayout(self, margins=0) as layout:
            layout.add(self.table, 1)
            layout.add(self.details)
            layout.add(self.editor)
        self.table.currentItemChanged.connect(self.select_port)
        self.behavior.currentTextChanged.connect(self.validate)
        self.profile.currentTextChanged.connect(self.validate)
        self.baud.currentTextChanged.connect(self.validate)
        self.dm.ports_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        ports = list(self.dm.port_info) + sorted(self.dm.rules.keys() - self.dm.port_info.keys())
        for port in self.rows.keys() - set(ports):
            row = self.rows.pop(port)
            self.table.takeTopLevelItem(self.table.indexOfTopLevelItem(row))
        for port in ports:
            if port not in self.rows:
                self.rows[port] = QTreeWidgetItem(self.table, [port])
            row = self.rows[port]
            rule = self.dm.rules.get(port, PortRule())
            label = rule.behavior
            if rule.behavior == 'Assigned':
                label = f'{rule.profile} @ {rule.baud or "default"}'
            row.setText(1, label)
            row.setText(2, self.dm.port_status(port))
            info = self.dm.port_info.get(port)
            lines = []
            if info:
                for value in (info.description, info.manufacturer):
                    if value and value != 'n/a' and value not in lines:
                        lines.append(value)
                ids = [f'{key} {value:04X}' for key, value in [('VID', info.vid), ('PID', info.pid)]
                       if value is not None]
                if ids:
                    lines.append('  ·  '.join(ids))
                if info.serial_number:
                    lines.append(f'Serial: {info.serial_number}')
            row.setToolTip(0, '\n'.join(lines))
        if ports and not self.table.currentItem():
            self.table.setCurrentItem(self.rows[ports[0]])
        self.select_port()

    def select_port(self):
        row = self.table.currentItem()
        if row is None:
            self.selection = None
            self.editor.setEnabled(False)
            self.details.setText('No local ports or saved assignments.')
            return
        port = row.text(0)
        self.details.setText(row.toolTip(0))
        rule = self.dm.rules.get(port, PortRule())
        if self.selection == (port, rule):
            return  # Status updates must not overwrite edits in progress.
        self.selection = port, rule
        self.editor.setTitle(port)
        self.editor.setEnabled(True)
        self.behavior.setCurrentText(rule.behavior)
        self.profile.setCurrentIndex(self.profile.findText(rule.profile))
        self.baud.setCurrentText(str(rule.baud) if rule.baud else 'Default')
        self.validate()

    def validate(self):
        assigned = self.behavior.currentText() == 'Assigned'
        self.profile.setEnabled(assigned)
        self.baud.setEnabled(assigned)
        baud = self.baud.currentText()
        valid = baud == 'Default' or (baud.isascii() and baud.isdecimal() and len(baud) <= 9 and int(baud) > 0)
        self.apply.setEnabled(not assigned or (self.profile.currentIndex() >= 0 and valid))

    def apply_rule(self):
        port, _ = self.selection
        behavior = self.behavior.currentText()
        if behavior == 'Assigned':
            baud = self.baud.currentText()
            rule = PortRule(behavior, self.profile.currentText(), None if baud == 'Default' else int(baud))
        else:
            rule = PortRule(behavior)
        self.dm.set_port_rule(port, rule)

    def remember(self, device):
        if device.active and self.dm.devices.get(device.guid) is device:
            self.dm.set_port_rule(device.port, PortRule('Assigned', device.profile_name, int(device.baud)))


@DeviceManager.subscribe
class NewDeviceWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)

        self.profile = QComboBox()
        names = [p for p in DeviceManager.profile_names() if p != 'no profile']
        self.profile.addItems(names)

        self.port = QComboBox()
        self.port.addItem('DummyPort')
        self.dm = QApplication.instance().device_manager
        self.dm.ports_changed.connect(self.refresh_ports)
        self.refresh_ports()

        self.baud = QComboBox()
        self.baud.addItems(BAUD_RATES)

        self.add = QPushButton('Add Device', clicked=self.add_pressed)

        with CVBoxLayout(self, margins=0) as layout:
            # layout.add(QLabel('Add a device:'))
            with layout.hbox(margins=0) as layout:
                with layout.vbox(margins=0) as layout:
                    layout.add(QLabel('Profiles:'))
                    layout.add(QLabel('Ports:'))
                    layout.add(QLabel('Baud:'))
                with layout.vbox(margins=0) as layout:
                    with layout.hbox(margins=0) as layout:
                        layout.add(self.profile, 1)
                    with layout.hbox(margins=0) as layout:
                        layout.add(self.port, 1)
                    with layout.hbox(margins=0) as layout:
                        layout.add(self.baud, 1)
                        layout.add(self.add)

    def refresh_ports(self):
        busy = {d.port for d in self.dm.devices.values()} | {d.port for d in self.dm.new_devices}
        ports = ['DummyPort', *[p for p in self.dm.ports if p not in busy]]
        if ports != [self.port.itemText(i) for i in range(self.port.count())]:
            selected = self.port.currentText()
            self.port.clear()
            self.port.addItems(ports)
            self.port.setCurrentText(selected)

    def add_pressed(self):
        profile = self.profile.currentText()
        port = self.port.currentText()
        baud = int(self.baud.currentText())

        device = DeviceManager.profiles()[profile](port=port, baud=baud)
        self.signals.add_device.emit(device)


class DeviceControlsWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent=parent)

        tree = QWidget()
        with CVBoxLayout(tree) as layout:
            layout.add(NewDeviceWidget(self))
            devices = layout.add(DeviceTree(self))

        settings = DeviceManagerSettings(self)
        devices.remember_requested.connect(settings.remember)
        tabs = {
            'Devices': tree,
            'Ports': settings,
        }
        with CVBoxLayout(self) as layout:
            self.tabs = layout.add(PersistentTabWidget('device_control_tabs', tabs=tabs))


class DeviceControlsDockWidget(BaseDockWidget):
    _title = 'Device Controls'
    _starting_area = Qt.RightDockWidgetArea
    _shortcut = 'Ctrl+D'

    def __init__(self, parent=None):
        super().__init__(parent=parent)

        self.setWidget(DeviceControlsWidget(self))

        if command_palette_available:
            self.commands = [
                Command('Device List: Show device list', triggered=self.show, shortcut='Ctrl+D'),
                Command('Device List: Hide device list', triggered=self.hide),
            ]
