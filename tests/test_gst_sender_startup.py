"""
tests/test_gst_sender_startup.py

Pipeline startup must not run on the event loop: building and probing
encoders blocks for seconds, and on the event loop it once stalled the
endpoint past its 30 s liveness limit (2026-12-11). Also: a pipeline that
finishes starting after stop() is stopped instead of installed, and
start() / stop() keep one GLib loop thread instead of leaking one per
connection.
"""

import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from robonet.endpoint.radio_system import HOSTNAME
from robonet.gst_io.streamer_unencrypted import GstSender


def _sender(slow_s: float) -> tuple[GstSender, list]:
    s = GstSender(src_device='ximagesrc', mic_device='default')
    s._receiver_ip = '127.0.0.1'
    s._video_candidates = [('fakeenc', 'h264')]
    s._audio_candidates = []
    made = []

    def slow_start():
        time.sleep(slow_s)
        pipe = MagicMock()
        made.append(pipe)
        return pipe

    s._start_video_pipeline = slow_start
    return s, made


class TestSenderStartup(unittest.TestCase):

    def test_on_ack_returns_at_once_and_the_pipeline_starts_on_its_own_thread(self):
        s, made = _sender(0.5)
        t0 = time.time()
        s._on_ack('x', MagicMock(hostname=HOSTNAME))
        self.assertLess(time.time() - t0, 0.1, '_on_ack blocked on pipeline startup')
        self.assertIsNone(s._vpipe)
        s._starter.join(timeout=3)
        self.assertIs(s._vpipe, made[0])

    def test_a_pipeline_finished_after_stop_is_stopped_not_installed(self):
        s, made = _sender(0.3)
        s._on_ack('x', MagicMock(hostname=HOSTNAME))
        s.stop()
        s._starter.join(timeout=3)
        self.assertIsNone(s._vpipe)
        made[0].stop.assert_called_once()

    def test_start_twice_keeps_one_glib_thread_and_stop_ends_it(self):
        s, _ = _sender(0.0)
        s._root = MagicMock()
        with patch.object(s, '_announce_loop', MagicMock()):
            s.start()
            first = s._glib_thread
            s.start()
            self.assertIs(s._glib_thread, first)
            names = [t.name for t in threading.enumerate()].count('gst-glib')
            self.assertEqual(names, 1)
            s.stop()
        self.assertFalse(first.is_alive())


if __name__ == '__main__':
    unittest.main()
