"""
robonet/bridge/bridge_control.py

A control connection between the robonet/brain process and a separate
AI process, using multiprocessing.connection -- the same standard-
library family SharedMemory itself lives in, so nothing beyond the
standard library is needed anywhere in this bridge.

Handles exactly what shared memory isn't good at: the one-time
handshake describing which named channels exist and how big they are
(so the AI side can attach by name without hardcoding anything), plus
small, infrequent, arbitrary messages afterward -- status booleans,
lifecycle events. Both directions just send/recv picklable Python
objects; multiprocessing.connection handles framing and serialization.

BridgeServer (robonet/brain side) owns the shared memory channels and
listens; BridgeClient (the AI side) connects to it. Either side dying
must not take the other down: the server keeps listening for a new AI
connection if the current one drops, and reads/writes on either side
return None/False on a dead connection rather than raising.
"""

from __future__ import annotations

import logging
import queue
import socket
import threading
import time
from dataclasses import dataclass
from multiprocessing.connection import Listener, Client, Connection, wait as wait_ready
from typing import Any, Dict, Optional

from robonet.bridge.shmem_channel import ShmemChannel

log = logging.getLogger(__name__)

DEFAULT_ADDRESS = ('localhost', 60067)
DEFAULT_AUTHKEY = b'robonet-ai-bridge'


@dataclass
class ChannelSpec:
    """Describes one shared memory channel for the handshake -- name
    (the actual shared memory segment name) and capacity (must match
    on both sides) are load-bearing; label is just a human/AI-readable
    hint about what the channel carries (e.g. 'video', 'audio')."""
    name: str
    capacity_bytes: int
    label: str


class BridgeServer:
    """The side that owns the shared memory channels -- the robonet/
    brain process. Create channels, start(), then poll .connected or
    recv() for the AI process. Keeps listening for a fresh connection
    if the current one drops, so an AI crash never requires restarting
    the brain side.

    The background accept thread is the sole reader of the raw
    connection (forwarding real messages into a thread-safe queue) --
    it must never also call recv() itself outside of that, or it will
    silently steal messages meant for the public recv() method."""

    def __init__(self, address=DEFAULT_ADDRESS, authkey: bytes = DEFAULT_AUTHKEY):
        self._address = address
        self._authkey = authkey
        self._listener: Optional[Listener] = None
        self._conn: Optional[Connection] = None
        self._conn_lock = threading.Lock()
        self._accept_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._stopped = False
        self._inbox: queue.Queue = queue.Queue()
        self.channels: Dict[str, ShmemChannel] = {}
        self._connected_endpoint: Optional[str] = None  # robonet's own remote-endpoint state, not the AI<->bridge connection
        self._health_last_counts: Dict[str, int] = {}
        self._health_last_time: Optional[float] = None
        self.ai_alive_at: Optional[float] = None    # last heartbeat received from the AI side
        self.ai_wants_control: Optional[str] = None  # last 'ai'/'human' preference reported by the AI side
        self._sticky: Dict[str, Any] = {}  # key -> last message, replayed to every newly-connected AI
        # Wake-up datagrams: after each channel write, one byte to the port the AI side announced
        # ('wake_port'), so it can block until new data instead of polling. UDP and non-blocking, so
        # an AI that stops reading can never make a channel write wait.
        self._wake_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._wake_sock.setblocking(False)
        self._wake_addr: Optional[tuple] = None

    def create_channel(self, name: str, capacity_bytes: int, label: str) -> ShmemChannel:
        """Creates (or recreates) a named shared memory channel this
        server owns. Safe to call before or after start()."""
        if name in self.channels:
            self.channels[name].close()
            self.channels[name].unlink()
        ch = ShmemChannel(name, capacity_bytes, create=True, label=label)
        self.channels[name] = ch
        return ch

    def write_channel(self, name: str, label: str, data: bytes) -> None:
        """Writes to a named channel, creating it (or recreating it
        with more room) automatically the first time, or if a later
        write outgrows the current capacity -- lets a caller forward
        data whose byte size isn't known until the first real payload
        arrives (e.g. AISubSystem.update_frame: frame size depends on
        actual resolution/dtype), without needing to pre-declare a
        channel size up front like create_channel does. Sized with 2x
        slack so typical frame-to-frame jitter (e.g. audio chunk sizes
        varying slightly) doesn't force a recreation on every write."""
        ch = self.channels.get(name)
        if ch is None or len(data) > ch.capacity_bytes:
            capacity = max(len(data) * 2, 4096)
            ch = self.create_channel(name, capacity_bytes=capacity, label=label)
            # An AI that connected before this channel existed (or before
            # it was resized) only saw the old handshake -- re-announce.
            self.send({'event': 'channels', 'channels': self.channel_specs()})
        ch.write(data)
        self._wake()

    def _wake(self) -> None:
        addr = self._wake_addr
        if addr is not None:
            try:
                self._wake_sock.sendto(b'w', addr)
            except OSError:  # buffer full (the AI isn't reading) or nobody listening: the data is in the channel anyway
                pass

    def channel_specs(self) -> list:
        return [ChannelSpec(ch.name, ch.capacity_bytes, ch.label) for ch in self.channels.values()]

    @property
    def connected(self) -> bool:
        with self._conn_lock:
            return self._conn is not None

    def start(self) -> None:
        """Starts listening in the background -- does not block
        waiting for the AI process to actually connect, since it may
        take a while to spin up and the brain must keep running
        normally in the meantime."""
        self._listener = Listener(self._address, authkey=self._authkey)
        self._stop_event.clear()
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True,
                                               name='bridge-accept')
        self._accept_thread.start()
        log.info(f'[bridge] listening for the AI process on {self._address}')

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn = self._listener.accept()
            except OSError:
                break  # the listener itself was closed (stop() was called)
            with self._conn_lock:
                self._conn = conn
            try:
                conn.send({'channels': self.channel_specs()})
                # The earliest point a freshly-connecting AI can learn
                # robonet is running -- regardless of whether robonet
                # actually started 5 seconds or 5 hours before this
                # particular connection landed.
                conn.send({'event': 'start'})
                if self._connected_endpoint is not None:
                    # A late-joining AI would otherwise never learn
                    # about a connection that happened before it
                    # attached -- replay it as a normal connect event,
                    # reusing the exact same callback path.
                    conn.send({'event': 'connect', 'endpoint': self._connected_endpoint})
                for msg in list(self._sticky.values()):
                    conn.send(msg)
            except (OSError, EOFError):
                with self._conn_lock:
                    self._conn = None
                continue  # the AI process vanished before the handshake even landed -- fine, loop and wait for the next one
            log.info('[bridge] AI process connected')
            self._pump_until_disconnect(conn)
            self._wake_addr = None
            with self._conn_lock:
                if self._conn is conn:
                    self._conn = None
            try:
                conn.close()  # after the pump drained its input (a plain close, not a reset)
            except OSError:
                pass
            log.info('[bridge] AI process disconnected')

    def _pump_until_disconnect(self, conn: Connection) -> None:
        """This thread is the ONLY reader of the raw connection while
        it's live -- forwards every real message into a thread-safe
        queue for recv() to consume, and returns as soon as the
        connection dies so _accept_loop can go back to listening for
        the next AI process. send() is unaffected: it's called
        directly from whatever thread wants to send, which is safe as
        long as only one thing ever sends at a time."""
        while not self._stop_event.is_set():
            try:
                if not conn.poll(0.2):
                    continue
                msg = conn.recv()
            except (OSError, EOFError):
                return
            if isinstance(msg, dict) and msg.get('event') == 'wake_port':  # bridge plumbing, not for recv()
                self._wake_addr = ('127.0.0.1', int(msg['port']))
                continue
            self._observe_ai_status(msg)
            self._inbox.put(msg)
        # Stopping: read whatever the AI sent last. Closing a TCP socket with unread input resets the
        # connection, and the AI would then lose what we sent just before (the shutdown event).
        try:
            while conn.poll(0):
                conn.recv_bytes()
        except (OSError, EOFError):
            pass

    def _observe_ai_status(self, msg: Any) -> None:
        """Recognizes the AI side's own status messages and updates
        tracked state -- doesn't consume the message, just observes it
        in passing; it's still forwarded to the inbox for recv()."""
        if not isinstance(msg, dict):
            return
        event = msg.get('event')
        if event == 'heartbeat':
            self.ai_alive_at = time.time()
        elif event == 'want_control':
            self.ai_wants_control = msg.get('value')

    def send(self, message: Any) -> bool:
        """Best-effort: returns False (never raises) if there's no
        connection right now, or if the send fails because the AI
        process just died -- an AI crash must not take the brain
        down."""
        with self._conn_lock:
            conn = self._conn
        if conn is None:
            return False
        try:
            conn.send(message)
            return True
        except (OSError, EOFError):
            return False

    def send_sticky(self, key: str, message: Any) -> bool:
        """send(), and also replay this message to any AI that connects
        later (replacing the previous message under the same key)."""
        self._sticky[key] = message
        return self.send(message)

    def recv(self, timeout_s: float = 0.0) -> Optional[Any]:
        """Non-blocking by default. Returns None if there's nothing
        queued within timeout_s."""
        try:
            if timeout_s > 0:
                return self._inbox.get(timeout=timeout_s)
            return self._inbox.get_nowait()
        except queue.Empty:
            return None

    def notify_connect(self, endpoint_name: str) -> bool:
        """Robonet connected to a remote endpoint (not the AI bridge
        connection itself -- that's connected/handshake above)."""
        self._connected_endpoint = endpoint_name
        return self.send({'event': 'connect', 'endpoint': endpoint_name})

    def notify_disconnect(self) -> bool:
        self._connected_endpoint = None
        return self.send({'event': 'disconnect'})

    def ai_is_alive(self, timeout_s: float = 5.0) -> bool:
        """Whether a heartbeat arrived from the AI side within the
        last timeout_s -- catches a subtler failure than a dropped
        connection: the AI process itself hung (deadlocked, stuck
        processing something) while the connection still looks fine."""
        if self.ai_alive_at is None:
            return False
        return (time.time() - self.ai_alive_at) < timeout_s

    def compute_and_send_health(self) -> bool:
        """Call periodically (the caller decides the interval -- this
        does no timing of its own): computes each channel's write rate
        since the last call and how stale it currently is, and sends
        it to the AI side. Best-effort like send() itself."""
        now = time.time()
        channels_health = {}
        for name, ch in self.channels.items():
            count = ch.write_count()
            last_count = self._health_last_counts.get(name, count)
            elapsed = now - self._health_last_time if self._health_last_time else None
            rate = ((count - last_count) / elapsed) if elapsed and elapsed > 0 else 0.0
            channels_health[ch.label or name] = {
                'framerate': rate,
                'seconds_since_write': ch.seconds_since_write(),
            }
            self._health_last_counts[name] = count
        self._health_last_time = now
        return self.send({'event': 'health', 'channels': channels_health})

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.send({'event': 'shutdown'})  # best-effort -- send() already no-ops safely if nothing's connected
        self._stop_event.set()  # the pump thread drains the connection's input and returns (<= 0.2 s)
        if self._listener is not None:
            # close() alone doesn't wake a thread blocked in accept() on
            # Linux; shutting the listening socket down does.
            sock = getattr(getattr(self._listener, '_listener', None), '_socket', None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                self._listener.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
        with self._conn_lock:  # closed after the pump drained it (see _pump_until_disconnect)
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        self._wake_addr = None
        self._wake_sock.close()
        for ch in self.channels.values():
            ch.close()
            ch.unlink()


class BridgeClient:
    """The AI-process side. Connects to a running BridgeServer, and
    attaches to whatever named channels the handshake describes --
    never hardcodes channel names/sizes, so the AI side doesn't need
    to know robonet's internals, just what channel labels mean."""

    def __init__(self, address=DEFAULT_ADDRESS, authkey: bytes = DEFAULT_AUTHKEY):
        self._address = address
        self._authkey = authkey
        self._conn: Optional[Connection] = None
        self.channels: Dict[str, ShmemChannel] = {}   # keyed by label
        self._specs: Dict[str, ChannelSpec] = {}      # keyed by label
        self._wake: Optional[socket.socket] = None    # receives the server's per-write wake-up bytes

    def connect(self, retry_interval_s: float = 0.5, timeout_s: Optional[float] = None) -> bool:
        """Retries until the robonet/brain process is listening (it
        may not have started yet, or may be mid-restart), or
        timeout_s elapses. Attaches to every channel from the
        handshake -- retries briefly if a channel's segment isn't
        visible to this process yet (a benign race right at startup)."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while deadline is None or time.monotonic() < deadline:
            try:
                self._conn = Client(self._address, authkey=self._authkey)
                break
            except (OSError, ConnectionRefusedError):
                time.sleep(retry_interval_s)
        else:
            return False

        try:
            handshake = self._conn.recv()
        except (OSError, EOFError):
            self._conn = None
            return False

        self.attach(handshake.get('channels', []))
        if self._wake is None:
            self._wake = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._wake.bind(('127.0.0.1', 0))
            self._wake.setblocking(False)
        self.send({'event': 'wake_port', 'port': self._wake.getsockname()[1]})  # older brains ignore it
        return True

    def wait(self, timeout_s: float) -> None:
        """Blocks until the server wrote a channel or sent a message, or timeout_s passes -- what a
        reader loop does instead of sleeping between polls. Drains the wake-up bytes; the caller then
        reads channels / recv() as usual."""
        ready = [c for c in (self._conn, self._wake) if c is not None]
        if not ready:
            time.sleep(timeout_s)
            return
        try:
            wait_ready(ready, timeout_s)
        except OSError:
            time.sleep(timeout_s)
        if self._wake is not None:
            try:
                while self._wake.recv(64):
                    pass
            except OSError:  # BlockingIOError: drained
                pass

    def attach(self, specs) -> None:
        """Attach to every channel in specs, re-attaching any whose
        segment name or size changed (the server re-announces after it
        creates or grows a channel)."""
        for spec in specs:
            old = self._specs.get(spec.label)
            if old is not None and old.name == spec.name and old.capacity_bytes == spec.capacity_bytes \
                    and spec.label in self.channels:
                continue
            if spec.label in self.channels:
                self.channels.pop(spec.label).close()
            self._specs[spec.label] = spec
            for attempt in range(20):
                try:
                    self.channels[spec.label] = ShmemChannel(
                        spec.name, spec.capacity_bytes, create=False)
                    break
                except FileNotFoundError:
                    time.sleep(0.1)
            else:
                log.error(f'[bridge] could not attach to channel {spec.name!r} '
                         f'({spec.label}) after repeated retries')

    def send(self, message: Any) -> bool:
        if self._conn is None:
            return False
        try:
            self._conn.send(message)
            return True
        except (OSError, EOFError):
            self._conn = None
            return False

    def recv(self, timeout_s: float = 0.0) -> Optional[Any]:
        if self._conn is None:
            return None
        try:
            if not self._conn.poll(timeout_s):
                return None
            return self._conn.recv()
        except (OSError, EOFError):
            self._conn = None
            return None

    @property
    def connected(self) -> bool:
        return self._conn is not None

    def close(self) -> None:
        if self._wake is not None:
            self._wake.close()
            self._wake = None
        for ch in self.channels.values():
            ch.close()  # the AI side attaches, never owns -- never unlink()
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None
