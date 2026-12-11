import atexit
import logging
import queue
import sys
import threading
from logging.handlers import QueueHandler, RotatingFileHandler
from pathlib import Path

_root = None
_writer = None  # the _Writer, once setup_logging installed the queue (not when logging was configured elsewhere)


class _Writer(threading.Thread):
    """Writes queued records to the real handlers, so a log call never waits on the disk: on a slow
    disk a plain handler's flush held the brain's event loop for up to 1.2 s (and every frame with it,
    2026-12-11). An Event in the queue is a flush marker (see flush_logging)."""

    def __init__(self, handlers):
        super().__init__(name='log-writer', daemon=True)
        self.handlers = handlers
        self.queue: 'queue.SimpleQueue' = queue.SimpleQueue()

    def run(self):
        while True:
            item = self.queue.get()
            if isinstance(item, threading.Event):
                for h in self.handlers:
                    try:
                        h.flush()
                    except Exception:
                        pass
                item.set()
                continue
            for h in self.handlers:
                if item.levelno >= h.level:
                    try:
                        h.handle(item)
                    except Exception:
                        pass


def flush_logging(timeout_s: float = 2.0) -> bool:
    """Waits (at most timeout_s) until everything logged so far is written -- before an os._exit, which
    skips atexit. False if the writer did not get there in time (e.g. the disk itself is stuck)."""
    if _writer is None:
        return True
    done = threading.Event()
    _writer.queue.put(done)
    return done.wait(timeout_s)


def setup_logging():
    """Call once from any entry point. Idempotent."""
    global _root
    if _root is not None:
        return _root
    _root = logging.getLogger()
    if _root.handlers:
        return _root
    _root.setLevel(logging.INFO)

    formatter = logging.Formatter('%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s')

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)

    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    fh = RotatingFileHandler(log_dir / "robonet.log", maxBytes=10*1024*1024, backupCount=10)
    fh.setFormatter(formatter)

    global _writer
    _writer = _Writer([ch, fh])
    _writer.start()
    _root.addHandler(QueueHandler(_writer.queue))
    atexit.register(flush_logging)

    logging.getLogger("robonet").info("=== Robonet Logging Initialized (DEBUG/verbose) ===")
    return _root
