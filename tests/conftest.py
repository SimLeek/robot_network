"""Shared test setup."""

import pytest

import robonet.endpoint.settings as settings_


@pytest.fixture(autouse=True)
def _video_send_res_native():
    """settings['video_send_res'] has no default (the endpoint refuses to start without it); tests that
    build endpoints get 'native', the behaviour before the setting existed. Tests of the setting itself
    set it explicitly."""
    s = settings_.get()
    old = s._data.get('video_send_res')
    s['video_send_res'] = 'native'
    yield
    s._data['video_send_res'] = old
