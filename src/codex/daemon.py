"""Serve application events, not serial streams. One Qt event loop owns all devices."""
import inspect
import json
import logging
import math
from collections import deque
from functools import partial
from itertools import count
from time import time, monotonic
from uuid import uuid4

from qtpy.QtCore import QMetaMethod, QObject
from qtpy.QtNetwork import QHostAddress
from qtpy.QtWebSockets import QWebSocketServer


log = logging.getLogger(__name__)
ENGINE = '$engine'
MAX_PENDING = 2 ** 21


def encode(obj):
    return json.dumps(obj, separators=(',', ':'), allow_nan=False)


def qt_signals(obj):
    """Only the profile's own signals, not QObject lifecycle signals."""
    if obj is None:
        return
    meta = obj.metaObject()
    for index in range(meta.methodOffset(), meta.methodCount()):
        method = meta.method(index)
        if method.methodType() == QMetaMethod.Signal:
            yield bytes(method.name()).decode(), bytes(method.methodSignature()).decode()


class EngineServer(QObject):
    """Exports map profile names to {public name: callable(device, ...)}.

    A method result is its Python return value, not a promise of a serial reply.
    Listen to the corresponding device signal for the hardware response.
    """
    def __init__(self, manager, exports, port=43001, history_size=4096):
        super().__init__(manager)
        self.exports = exports
        self.history_size = history_size
        self.clients = {}  # socket -> set of (instance, signal)
        self.devices = {}
        self.ids = {}
        self.methods = {}
        self.connections = {}
        self.sequence = count(1)
        self.history = {(ENGINE, s): deque(maxlen=history_size) for s in ('device_added', 'device_removed')}
        self.server = QWebSocketServer('Codex Engine', QWebSocketServer.NonSecureMode, self)
        # SSH forwards native clients. A web page must not be able to drive localhost.
        self.server.originAuthenticationRequired.connect(lambda auth: auth.setAllowed(not auth.origin()))
        self.server.newConnection.connect(self.accept)
        if not self.server.listen(QHostAddress.LocalHost, port):
            raise OSError(self.server.errorString())
        manager.signals.device_added.connect(self.add)
        manager.signals.device_removed.connect(self.remove)
        for device in manager.devices.values():
            self.add(device)

    def add(self, device):
        if device.guid in self.ids:
            self.remove(device.guid)
        # A stale proxy must never start addressing a replacement at the same port.
        uid = uuid4().hex
        info = dict(device.description, id=uid)
        self.ids[device.guid] = uid
        self.devices[uid] = info
        self.connections[uid] = []
        self.methods[uid] = {k: partial(fn, device) for k, fn in self.exports.get(device.profile_name, {}).items()}
        info['methods'] = {k: str(inspect.signature(fn)) for k, fn in self.methods[uid].items()}
        info['signals'] = dict(qt_signals(device.signals))
        for name in info['signals']:
            key = (uid, name)
            self.history[key] = deque(maxlen=self.history_size)
            slot = partial(self.publish, key)
            signal = getattr(device.signals, name)
            signal.connect(slot)
            self.connections[uid].append((signal, slot))
        self.publish((ENGINE, 'device_added'), info)

    def remove(self, guid):
        uid = self.ids.pop(guid, None)
        if not uid:
            return
        info = self.devices.pop(uid)
        self.methods.pop(uid)
        for signal, slot in self.connections.pop(uid):
            signal.disconnect(slot)
        for name in info['signals']:
            key = (uid, name)
            del self.history[key]
            for streams in self.clients.values():
                streams.discard(key)
        self.publish((ENGINE, 'device_removed'), info)

    def publish(self, key, *args):
        if key not in self.history:
            return
        event = dict(device=key[0], signal=key[1], args=args, seq=next(self.sequence), time=time())
        try:
            # Snapshot now: some profiles reuse and mutate a single readings dict.
            text = encode(event)
        except (TypeError, ValueError, RecursionError):
            log.exception('Cannot serialize %s', key)
            return
        self.history[key].append((monotonic(), text))
        for socket, streams in list(self.clients.items()):
            if key in streams:
                self.send(socket, '{"event":' + text + '}')

    def accept(self):
        socket = self.server.nextPendingConnection()
        if socket.origin() or socket.requestUrl().path() != '/':
            socket.close()
            socket.deleteLater()
            return
        socket.setMaxAllowedIncomingMessageSize(65536)
        socket.setMaxAllowedIncomingFrameSize(65536)
        self.clients[socket] = set()
        socket.textMessageReceived.connect(partial(self.request, socket))
        socket.disconnected.connect(partial(self.drop, socket))

    def drop(self, socket):
        self.clients.pop(socket, None)
        socket.deleteLater()

    def send(self, socket, text):
        if socket not in self.clients:
            return
        if socket.bytesToWrite() > MAX_PENDING:
            socket.abort()  # never let a stalled reader back up the instrument loop
        else:
            socket.sendTextMessage(text)

    def request(self, socket, text):
        rid = None
        try:
            msg = json.loads(text)
            if type(msg) is not dict or type(msg.get('id')) is not int:
                raise ValueError('Expected an object with integer id')
            rid = msg.pop('id')
            result = self.dispatch(self.clients[socket], **msg)
            reply = encode(dict(id=rid, result=result))
        except Exception as exc:
            reply = encode(dict(id=rid, error=f'{type(exc).__name__}: {exc}'))
        self.send(socket, reply)

    def dispatch(self, streams, op, device=None, signal=None, method=None, args=None, kwargs=None,
                 seconds=None, limit=None):
        if op == 'list':
            return list(self.devices.values())
        if op == 'describe':
            return self.devices[device]
        if op == 'call':
            if args is not None and not isinstance(args, list):
                raise TypeError('args must be a list')
            if kwargs is not None and not isinstance(kwargs, dict):
                raise TypeError('kwargs must be an object')
            fn = self.methods[device][method]
            return fn(*(args or []), **(kwargs or {}))
        key = (device, signal)
        if key not in self.history:
            raise ValueError('Unknown device or signal')
        if op == 'subscribe':
            streams.add(key)
            return True
        if op == 'unsubscribe':
            streams.discard(key)
            return True
        if op == 'history':
            if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
                raise ValueError('Expected nonnegative seconds')
            if limit is None:
                limit = self.history_size
            if type(limit) is not int or limit < 1:
                raise ValueError('Expected positive limit')
            cutoff = monotonic() - seconds if seconds is not None else -math.inf
            rows = []
            for when, text in reversed(self.history[key]):
                if when < cutoff or len(rows) == limit:
                    break
                rows.append(json.loads(text))
            return rows[::-1]
        raise ValueError('Unknown operation')

    def close(self):
        self.server.close()
        for socket in list(self.clients):
            socket.close()
