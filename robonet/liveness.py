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


def start(name: str, stall_s: float = 10.0, beat_s: float = 0.5,
          on_stall: Optional[Callable[[], None]] = None) -> asyncio.Task:
    """Watch the running loop; call from a coroutine on that loop."""
    loop = asyncio.get_running_loop()
    last = [time.monotonic()]

    async def beat():
        while True:
            last[0] = time.monotonic()
            await asyncio.sleep(beat_s)

    def check():
        while True:
            time.sleep(beat_s)
            idle = time.monotonic() - last[0]
            if idle > stall_s:
                log.critical(f'[liveness] {name}: event loop has not run for {idle:.1f}s; '
                             f'thread stacks follow, then exit {STALL_EXIT_CODE}')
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
