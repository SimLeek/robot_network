"""
tests/test_codec_bench.py

The codec benchmark measures a real chain, and its results reorder the
encoder / decoder candidates (fastest first; unmeasured or failed ones keep
their built-in order after the measured ones; no file changes nothing). Ranked by
p95 frame age, not the median.
"""

import json
import tempfile
import unittest
from pathlib import Path

import gi

gi.require_version('Gst', '1.0')
from gi.repository import Gst  # noqa: E402

from robonet.gst_io.codec_bench import bench_pair, ordered_by_bench  # noqa: E402


class TestOrderedByBench(unittest.TestCase):

    def test_fastest_first_unmeasured_after_and_no_file_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'b.json'
            p.write_text(json.dumps({'pairs': [
                {'encoder': 'slowenc', 'decoder': 'adec', 'ok': True, 'median_s': 0.20, 'p95_s': 0.30},
                {'encoder': 'fastenc', 'decoder': 'adec', 'ok': True, 'median_s': 0.25, 'p95_s': 0.05},
                {'encoder': 'brokenenc', 'decoder': 'adec', 'ok': False},
            ]}))
            names = [('slowenc', 'h264'), ('otherenc', 'h264'), ('brokenenc', 'h264'), ('fastenc', 'h264')]
            self.assertEqual([n for n, _ in ordered_by_bench(names, 'encoder', p)],
                             ['fastenc', 'slowenc', 'otherenc', 'brokenenc'])
            self.assertEqual(ordered_by_bench(['adec', 'bdec'], 'decoder', p), ['adec', 'bdec'])
            self.assertEqual(ordered_by_bench(names, 'encoder', Path(d) / 'missing.json'), names)


class TestBenchPair(unittest.TestCase):

    def test_vp8_chain_is_measured_and_fast(self):
        Gst.init(None)
        if not (Gst.ElementFactory.find('vp8enc') and Gst.ElementFactory.find('vp8dec')):
            self.skipTest('vp8enc / vp8dec not installed')
        r = bench_pair('vp8enc', 'vp8', 'vp8dec', 320, 180, 30, 3.0, 5697, 1_000_000)
        self.assertTrue(r['ok'], r)
        self.assertLess(r['median_s'], 0.3, r)
        self.assertGreater(r['delivered'], 0.5, r)


if __name__ == '__main__':
    unittest.main()
