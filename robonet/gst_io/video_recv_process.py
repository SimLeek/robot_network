"""
robonet/gst_io/video_recv_process.py

The video receive pipeline in its own process. GStreamer's threads there never share a GIL with the
brain, so nothing the brain's Python does (a busy event loop, a slow callback) can delay reading the
socket or decoding; the newest decoded frame goes into shared memory, and a thread in the brain hands it
to the frame callback. Same interface as _VideoRecvPipeline (build, probe, play, stop), so GstReceiver's
decoder selection is unchanged.

Why: with the pipeline in the brain's process, a Python call in a GStreamer thread (the old new-sample
signal, a per-packet pad probe) waited for the GIL while the brain was busy; the UDP socket backed up and
the AI saw video 15-25 s old at a full frame rate (2026-12-11). GIL: revisit in C++ (a native receiver
writing the shared memory directly would need no Python per frame).
"""

from __future__ import annotations

import multiprocessing as mp
import os
import threading
from types import SimpleNamespace
from typing import Callable, Optional

import numpy as np

from robonet.bridge.shmem_channel import ShmemChannel
from robonet.logging_setup import setup_logging

log = setup_logging()

_STOP_CHECK_S = 0.5  # the brain-side thread waits this long at most for a frame before checking for stop


def _child(fields: dict, dec_name: str, shm_name: str, capacity: int, ready, stop, parent: int, frames) -> None:
    """Runs in the spawned process: the real pipeline, writing each decoded frame to shared memory. Ends
    when told to, or when its parent is gone: a brain killed by a signal skips multiprocessing's cleanup,
    and an orphaned receiver kept the video port, so the next brain received nothing (2026-12-11).
    frames: a semaphore released after each write, which wakes the brain-side thread."""
    from robonet.gst_io.receiver_unencrypted import _VideoRecvPipeline

    ch = ShmemChannel(shm_name, capacity, create=False, label='video')
    def on_frame(f):
        ch.write(f.tobytes())
        frames.release()

    pipe = _VideoRecvPipeline(SimpleNamespace(**fields), dec_name, on_frame=on_frame)
    ok = pipe.build() and pipe.probe()
    ready.send(ok)
    if not ok:
        ch.close()
        return
    pipe.play()
    orphaned = False
    while not stop.wait(0.5):
        if os.getppid() != parent:
            orphaned = True
            break
    pipe.stop()
    if orphaned:  # nobody else will remove the segment
        ch.unlink()
    try:
        ch.close()
    except BufferError:  # a frame view still alive at exit; the process is ending anyway
        pass


class VideoRecvProcess:
    """A _VideoRecvPipeline in a child process; frames reach on_frame from a thread of this process."""

    def __init__(self, info, dec_name: str, on_frame: Callable[[np.ndarray], None]):
        self._fields = {k: getattr(info, k) for k in ('video_codec', 'video_port', 'width', 'height')}
        self._dec_name = dec_name
        self._on_frame = on_frame
        self._w, self._h = int(info.width), int(info.height)
        self._ch: Optional[ShmemChannel] = None
        self._proc: Optional[mp.Process] = None
        self._ready = None
        self._stop = None
        self._frames = None
        self._poller: Optional[threading.Thread] = None
        self._polling = threading.Event()

    def build(self) -> bool:
        ctx = mp.get_context('spawn')  # GStreamer is not fork-safe
        capacity = self._w * self._h * 3
        name = f'robonet_vrecv_{os.getpid()}_{self._fields["video_port"]}'
        try:
            self._ch = ShmemChannel(name, capacity, create=True, label='video')
        except FileExistsError:  # left over from a crashed run of this pid / port
            ShmemChannel(name, capacity, create=False).unlink()
            self._ch = ShmemChannel(name, capacity, create=True, label='video')
        self._ready, child_end = ctx.Pipe(duplex=False)
        self._stop = ctx.Event()
        self._frames = ctx.Semaphore(0)
        self._proc = ctx.Process(target=_child, name=f'gst-video-recv-{self._dec_name}', daemon=True,
                                 args=(self._fields, self._dec_name, name, capacity, child_end, self._stop,
                                       os.getpid(), self._frames))
        self._proc.start()
        return True

    def probe(self, timeout_s: float = 20.0) -> bool:
        """The child builds and probes the pipeline (decoder works); True once it says so."""
        if self._ready is None or not self._ready.poll(timeout_s):
            log.warning(f'[gst-recv proc] {self._dec_name}: no answer from the receiver process')
            self.stop()
            return False
        ok = bool(self._ready.recv())
        if not ok:
            self.stop()
        return ok

    def _poll_loop(self) -> None:
        last = self._ch.write_count()
        while self._polling.is_set():
            # blocks until the child wrote a frame (no sleep-polling: a poll interval is added latency)
            if not self._frames.acquire(timeout=_STOP_CHECK_S):
                continue
            while self._frames.acquire(False):  # several written since: deliver only the newest
                pass
            count = self._ch.write_count()
            if count == last:
                continue
            data = self._ch.read()
            last = count
            if data is None or len(data) != self._w * self._h * 3:
                continue
            try:
                self._on_frame(np.frombuffer(data, dtype=np.uint8).reshape(self._h, self._w, 3).copy())
            except Exception as e:
                log.error(f'[gst-recv proc] frame callback error: {e}')

    def play(self) -> None:
        if self._poller is None and self._ch is not None:
            self._polling.set()
            self._poller = threading.Thread(target=self._poll_loop, name='gst-video-proc-poll', daemon=True)
            self._poller.start()

    def stop(self) -> None:
        self._polling.clear()
        if self._poller is not None:
            self._poller.join(timeout=1.0)
            self._poller = None
        if self._stop is not None:
            self._stop.set()
        if self._proc is not None:
            self._proc.join(timeout=3.0)
            if self._proc.is_alive():
                self._proc.terminate()
                self._proc.join(timeout=1.0)
            self._proc = None
        if self._ch is not None:
            self._ch.close()
            self._ch.unlink()
            self._ch = None
