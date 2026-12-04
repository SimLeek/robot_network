"""
tests/test_robonet_liveness.py

Guards against robonet hanging while it looks alive (pid up, video flowing):
- every pyautogui input call is serialized, so the key watchdog thread and
  the event loop can't use pyautogui's shared Xlib connection at once (that
  race deadlocked the endpoint's loop in keyDown);
- liveness.start fires once the event loop stops running, not before;
- the AI client reconnects after the bridge drops and repeats its last
  control request.
"""

import asyncio
import threading
import time
import unittest

from robonet import liveness
from robonet.bridge.ai_client_base import RobonetAIClient
import robonet.endpoint.desktop_hardware as dh


class _OverlapDetectingGui:
    """Stands in for pyautogui: each call holds for a moment and records if
    another call was inside at the same time."""

    class FailSafeException(Exception):
        pass

    def __init__(self):
        self.inside = 0
        self.overlaps = 0
        self.calls = 0
        self._count_lock = threading.Lock()

    def _call(self, *a, **kw):
        with self._count_lock:
            self.inside += 1
            self.calls += 1
            if self.inside > 1:
                self.overlaps += 1
        time.sleep(0.002)
        with self._count_lock:
            self.inside -= 1

    keyDown = keyUp = moveTo = mouseDown = mouseUp = scroll = moveRel = _call


class _Key:
    def __init__(self, key, pressed):
        self.key, self.pressed, self.modifiers = key, pressed, ''


class TestPyautoguiSerialized(unittest.TestCase):

    def test_watchdog_releases_and_key_events_never_overlap(self):
        fake = _OverlapDetectingGui()
        real = dh.pyautogui
        dh.pyautogui = fake
        try:
            hw = object.__new__(dh.DesktopHw)
            hw._held_keys, hw._held_buttons = {}, set()
            hw.blocked_combos, hw.blocked_presses = [], 0
            stop = threading.Event()

            def watchdog():
                while not stop.is_set():
                    for k in ('a', 'b', 'c'):
                        hw._held_keys.setdefault(k, 0.0)  # long stale: the sweep releases them
                    hw._key_watchdog_sweep(time.monotonic())

            t = threading.Thread(target=watchdog)
            t.start()
            for i in range(150):
                hw._on_key_event('h', _Key('w', i % 2 == 0))
            stop.set()
            t.join()
        finally:
            dh.pyautogui = real
        self.assertGreater(fake.calls, 150)
        self.assertEqual(fake.overlaps, 0)


class TestLiveness(unittest.TestCase):

    def _run(self, block_s):
        fired = threading.Event()

        async def main():
            liveness.start('test', stall_s=0.3, beat_s=0.05, on_stall=fired.set, grace_s=0.0)
            await asyncio.sleep(0.2)
            time.sleep(block_s)  # blocks the loop, like a hung synchronous call
            await asyncio.sleep(0.2)

        asyncio.run(main())
        return fired.is_set()

    def test_a_blocked_loop_is_reported(self):
        self.assertTrue(self._run(block_s=0.8))

    def test_a_running_loop_is_not(self):
        self.assertFalse(self._run(block_s=0.0))


class _FakeBridge:
    def __init__(self):
        self.connected = False
        self.sent = []
        self.channels = {}
        self.connects = 0

    def connect(self, retry_interval_s=0.5, timeout_s=None):
        self.connects += 1
        self.connected = True
        return True

    def recv(self, timeout_s=0.0):
        return None

    def send(self, msg):
        if not self.connected:
            return False
        self.sent.append(msg)
        return True


class _Client(RobonetAIClient):
    def on_robonet_start(self): pass
    def on_robonet_shutdown(self): pass
    def on_robonet_connect(self, endpoint_name): pass
    def on_robonet_disconnect(self): pass


class TestClientReconnect(unittest.TestCase):

    def test_reconnects_and_repeats_the_control_request(self):
        c = _Client()
        c.bridge = _FakeBridge()
        c.bridge.connected = True
        c.set_want_control('ai')
        c.bridge.connected = False  # the brain went away
        c.bridge.sent.clear()
        t = threading.Thread(target=c.run, kwargs={'poll_interval_s': 0.01})
        t.start()
        time.sleep(0.1)
        c.stop()
        t.join()
        self.assertEqual(c.reconnects, 1)
        sent = c.bridge.sent
        want = sent.index({'event': 'want_control', 'value': 'ai'})
        self.assertIn({'event': 'heartbeat'}, sent[:want])  # the brain ignores control from a silent AI


if __name__ == '__main__':
    unittest.main()


class TestLivenessGrace(unittest.TestCase):

    def test_a_stall_inside_the_grace_period_is_ignored(self):
        fired = threading.Event()

        async def main():
            liveness.start('test', stall_s=0.2, beat_s=0.05, on_stall=fired.set, grace_s=5.0)
            time.sleep(0.6)  # blocks the loop during startup
            await asyncio.sleep(0.2)

        asyncio.run(main())
        self.assertFalse(fired.is_set())
