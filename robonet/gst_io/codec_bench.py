"""
robonet/gst_io/codec_bench.py

Times every installed video encoder with every installed decoder for its codec, end to end over local
RTP, with robonet's own encoder settings (configure_video_encoder) and its real receive pipeline
(_VideoRecvPipeline): frames carry their index in black / white bars, so each decoded frame's age
(pushed -> decoded) is measured exactly. Results go to a JSON file; when it exists, the sender and the
receiver try codecs lowest p95 frame age first (ordered_by_bench) instead of the built-in order.

    python -m robonet.gst_io.codec_bench [--width 1920 --height 1080 --fps 30 --seconds 4]
        [--out ~/.config/robonet/codec_bench.json]
    python -m robonet.gst_io.codec_bench --compare-shrink [--to 640 360]

--compare-shrink times the first-ranked encoder / decoder both ways for settings 'video_send_res':
"native" (encode the full frame, the brain shrinks it after decoding) against shrinking before encoding,
and prints frame age and CPU time per frame for each; which wins depends on the machine (a Raspberry Pi
pays more for image work than a desktop with a GPU encoder).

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
               seconds: float, port: int, bitrate: int, send_size: Optional[tuple] = None,
               post_resize: Optional[tuple] = None) -> dict:
    """One encoder -> RTP -> decoder chain: median / p95 frame age (s) and the share of frames delivered.
    send_size: (w, h) to shrink to before encoding (videoscale in the sender), else the full frame is sent.
    post_resize: (w, h) the receiver shrinks each decoded frame to (cv2 INTER_AREA, as the brain does),
    counted in the frame age. cpu_ms_per_frame: this process's CPU time (sender + receiver) per frame."""
    import os
    sw, sh = send_size or (width, height)
    from robonet.gst_io.receiver_unencrypted import _VideoRecvPipeline
    from robonet.gst_io.streamer_unencrypted import _rtp_pay_name, configure_video_encoder

    got = []  # (time decoded, index)
    info = SimpleNamespace(video_codec=codec, video_port=port, width=sw, height=sh)

    def on_frame(f):
        if post_resize is not None:
            import cv2
            f = cv2.resize(f, post_resize, interpolation=cv2.INTER_AREA)
        got.append((time.time(), _index(f, f.shape[1])))
    recv = _VideoRecvPipeline(info, dec_name, on_frame=on_frame)
    fmt = 'NV12' if enc_name in ('nvh264enc', 'nvh265enc') else 'I420'
    shrink = f'videoscale ! video/x-raw,width={sw},height={sh} ! ' if send_size else ''
    send = Gst.parse_launch(
        f'appsrc name=a is-live=true format=time caps=video/x-raw,format=GRAY8,width={width},height={height},'
        f'framerate={fps}/1 ! {shrink}videoconvert ! video/x-raw,format={fmt} ! {enc_name} name=e ! '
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

    out = {'encoder': enc_name, 'decoder': dec_name, 'codec': codec, 'ok': False,
           'send_size': [sw, sh], 'post_resize': list(post_resize) if post_resize else None}
    cpu0 = os.times()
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
    cpu1 = os.times()
    cpu_s = (cpu1.user - cpu0.user) + (cpu1.system - cpu0.system)
    out.update(ok=True, median_s=round(st.median(ages), 4), p95_s=round(float(np.percentile(ages, 95)), 4),
               delivered=round(len(got) / max(1, seconds * fps), 3),
               cpu_ms_per_frame=round(cpu_s * 1000 / max(1, len(sent)), 2))
    return out


def compare_shrink(width: int, height: int, to: tuple, fps: int, seconds: float, bitrate: int,
                   port: int = 5750) -> list:
    """The first-ranked encoder / decoder, sent native (shrunk after decoding) vs shrunk before encoding."""
    from robonet.gst_io.receiver_unencrypted import _video_decoder_candidates
    from robonet.gst_io.streamer_unencrypted import _video_encoder_candidates

    Gst.init(None)
    enc_name, codec = _video_encoder_candidates()[0]
    dec_name = _video_decoder_candidates(codec)[0]
    rows = []
    for label, send_size, post in (('native', None, tuple(to)), ('shrink before encoding', tuple(to), None)):
        r = bench_pair(enc_name, codec, dec_name, width, height, fps, seconds, port, bitrate,
                       send_size=send_size, post_resize=post)
        r['mode'] = label
        print(json.dumps(r), flush=True)
        rows.append(r)
        port += 2
    return rows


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
    ap.add_argument('--compare-shrink', action='store_true',
                    help="time settings 'video_send_res' native vs shrinking before encoding (to --to)")
    ap.add_argument('--to', type=int, nargs=2, default=[640, 360], metavar=('W', 'H'))
    a = ap.parse_args(argv)
    if a.compare_shrink:
        rows = compare_shrink(a.width, a.height, tuple(a.to), a.fps, a.seconds, a.bitrate)
        print(f"\n{rows[0]['encoder']} -> {rows[0]['decoder']}, {a.width}x{a.height} source, AI size {a.to[0]}x{a.to[1]}:")
        for r in rows:
            if r['ok']:
                print(f"  {r['mode']:>24}: frame age median {r['median_s'] * 1000:6.1f} ms  p95 {r['p95_s'] * 1000:6.1f} ms"
                      f"  CPU {r['cpu_ms_per_frame']:5.1f} ms/frame  delivered {r['delivered']:.0%}")
            else:
                print(f"  {r['mode']:>24}: failed ({r.get('error')})")
        ok = [r for r in rows if r['ok']]
        if len(ok) == 2:
            best = min(ok, key=lambda r: r['p95_s'])
            value = '"native"' if best['mode'] == 'native' else f'[{a.to[0]}, {a.to[1]}]'
            print(f'\nlower p95 frame age: {best["mode"]} -> settings "video_send_res": {value}'
                  f'  (native keeps full detail for zoom/pan)')
        return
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
