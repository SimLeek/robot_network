"""
tests/test_gst_video_recv_latency.py

A slow frame consumer must not make the received video stale. Real
GStreamer over UDP loopback: a sender streams frames whose brightness
encodes their index at 30 fps; the real _VideoRecvPipeline delivers them
to a callback that takes longer than a frame interval (as the brain's
Python callback does when the GIL is busy). The newest frames delivered
must still be close to what the sender is sending now.

Before the fix the callback ran in the streaming thread, so a slow
callback stopped the socket from being read: the backlog grew by every
frame it could not keep up with, and on the sandbox the AI saw video
15-25 s old at a full frame rate (2026-12-11).
"""

import sys
import threading
import time
import unittest
from unittest.mock import MagicMock

import numpy as np
import gi

gi.require_version('Gst', '1.0')
from gi.repository import Gst  # noqa: E402

from robonet.gst_io.receiver_unencrypted import _VideoRecvPipeline  # noqa: E402
from robonet.gst_io.video_recv_process import VideoRecvProcess  # noqa: E402

W, H, FPS, PORT = 320, 180, 30, 5657
SLOW_S = 0.08  # the callback's time per frame: slower than the 33 ms frame interval


BITS = 10  # the frame index in 10 black / white vertical bars: unique for 1024 frames (34 s)
BAR = W // BITS


def _frame(i: int) -> bytes:
    row = b"".join((b"\xeb" if (i >> b) & 1 else b"\x10") * BAR for b in range(BITS))
    return row * H


def _index(frame) -> int:  # read each bar at its centre (robust to range conversion and blur)
    grey = frame.mean(-1)
    return sum(1 << b for b in range(BITS) if grey[:, b * BAR + BAR // 2].mean() > 128)


class TestSlowConsumerGetsFreshVideo(unittest.TestCase):

    def _ages(self, slow_s: float, gil_hog: bool, pipeline=_VideoRecvPipeline) -> list:
        """Stream 5 s through the real receiver; the age (sent -> delivered) of each frame delivered in the
        last 2 s. slow_s: the callback's time per frame. gil_hog: a Python thread spinning meanwhile (the
        brain's busy main thread), so anything in a GStreamer thread that needs the GIL waits for it."""
        Gst.init(None)
        if not (Gst.ElementFactory.find('vp8enc') and Gst.ElementFactory.find('vp8dec')):
            self.skipTest('vp8enc / vp8dec not installed')
        got = []  # (time received, frame index)

        def on_frame(frame):
            got.append((time.time(), _index(frame)))
            time.sleep(slow_s)

        info = MagicMock(video_codec='vp8', video_port=PORT, width=W, height=H)
        recv = pipeline(info, 'vp8dec', on_frame=on_frame)
        send = Gst.parse_launch(
            f'appsrc name=a is-live=true format=time caps=video/x-raw,format=GRAY8,width={W},height={H},'
            f'framerate={FPS}/1 ! videoconvert ! vp8enc deadline=1 lag-in-frames=0 keyframe-max-dist={FPS} ! '
            f'rtpvp8pay pt=96 ! udpsink host=127.0.0.1 port={PORT} sync=false')
        src = send.get_by_name('a')
        sent = []  # (time sent, index)
        stop = threading.Event()

        def feed():
            i = 0
            while not stop.is_set():
                buf = Gst.Buffer.new_wrapped(_frame(i))
                buf.pts = i * Gst.SECOND // FPS
                buf.duration = Gst.SECOND // FPS
                src.emit('push-buffer', buf)
                sent.append((time.time(), i))
                i += 1
                time.sleep(1.0 / FPS)

        def hog():
            while not stop.is_set():
                sum(range(20000))  # pure Python: holds the GIL between switch intervals

        switch = sys.getswitchinterval()
        try:
            if gil_hog:
                sys.setswitchinterval(0.05)  # the hog keeps the GIL 50 ms at a time, as a busy brain thread
            self.assertTrue(recv.build() and recv.probe(), 'receive pipeline failed to build')
            recv.play()
            send.set_state(Gst.State.PLAYING)
            threading.Thread(target=feed, daemon=True).start()
            if gil_hog:
                threading.Thread(target=hog, daemon=True).start()
            time.sleep(5.0)
        finally:
            stop.set()
            sys.setswitchinterval(switch)
            send.set_state(Gst.State.NULL)
            recv.stop()

        # a starved consumer delivers fewer frames (fine: it skips); what must not happen is old ones
        self.assertGreater(len(got), 5 if gil_hog else 20, 'too few frames delivered')
        sent_at = {i: t_s for t_s, i in sent}
        ages = [t_recv - sent_at[i] for t_recv, i in got
                if t_recv >= got[-1][0] - 2.0 and i in sent_at and sent_at[i] <= t_recv]
        self.assertTrue(ages, 'no recent frames to time')
        return ages

    def test_newest_delivered_frame_stays_fresh_when_the_callback_is_slow(self):
        ages = self._ages(SLOW_S, gil_hog=False)
        self.assertLess(float(np.median(ages)), 0.5,
                        f'delivered video is stale: median age {np.median(ages):.2f} s')

    def test_video_stays_fresh_while_another_python_thread_holds_the_gil(self):
        ages = self._ages(0.0, gil_hog=True)
        self.assertLess(float(np.median(ages)), 0.5,
                        f'delivered video is stale: median age {np.median(ages):.2f} s')


    def test_in_its_own_process_video_stays_fresh_while_this_process_holds_the_gil(self):
        ages = self._ages(0.08, gil_hog=True, pipeline=VideoRecvProcess)
        self.assertLess(float(np.median(ages)), 0.5,
                        f'delivered video is stale: median age {np.median(ages):.2f} s')

    def test_the_receiver_process_and_its_shared_memory_are_gone_after_stop(self):
        import glob
        info = MagicMock(video_codec='vp8', video_port=PORT + 1, width=W, height=H)
        recv = VideoRecvProcess(info, 'vp8dec', on_frame=lambda f: None)
        self.assertTrue(recv.build() and recv.probe())
        recv.play()
        proc = recv._proc
        self.assertTrue(glob.glob(f'/dev/shm/robonet_vrecv_*_{PORT + 1}'))
        recv.stop()
        self.assertFalse(proc.is_alive())
        self.assertFalse(glob.glob(f'/dev/shm/robonet_vrecv_*_{PORT + 1}'))


    def test_the_receiver_process_exits_and_frees_its_port_when_its_parent_dies(self):
        """A brain killed by a signal skips multiprocessing's cleanup; the receiver must not outlive it."""
        import glob
        import os
        import signal
        import subprocess
        import sys
        port = PORT + 2
        code = ("import sys, time; from unittest.mock import MagicMock; "
                "from robonet.gst_io.video_recv_process import VideoRecvProcess\n"
                "if __name__ == '__main__':\n"
                f"    info = MagicMock(video_codec='vp8', video_port={port}, width={W}, height={H})\n"
                "    r = VideoRecvProcess(info, 'vp8dec', lambda f: None)\n"
                "    assert r.build() and r.probe(); r.play()\n"
                "    print('PID', r._proc.pid, flush=True); time.sleep(60)\n")
        parent = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True,
                                  env=dict(os.environ, PYTHONPATH=os.getcwd()))
        line = ''
        while not line.startswith('PID '):  # robonet logs to stdout too
            line = parent.stdout.readline()
            self.assertTrue(line, 'the parent ended before starting the receiver')
        child = int(line.split()[1])
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(child, signal.SIGKILL)
            self.fail('the receiver process outlived its parent')
        self.assertFalse(glob.glob(f'/dev/shm/robonet_vrecv_*_{port}'))


if __name__ == '__main__':
    unittest.main()
