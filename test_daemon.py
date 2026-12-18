"""Run with Qt, codex and websockets>=15 installed. No physical ports opened."""
import json
import queue
import subprocess
import sys
import unittest
from pathlib import Path


def serve():
    from qtpy.QtCore import QCoreApplication, QObject, Signal
    from codex import DeviceManager, SerialDevice
    from codex.daemon import EngineServer

    class Signals(QObject):
        reading = Signal(dict)
        pulse = Signal()

    class Instrument(SerialDevice):
        profile_name = 'fixture'

        def __init__(self):
            super().__init__(port='DummyPort')
            self.signals = Signals()
            self.row = {}

        def emit_reading(self, value):
            self.row['value'] = value
            self.signals.reading.emit(self.row)
            self.signals.pulse.emit()
            return value

        def replace(self):
            manager.on_remove_device(self.guid)
            manager.on_add_device(Instrument())

    app = QCoreApplication(['test-daemon'])
    manager = DeviceManager(app, port_filter=lambda p: False)
    manager.scan_timer.stop()
    manager.on_add_device(Instrument())
    exports = {'fixture': {'emit_reading': Instrument.emit_reading, 'replace': Instrument.replace}}
    server = EngineServer(manager, exports, port=0, history_size=3)
    print(f'ws://127.0.0.1:{server.server.serverPort()}', flush=True)
    app.exec()


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.process = subprocess.Popen([sys.executable, __file__, '--fixture'], stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.shutdown)
        self.url = self.process.stdout.readline().strip()
        self.assertTrue(self.url.startswith('ws://'))

    def shutdown(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        self.process.stdout.close()

    def test_two_clients(self):
        with Engine(self.url) as a, Engine(self.url) as b:
            d = a['fixture']
            self.assertIn('reading', d.describe()['signals'])
            seen = queue.Queue()
            def receive(row):
                seen.put((row, d.reading.latest()))  # request from inside a callback
            d.reading.connect(receive)
            pulses = queue.Queue()
            b['fixture'].pulse.connect(lambda: pulses.put(True))
            self.assertEqual(b['fixture'].emit_reading(value=42), 42)
            self.assertEqual(seen.get(timeout=2), ({'value': 42}, {'value': 42}))
            self.assertTrue(pulses.get(timeout=2))
            d.reading.disconnect(receive)
            d.emit_reading(43)
            self.assertTrue(pulses.get(timeout=2))
            self.assertTrue(seen.empty())
            with self.assertRaises(EngineError):
                d.call('close')
        with Engine(self.url) as c:
            d = c['fixture']
            self.assertEqual([e['args'][0]['value'] for e in d.reading.history(seconds=30)], [42, 43])
            self.assertEqual(d.reading.history(seconds=0), [])
            for i in range(4):
                d.emit_reading(i)
            self.assertEqual([e['args'][0]['value'] for e in d.reading.history()], [1, 2, 3])
            self.assertEqual(d.pulse.latest(), ())

    def test_lifecycle(self):
        with Engine(self.url) as client:
            old = client['fixture']
            events = queue.Queue()
            client.device_removed.connect(events.put)
            client.device_added.connect(events.put)
            old.replace()
            self.assertEqual(events.get(timeout=2)['id'], old.id)
            self.assertNotEqual(events.get(timeout=2)['id'], old.id)
            with self.assertRaises(EngineError):
                old.emit_reading(1)
            self.assertIsNone(client['fixture'].reading.latest())

    def test_bad_input(self):
        from websockets.sync.client import connect
        from websockets.exceptions import InvalidStatus
        with self.assertRaises(InvalidStatus):
            connect(self.url, origin='http://example.org', proxy=None)
        with connect(self.url, proxy=None) as ws:
            ws.send('bad json')
            self.assertIn('error', json.loads(ws.recv(timeout=2)))
            ws.send('{"id":1,"op":"list"}')
            self.assertEqual(json.loads(ws.recv(timeout=2))['result'][0]['profile_name'], 'fixture')


if __name__ == '__main__' and '--fixture' in sys.argv:
    serve()
else:
    sys.path.insert(0, str(Path(__file__).parent / 'client'))
    from codex_client import Engine, EngineError
    if __name__ == '__main__':
        unittest.main()
