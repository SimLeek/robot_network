"""Exit a process whose asyncio event loop stops turning.

Input replay and the radio run on the event loop, while video streams from
GStreamer threads. A blocked loop therefore leaves a process that looks alive
(video flowing, pid up) but drops every key and mouse event. ``start`` stamps
the time from a coroutine every ``beat_s``; a daemon thread checks the stamp,
and once the loop has not run for ``stall_s`` it writes every thread's Python
stack to stderr and exits with ``STALL_EXIT_CODE``, which the start scripts
treat as "restart me".
"""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import sys
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

STALL_EXIT_CODE = 70


def _exit() -> None:
    os._exit(STALL_EXIT_CODE)


def start(name: str, stall_s: float = 30.0, beat_s: float = 0.5,
          on_stall: Optional[Callable[[], None]] = None, grace_s: float = 60.0) -> asyncio.Task:
    """Watch the running loop; call from a coroutine on that loop. Not armed for the first
    grace_s: startup (pipeline setup on a busy disk) can block the loop for a while, and an
    exit then only restarts the same startup (the brain was killed this way, 2026-12-01)."""
    loop = asyncio.get_running_loop()
    last = [time.monotonic()]
    armed_at = time.monotonic() + grace_s

    async def beat():
        while True:
            last[0] = time.monotonic()
            await asyncio.sleep(beat_s)

    def check():
        while True:
            time.sleep(beat_s)
            idle = time.monotonic() - last[0]
            if time.monotonic() >= armed_at and idle > stall_s:
                log.critical(f'[liveness] {name}: event loop has not run for {idle:.1f}s; '
                             f'thread stacks follow, then exit {STALL_EXIT_CODE}')
                from robonet.logging_setup import flush_logging
                flush_logging(2.0)  # log calls only queue records; write them before exiting
                for h in logging.getLogger().handlers + log.handlers:
                    try:
                        h.flush()
                    except Exception:
                        pass
                try:
                    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                    sys.stderr.flush()
                except Exception:
                    pass
                (on_stall or _exit)()
                return

    task = loop.create_task(beat())
    threading.Thread(target=check, name=f'liveness-{name}', daemon=True).start()
    return task
