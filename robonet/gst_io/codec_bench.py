"""
robonet/gst_io/codec_bench.py

Times every installed video encoder with every installed decoder for its codec, end to end over local
RTP, with robonet's own encoder settings (configure_video_encoder) and its real receive pipeline
(_VideoRecvPipeline): frames carry their index in black / white bars, so each decoded frame's age
(pushed -> decoded) is measured exactly. Results go to a JSON file; when it exists, the sender and the
receiver try codecs lowest p95 frame age first (ordered_by_bench) instead of the built-in order.

    python -m robonet.gst_io.codec_bench [--width 1920 --height 1080 --fps 30 --seconds 4]
        [--out ~/.config/robonet/codec_bench.json]

Why: an encoder that probes fine can still be slow, or buffer frames (vp8enc's defaults look ahead 25
frames); a probe only says it runs, this says how fast. Run it once per machine, and again after a
driver or GStreamer update.
"""

from __future__ import annotations

import argparse
import json
import statistics as st
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import gi

gi.require_version('Gst', '1.0')
from gi.repository import Gst  # noqa: E402

import numpy as np  # noqa: E402

BENCH_PATH = Path.home() / '.config' / 'robonet' / 'codec_bench.json'
BITS = 10  # frame index in 10 bars: unique for 1024 frames


def _frame(i: int, w: int, h: int) -> bytes:
    bar = w // BITS
    row = b''.join((b'\xeb' if (i >> b) & 1 else b'\x10') * bar for b in range(BITS))
    return (row + b'\x10' * (w - len(row))) * h


def _index(frame: np.ndarray, w: int) -> int:
    bar = w // BITS
    grey = frame.mean(-1)
    return sum(1 << b for b in range(BITS) if grey[:, b * bar + bar // 2].mean() > 128)


def bench_pair(enc_name: str, codec: str, dec_name: str, width: int, height: int, fps: int,
               seconds: float, port: int, bitrate: int) -> dict:
    """One encoder -> RTP -> decoder chain: median / p95 frame age (s) and the share of frames delivered."""
    from robonet.gst_io.receiver_unencrypted import _VideoRecvPipeline
    from robonet.gst_io.streamer_unencrypted import _rtp_pay_name, configure_video_encoder

    got = []  # (time decoded, index)
    info = SimpleNamespace(video_codec=codec, video_port=port, width=width, height=height)
    recv = _VideoRecvPipeline(info, dec_name, on_frame=lambda f: got.append((time.time(), _index(f, width))))
    fmt = 'NV12' if enc_name in ('nvh264enc', 'nvh265enc') else 'I420'
    send = Gst.parse_launch(
        f'appsrc name=a is-live=true format=time caps=video/x-raw,format=GRAY8,width={width},height={height},'
        f'framerate={fps}/1 ! videoconvert ! video/x-raw,format={fmt} ! {enc_name} name=e ! '
        f'{_rtp_pay_name(codec)} name=p pt=96 ! udpsink host=127.0.0.1 port={port} sync=false')
    configure_video_encoder(send.get_by_name('e'), enc_name, fps, bitrate)
    if codec == 'h264':
        send.get_by_name('p').set_property('config-interval', 1)
    src = send.get_by_name('a')
    sent, stop = {}, threading.Event()

    def feed():
        i = 0
        while not stop.is_set():
            buf = Gst.Buffer.new_wrapped(_frame(i, width, height))
            buf.pts, buf.duration = i * Gst.SECOND // fps, Gst.SECOND // fps
            sent[i % (1 << BITS)] = time.time()
            src.emit('push-buffer', buf)
            i += 1
            time.sleep(1.0 / fps)

    out = {'encoder': enc_name, 'decoder': dec_name, 'codec': codec, 'ok': False}
    try:
        if not (recv.build() and recv.probe()):
            out['error'] = 'decoder failed to start'
            return out
        recv.play()
        if send.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            out['error'] = 'encoder failed to start'
            return out
        th = threading.Thread(target=feed, daemon=True)
        th.start()
        time.sleep(seconds)
    finally:
        stop.set()
        send.set_state(Gst.State.NULL)
        recv.stop()
    t_end = max((t for t, _ in got), default=0)
    ages = [t - sent[i] for t, i in got if t > t_end - seconds / 2 and i in sent and 0 <= t - sent[i] < 5]
    if not ages:
        out['error'] = 'no frames decoded'
        return out
    out.update(ok=True, median_s=round(st.median(ages), 4), p95_s=round(float(np.percentile(ages, 95)), 4),
               delivered=round(len(got) / max(1, seconds * fps), 3))
    return out


def run(width: int, height: int, fps: int, seconds: float, bitrate: int, port: int = 5690) -> dict:
    from robonet.gst_io.receiver_unencrypted import _video_decoder_candidates
    from robonet.gst_io.streamer_unencrypted import _video_encoder_candidates

    Gst.init(None)
    rows = []
    for enc_name, codec in _video_encoder_candidates():
        for dec_name in _video_decoder_candidates(codec):
            r = bench_pair(enc_name, codec, dec_name, width, height, fps, seconds, port, bitrate)
            print(json.dumps(r), flush=True)
            rows.append(r)
            port += 2
    return {'t': time.time(), 'width': width, 'height': height, 'fps': fps, 'bitrate': bitrate, 'pairs': rows}


def ordered_by_bench(names: list, role: str, path: Path = BENCH_PATH) -> list:
    """names (encoder or decoder candidates, in the built-in order) sorted by their best measured p95 age
    (for control the slow frames matter more than the typical one: on the sandbox software vp8 had the
    lowest median, 35 ms, but a worse tail than NVENC h264, 55 vs 44 ms); names never measured, or that failed, keep their built-in order after the measured ones.
    role: 'encoder' or 'decoder'. Unchanged when there is no benchmark file."""
    try:
        pairs = json.loads(path.read_text())['pairs']
    except (OSError, ValueError, KeyError):
        return list(names)
    best: dict = {}
    for p in pairs:
        if p.get('ok'):
            n = p[role]
            best[n] = min(best.get(n, 1e9), p['p95_s'])
    key = lambda item: best.get(item[0] if isinstance(item, tuple) else item, 1e9)  # noqa: E731
    return sorted(names, key=key)  # stable: unmeasured keep their order


def main(argv: Optional[list] = None) -> None:
    from robonet.gst_io.streamer_unencrypted import BITRATE_DEFAULT

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--width', type=int, default=1920)
    ap.add_argument('--height', type=int, default=1080)
    ap.add_argument('--fps', type=int, default=30)
    ap.add_argument('--seconds', type=float, default=4.0)
    ap.add_argument('--bitrate', type=int, default=BITRATE_DEFAULT)
    ap.add_argument('--out', type=Path, default=BENCH_PATH)
    a = ap.parse_args(argv)
    res = run(a.width, a.height, a.fps, a.seconds, a.bitrate)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(res, indent=1))
    ok = sorted((p for p in res['pairs'] if p['ok']), key=lambda p: p['p95_s'])
    print(f'\nwrote {a.out}; by p95 frame age (the order robonet now tries them in):')
    for p in ok:
        print(f"  {p['encoder']:>12} -> {p['decoder']:<12} median {p['median_s'] * 1000:6.1f} ms  "
              f"p95 {p['p95_s'] * 1000:6.1f} ms  delivered {p['delivered']:.0%}")


if __name__ == '__main__':
    main()
