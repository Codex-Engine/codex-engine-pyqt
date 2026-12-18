"""Qt-free client. One socket reader and one ordered callback queue per Engine."""
import itertools
import json
import logging
import queue
import threading
from contextlib import ExitStack
from functools import partial

from websockets.sync.client import connect


log = logging.getLogger(__name__)


class EngineError(RuntimeError):
    pass


class Signal:
    def __init__(self, engine, device, name):
        self.engine = engine
        self.key = dict(device=device, signal=name)
        self.callbacks = ()
        self.lock = threading.Lock()

    def connect(self, callback):
        if not callable(callback):
            raise TypeError('expected a callable')
        with self.lock:
            if callback not in self.callbacks:
                first = not self.callbacks
                self.callbacks += (callback,)
                if first:
                    try:
                        self.engine.request('subscribe', **self.key)
                    except Exception:
                        self.callbacks = ()
                        raise
        return callback

    def disconnect(self, callback):
        with self.lock:
            if callback in self.callbacks:
                self.callbacks = tuple(cb for cb in self.callbacks if cb != callback)
                if not self.callbacks:
                    self.engine.request('unsubscribe', **self.key)

    def history(self, seconds=None, limit=None):
        return self.engine.request('history', **self.key, seconds=seconds, limit=limit)

    def latest(self):
        events = self.history(limit=1)
        if not events:
            return None
        args = events[0]['args']
        return args[0] if len(args) == 1 else tuple(args)


class Device:
    def __init__(self, engine, info):
        self.engine = engine
        self.id = info['id']
        self.info = info

    def describe(self):
        return self.engine.request('describe', device=self.id)

    def call(self, method, *args, **kwargs):
        return self.engine.request('call', device=self.id, method=method, args=args, kwargs=kwargs)

    def __getattr__(self, name):
        if name in self.info['signals']:
            return self.engine._signal(self.id, name)
        if name in self.info['methods']:
            return partial(self.call, name)
        raise AttributeError(name)


class Engine:
    """Connect immediately. Use with ... or close() when finished. Reconnect with a new Engine."""
    def __init__(self, url='ws://127.0.0.1:43001', timeout=5):
        self.timeout = timeout
        self._ids = itertools.count(1)
        self._pending = {}
        self._lock = threading.Lock()
        self._events = queue.Queue(maxsize=1024)
        self._signals = {}
        self.device_added = self._signal('$engine', 'device_added')
        self.device_removed = self._signal('$engine', 'device_removed')
        self._closed = False
        self._stack = ExitStack()
        self._ws = self._stack.enter_context(connect(
            url, open_timeout=timeout, close_timeout=timeout, proxy=None,
            origin=None, max_size=16 * 1024 * 1024))
        threading.Thread(target=self._dispatch, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._stack.close()

    def _signal(self, device, name):
        return self._signals.setdefault((device, name), Signal(self, device, name))

    def _read(self):
        error = 'engine connection closed'
        try:
            for raw in self._ws:
                msg = json.loads(raw)
                if 'event' in msg:
                    e = msg['event']
                    signal = self._signals.get((e['device'], e['signal']))
                    if signal and signal.callbacks:
                        self._events.put_nowait((signal.callbacks, e['args']))
                else:
                    with self._lock:
                        waiter = self._pending.pop(msg['id'], None)
                    if waiter:
                        waiter.put(msg)
        except queue.Full:
            error = 'callback queue overflow; reconnect and check signal history'
            log.error(error)
        except Exception as exc:
            error = f'engine connection lost: {exc}'
        finally:
            with self._lock:
                self._closed = True
                for waiter in self._pending.values():
                    waiter.put({'error': error})
                self._pending.clear()
            self._stack.close()

    def _dispatch(self):
        while not self._closed:
            try:
                callbacks, args = self._events.get(timeout=.25)
            except queue.Empty:
                continue
            for callback in callbacks:
                try:
                    callback(*args)
                except Exception:
                    log.exception('Instrument callback failed')

    def request(self, op, **params):
        rid = next(self._ids)
        waiter = queue.Queue()
        payload = json.dumps(dict(id=rid, op=op, **params), allow_nan=False)
        with self._lock:
            if self._closed:
                raise EngineError('engine connection closed')
            self._pending[rid] = waiter
        try:
            self._ws.send(payload)
            reply = waiter.get(timeout=self.timeout)
            if 'error' in reply:
                raise EngineError(reply['error'])
            return reply['result']
        except queue.Empty as exc:
            raise TimeoutError(op) from exc
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def devices(self):
        return self.request('list')

    def __getitem__(self, key):
        matches = [d for d in self.devices() if key in (d['id'], d['profile_name'])]
        if not matches:
            raise KeyError(key)
        if len(matches) != 1:
            raise ValueError(f'Ambiguous profile {key!r}; use a device id')
        return Device(self, matches[0])
