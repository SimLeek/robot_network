"""tests/test_video_send_res.py -- settings['video_send_res'] -> the size video is sent at."""

import unittest

from robonet.endpoint.settings import VideoSendResNotSet, video_send_size


class TestVideoSendSize(unittest.TestCase):

    def test_native_keeps_the_capture_size(self):
        self.assertEqual(video_send_size(1920, 1080, 'native'), (1920, 1080))

    def test_a_size_shrinks_before_encoding(self):
        self.assertEqual(video_send_size(1920, 1080, [640, 360]), (640, 360))

    def test_unset_is_an_error_that_explains_the_choice(self):
        import robonet.endpoint.settings as settings_
        s = settings_.get()
        old = s._data.get('video_send_res')
        s._data['video_send_res'] = None
        try:
            with self.assertRaises(VideoSendResNotSet) as cm:
                video_send_size(1920, 1080)
        finally:
            s._data['video_send_res'] = old
        self.assertIn('native', str(cm.exception))


if __name__ == '__main__':
    unittest.main()
