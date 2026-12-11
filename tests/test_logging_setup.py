"""
tests/test_logging_setup.py

Log calls only queue the record; a background thread writes it. On Bee's slow disk a direct handler's
flush held the brain's event loop (and every video frame) for up to 1.2 s.
"""

import logging
import threading
import time
import unittest

import robonet.logging_setup as ls
from robonet.logging_setup import flush_logging


class _SlowHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.got = []

    def emit(self, record):
        time.sleep(0.5)  # a stuck disk
        self.got.append(record.getMessage())


class TestQueuedLogging(unittest.TestCase):
    """setup_logging on a clean root logger (pytest installs its own handlers first)."""

    def setUp(self):
        root = logging.getLogger()
        self._saved = (root.handlers[:], root.level, ls._root, ls._writer)
        root.handlers.clear()
        ls._root = ls._writer = None
        ls.setup_logging()
        flush_logging(5.0)  # its own startup line, before a test attaches a handler

    def tearDown(self):
        root = logging.getLogger()
        root.handlers[:], level, ls._root, ls._writer = self._saved[0], self._saved[1], self._saved[2], self._saved[3]
        root.setLevel(level)

    def test_a_log_call_does_not_wait_for_a_slow_handler_and_flush_does(self):
        writer = ls._writer
        slow = _SlowHandler()
        writer.handlers.append(slow)
        try:
            t0 = time.perf_counter()
            logging.getLogger('robonet.test').warning('queued %d', 7)
            self.assertLess(time.perf_counter() - t0, 0.05)
            self.assertTrue(flush_logging(5.0))
            self.assertEqual(slow.got, ['queued 7'])
        finally:
            writer.handlers.remove(slow)

    def test_flush_gives_up_after_its_timeout(self):
        writer = ls._writer
        slow = _SlowHandler()
        writer.handlers.append(slow)
        try:
            logging.getLogger('robonet.test').warning('slow one')
            t0 = time.perf_counter()
            self.assertFalse(flush_logging(0.1))
            self.assertLess(time.perf_counter() - t0, 0.3)
            flush_logging(5.0)
        finally:
            writer.handlers.remove(slow)


if __name__ == '__main__':
    unittest.main()
