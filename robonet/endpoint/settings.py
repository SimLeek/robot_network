from robonet.logging_setup import setup_logging
import json
import os
from pathlib import Path
from typing import Any

log = setup_logging()

_SETTINGS: dict[str, Any] = {
    "jpeg_quality": 70,
    "cam_res": [640, 480],
    "cam_fps": 30,
    "endpoints": ["robot", "desktop"],
    "our_port": 9998,
    "their_port": 9999,
    "adhoc_their_ip": "192.168.2.1",
    "adhoc_ssid": "robot_server",
    "adhoc_subnet": "192.168.2.0/24",

    "wired_endpoint_ip": "169.254.90.2",
    "wired_subnet": "169.254.90.0/24",

    # Turn this on for endpoints that are actually meant to be reached over
    # a direct wired link.
    # Off by default: could mess with actual wired internet connections
    "auto_wired_setup": False,
    "psk_file": Path.home() / ".robotar" / "psk.key",
    "server_psk_file": Path.home() / ".robotar" / "server_psk.key",

    # DesktopHw's own device selection. None = auto-detect (first
    # device found). Set explicitly to skip auto-detection entirely --
    # DesktopHw prefers an explicit constructor arg over this, and this
    # over auto-detect.
    "camera_device": None,
    "mic_device": None,
    "speaker_device": None,

    # Key combos the endpoint refuses to press, whoever sends them. Each
    # entry is a list of pyautogui key names; a press is dropped when it
    # completes a combo (its key is in the list and every other key in
    # the list is already held). Left/right variants collapse to one
    # name: shift, ctrl, alt, win. E.g. [["f11"], ["alt", "f4"]].
    "blocked_key_combos": [],

    # Mix the default mic into the desktop audio stream. Turn off when the
    # default source delivers nothing (e.g. an unplugged analog input) --
    # it starves the mixer and the stream goes silent.
    "desktop_audio_include_mic": True,

    # Where video is shrunk, which depends on the machine, so there is no default and the endpoint
    # refuses to start until it is set (VideoSendResNotSet):
    #   "native" -- send the full capture size (desktop: the screen; camera: cam_res); the brain
    #               shrinks after decoding. Costs encode/decode/transfer time on every frame, keeps
    #               full detail for zoom/pan.
    #   [w, h]   -- shrink before encoding (cheap on most machines, and the AI only sees ai_res anyway);
    #               zoom/pan then only has [w, h] of detail.
    # Measure both on the endpoint machine: python -m robonet.gst_io.codec_bench --compare-shrink
    "video_send_res": None,
}

_DEFAULT_PATH = Path.home() / ".robotar" / "settings.json"


class VideoSendResNotSet(RuntimeError):
    pass


def video_send_size(native_w: int, native_h: int, value=None) -> tuple:
    """The (width, height) to send video at, from settings['video_send_res'] (or value): 'native' ->
    (native_w, native_h); [w, h] -> that. Raises VideoSendResNotSet when it is unset -- where to
    shrink is a per-machine setup choice, not something to default."""
    v = get()["video_send_res"] if value is None else value
    if v is None:
        raise VideoSendResNotSet(
            f"settings 'video_send_res' is not set ({_DEFAULT_PATH}). Choose where video is shrunk: "
            f"\"native\" sends the full {native_w}x{native_h} and the brain shrinks it after decoding "
            f"(full detail for zoom/pan, more encode/decode/transfer per frame); [w, h] such as [640, 360] "
            f"shrinks before encoding (much cheaper per frame; zoom/pan then only has w x h of detail). "
            f"Measure both on this machine: python -m robonet.gst_io.codec_bench --compare-shrink")
    if v == "native":
        return int(native_w), int(native_h)
    w, h = v
    return int(w), int(h)


class Settings:
    def __init__(self, path: Path = _DEFAULT_PATH):
        self._path = path
        self._data: dict[str, Any] = dict(_SETTINGS)
        self._load()

    def _load(self):
        if not self._path.exists():
            log.info("Settings file not found at %s -- using defaults", self._path)
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                on_disk = json.load(fh)
            self._data.update(on_disk)
            log.debug("Settings loaded from %s", self._path)
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Could not load settings (%s) -- using defaults", exc)

    def save(self):
        """Persist current settings to disk (all keys, including file-only ones)."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2)
            log.debug("Settings saved to %s", self._path)
        except OSError as exc:
            log.error("Could not save settings: %s", exc)

    def __getitem__(self, key: str) -> Any:
        return self._data.get(key, _SETTINGS[key])

    def __setitem__(self, key: str, value: Any):
        if key not in _SETTINGS.keys():
            raise KeyError(
                f"'{key}' is not in settings. "
            )
        self._data[key] = value

    def items(self) -> dict[str, Any]:
        """Return key:(value,enabled)"""
        return {k: (self._data.get(k, _SETTINGS.get(k)), k in _SETTINGS.keys())
                for k in _SETTINGS.keys()}

_instance: Settings | None = None

def get() -> Settings:
    """Return the module-level Settings singleton, loading on first call."""
    global _instance
    if _instance is None:
        _instance = Settings()
    return _instance