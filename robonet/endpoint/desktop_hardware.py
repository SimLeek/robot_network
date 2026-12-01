"""
robonet/endpoint/desktop_hardware.py

Handles typical desktop hardware such as screens, mics, speakers, keyboards, and mice
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time

import numpy as np

from robonet.buffers.buffer_objects import (
    KeyEvent, MouseEvent, MouseMoveRel, MOUSE_AT_CURRENT, PointerState, RobotCapabilities, ReadSelectionRequest,
    SelectionText,
)
from robonet.desktop_control_spec import DESKTOP_CONTROL_INTERFACE_SPEC, AI_SUPPORTED_KEYS
from robonet.endpoint.desktop_capture import DesktopCaptureError
from robonet.killswitch import KILL_COMBO  # always blocked: robonet must never fire its own kill switch
from robonet.endpoint.hardware_system import MultiAVRobotHardware
from robonet.endpoint.radio_system import HOSTNAME
from robonet.gst_io.devices import find_camera_devices, get_first_mic_device, get_first_speaker_device, DeviceNotFoundError
from robonet.gst_io.streamer_unencrypted import (
    VIDEO_SOURCE_XIMAGESRC, AUDIO_SOURCE_DESKTOP_MIX, AUDIO_SOURCE_DESKTOP_MONITOR)
import robonet.endpoint.settings as settings_

settings = settings_.get()

# Auto-release any held key the brain hasn't refreshed within this
# window -- the brain re-sends key-down every KEY_REFRESH_INTERVAL_S
# (0.25s) while a key is genuinely held, so 1.0s means four missed
# refreshes. Lossy networks drop KeyEvents including releases, which
# used to leave keys mashed forever (observed live with F11).
KEY_WATCHDOG_TIMEOUT_S = 1.0

log = logging.getLogger(__name__)

# pyautogui drives X through one module-global python-xlib Display, which is
# not thread-safe: two threads sending requests at once can leave one waiting
# forever for a reply the other read. The event loop deadlocked this way in
# keyDown while the key watchdog thread ran keyUp, and every later key and
# mouse event was dropped while video kept streaming. All pyautogui input
# calls go through _X_LOCK.
_X_LOCK = threading.RLock()


def _gui(fn, *args, **kwargs):
    with _X_LOCK:
        return fn(*args, **kwargs)

# pyautogui (via its mouseinfo submodule) hard-crashes on import in any
# process without a live, connectable DISPLAY -- e.g. a systemd --user service
# started before the X session is up, or some testing.
_PYAUTOGUI_IMPORT_ERROR = None
try:
    import pyautogui
    # pyautogui adds a 0.1s pause after every single call by default --
    # Too slow for interactive remote control.
    pyautogui.PAUSE = 0.0
    pyautogui.FAILSAFE = False
    # Most of the connected machines don't have another interface anyway
    # so moving the mouse to the corner to end pyautogui is a confusing glitch
    # and is nearly impossible to do anyway in practice when the mouse
    # is controlled by an active script
    # For a better failsafe: disconnect the wifi, eth, or if autostart
    # and localhost are set up, use a rescue disk to turn those off.
except Exception as _e:
    pyautogui = None
    _PYAUTOGUI_IMPORT_ERROR = _e

# pyglet mouse button bitmask values (confirmed via pyglet.window.mouse
# source: LEFT=1<<0, MIDDLE=1<<1, RIGHT=1<<2) -- NOT GLFW's sequential
# 0/1/2 indices. moderngl_window doesn't expose a normalized mouse-button
# abstraction the way it does for Keys, so this is pyglet-specific; a
# different backend would need revisiting, same as the keycode mapping.
_MOUSE_BUTTON_NAMES = {1: 'left', 4: 'right', 2: 'middle'}

_KEY_ALIASES = {
    'shiftleft': 'shift', 'shiftright': 'shift',
    'ctrlleft': 'ctrl', 'ctrlright': 'ctrl', 'control': 'ctrl',
    'altleft': 'alt', 'altright': 'alt', 'option': 'alt',
    'winleft': 'win', 'winright': 'win', 'super': 'win', 'command': 'win',
}


def _norm_key(name: str) -> str:
    name = name.lower()
    return _KEY_ALIASES.get(name, name)


def completes_blocked_combo(key: str, held, modifiers: str, combos) -> bool:
    """True if pressing `key` while `held` keys (and the KeyEvent's
    modifiers string, e.g. 'ctrl,alt') are down completes a combo in
    `combos` (list of lists of key names)."""
    k = _norm_key(key)
    down = {_norm_key(h) for h in held} | {_norm_key(m) for m in modifiers.split(',') if m} | {k}
    for combo in combos or ():
        c = {_norm_key(x) for x in combo}
        if k in c and c <= down:
            return True
    return False


DESKTOP_VIDEO_ID = 'desktop'
DESKTOP_AUDIO_IN_ID = 'desktop-audio'


def build_desktop_capabilities() -> RobotCapabilities:
    axes = [
        {'name': channel, 'description': info['hz'],
         'keys': AI_SUPPORTED_KEYS if channel in ('keys_press', 'keys_release') else [],
         'neuron': i}
        for i, (channel, info) in enumerate(DESKTOP_CONTROL_INTERFACE_SPEC.items())
    ]
    screen = _gui(pyautogui.size)  # actual screen resolution -- NOT settings['cam_res'],
                              # which is the transmitted/downscaled size and a
                              # genuinely different number the brain needs to keep
                              # separate for mouse-position scaling to land correctly.
    streams = [
        {'name': 'screen', 'type': 'video', 'io': 'I', 'width': screen.width, 'height': screen.height},
        {'name': 'mic', 'type': 'audio', 'io': 'I', 'sample_rate': 48000, 'channels': 1},
        {'name': 'speaker', 'type': 'audio', 'io': 'O', 'sample_rate': 48000, 'channels': 1},
    ]
    return RobotCapabilities.build(axes=axes, streams=streams, hostname=HOSTNAME, endpoint_type='desktop')


class DesktopHw(MultiAVRobotHardware):
    """Streams the screen and audio out, and replays received keyboard/mouse events via pyautogui.

    Captures directly (ximagesrc for video, pulsesrc for audio) rather
    than through a v4l2loopback/ALSA-loopback intermediary -- that
    round trip turned out to just produce blank output, and a direct
    capture is simpler and doesn't need any kernel modules loaded at
    all. Resolution/fps for the desktop video source are controlled the
    same way as for any other camera, via settings['cam_res']/['cam_fps']
    (GstSender's existing videoscale/capsfilter chain), not a separate
    capture-side setting.
    """

    def __init__(self, camera: str = None, mic: str = None, speaker: str = None):
        if pyautogui is None:
            raise DesktopCaptureError(
                "pyautogui could not be imported (it needs a live, connectable "
                f"X DISPLAY): {_PYAUTOGUI_IMPORT_ERROR}. If this is running as a "
                "systemd --user service, make sure it's started with the DISPLAY "
                "environment variable set, e.g. Environment=DISPLAY=:0 in the "
                "service's [Service] section."
            )
        webcam_device = camera or settings['camera_device']
        if webcam_device is None:
            try:
                webcam_device = find_camera_devices()[0]
            except IndexError:
                log.error("Could not find a webcam device. Will be starting without one.")
        log.info(f"[hardware] using camera device: {webcam_device!r}")

        video_sources = {DESKTOP_VIDEO_ID: VIDEO_SOURCE_XIMAGESRC}
        if webcam_device:
            video_sources[f'webcam:{webcam_device}'] = webcam_device

        # The desktop mix (monitor + default mic) is always first, so it
        # stays the default active input. A standalone mic entry is
        # added alongside it as a selectable alternative (mic-only,
        # without desktop audio mixed in).
        try:
            mix_mic = bool(settings['desktop_audio_include_mic'])
        except KeyError:
            mix_mic = True
        audio_inputs = {DESKTOP_AUDIO_IN_ID: AUDIO_SOURCE_DESKTOP_MIX if mix_mic
                        else AUDIO_SOURCE_DESKTOP_MONITOR}
        mic_device = mic or settings['mic_device']
        if mic_device is None:
            try:
                mic_device = get_first_mic_device()
            except DeviceNotFoundError:
                log.info("No standalone mic found -- desktop mix only.")
        log.info(f"[hardware] using mic device: {mic_device!r}")
        if mic_device:
            audio_inputs[f'mic:{mic_device}'] = mic_device

        speaker_device = speaker or settings['speaker_device']
        if speaker_device is None:
            try:
                speaker_device = get_first_speaker_device()
            except DeviceNotFoundError:
                log.error("Could not find a speaker device. Will be starting without one.")
        log.info(f"[hardware] using speaker device: {speaker_device!r}")

        audio_outputs = {}
        if speaker_device:
            audio_outputs[f'speaker:{speaker_device}'] = speaker_device

        # Native screen resolution, not settings['cam_res'] -- desktop
        # content is mostly static and compresses well at full res, and
        # local (display-side) zoom/pan needs the actual detail to be
        # useful. cam_fps still applies; screen capture doesn't
        # meaningfully benefit from a resolution knob the way framerate
        # does for bandwidth.
        screen = _gui(pyautogui.size)

        super().__init__(video_sources=video_sources, audio_inputs=audio_inputs,
                         audio_outputs=audio_outputs, sample_rate=48000,
                         width=screen.width, height=screen.height)

        self._held_keys: dict = {}   # key name -> last refresh time (monotonic)
        self._held_buttons: set = set()
        self.blocked_presses = 0
        self._ptr_thread: threading.Thread = None
        self._last_pointer = None
        try:
            configured = list(settings['blocked_key_combos'] or [])
        except KeyError:
            configured = []
        self.blocked_combos = [*configured, list(KILL_COMBO)]
        log.info(f'[hardware] blocked key combos: {self.blocked_combos}')
        self._kw_stop = threading.Event()
        self._kw_thread: threading.Thread = None

    def setup(self, parent):
        super().setup(parent)
        self._kw_stop.clear()
        self._kw_thread = threading.Thread(target=self._key_watchdog_loop, daemon=True)
        self._kw_thread.start()
        self._ptr_thread = threading.Thread(target=self._pointer_loop, daemon=True)
        self._ptr_thread.start()
        log.info(f'Desktop hardware started (video source: {self._active_video})')

    def build_capabilities(self) -> RobotCapabilities:
        return build_desktop_capabilities()

    @property
    def handlers(self) -> dict:
        return super().handlers | {
            'KeyEvent': self._on_key_event,
            'MouseEvent': self._on_mouse_event,
            'MouseMoveRel': self._on_mouse_move_rel,
            'ReadSelectionRequest': self._on_read_selection_request,
        }

    # -- input replay ------------------------------------------------------

    def _on_key_event(self, hostname: str, obj: KeyEvent):
        try:
            if obj.pressed:
                if obj.key not in self._held_keys and completes_blocked_combo(
                        obj.key, self._held_keys, obj.modifiers or '', self.blocked_combos):
                    self.blocked_presses += 1
                    log.warning(f'[hardware] blocked key press {obj.key!r} '
                                f'(held={sorted(self._held_keys)}, modifiers={obj.modifiers!r})')
                    return
                if obj.key not in self._held_keys:
                    _gui(pyautogui.keyDown, obj.key)
                # Already-held keys just refresh their watchdog stamp --
                # the brain re-sends key-down periodically while held.
                self._held_keys[obj.key] = time.monotonic()
            else:
                _gui(pyautogui.keyUp, obj.key)
                self._held_keys.pop(obj.key, None)
        except pyautogui.FailSafeException:
            log.warning('pyautogui failsafe triggered (mouse in corner) -- ignoring key event')
        except Exception as e:
            log.error(f'KeyEvent replay failed for key={obj.key!r}: {e}')

    def _on_mouse_event(self, hostname: str, obj: MouseEvent):
        button = _MOUSE_BUTTON_NAMES.get(obj.button, 'left')
        try:
            if obj.event_type == 0:      # move
                _gui(pyautogui.moveTo, obj.x, obj.y)
            elif obj.event_type == 1:    # press
                if obj.x == MOUSE_AT_CURRENT and obj.y == MOUSE_AT_CURRENT:
                    _gui(pyautogui.mouseDown, button=button)
                else:
                    _gui(pyautogui.mouseDown, x=obj.x, y=obj.y, button=button)
                self._held_buttons.add(button)
            elif obj.event_type == 2:    # release
                if obj.x == MOUSE_AT_CURRENT and obj.y == MOUSE_AT_CURRENT:
                    _gui(pyautogui.mouseUp, button=button)
                else:
                    _gui(pyautogui.mouseUp, x=obj.x, y=obj.y, button=button)
                self._held_buttons.discard(button)
            elif obj.event_type == 3:    # scroll
                _gui(pyautogui.scroll, obj.delta)
        except pyautogui.FailSafeException:
            log.warning('pyautogui failsafe triggered (mouse in corner) -- ignoring mouse event')
        except Exception as e:
            log.error(f'MouseEvent replay failed (type={obj.event_type}): {e}')

    def _on_mouse_move_rel(self, hostname: str, obj: MouseMoveRel):
        try:
            _gui(pyautogui.moveRel, obj.dx, obj.dy)
        except pyautogui.FailSafeException:
            log.warning('pyautogui failsafe triggered (mouse in corner) -- ignoring mouse move')
        except Exception as e:
            log.error(f'MouseMoveRel replay failed: {e}')

    def _on_read_selection_request(self, hostname: str, obj: ReadSelectionRequest):
        """Runs xsel to read the X11 PRIMARY selection (whatever's
        currently highlighted, not the clipboard -- that needs an
        explicit copy). Always sends back a non-empty string: an
        action producing no observable result doesn't work well for
        actor-critic-style consumers, so 'no text highlighted' stands
        in for nothing selected, xsel missing, or any other failure.
        Truncated to obj.max_chars -- a huge selection shouldn't be
        able to blow up context windows or the network."""
        text = 'no text highlighted'
        try:
            result = subprocess.run(['xsel', '--primary'], capture_output=True,
                                   timeout=2.0, text=True)
            if result.returncode == 0 and result.stdout.strip():
                text = result.stdout
        except FileNotFoundError:
            log.error("xsel is not installed -- can't read the selection "
                    "(try: apt install xsel)")
        except subprocess.TimeoutExpired:
            log.error('xsel timed out')
        except Exception as e:
            log.error(f'xsel failed: {e}')
        if len(text) > obj.max_chars:
            marker = '...[truncated]'
            text = text[:max(0, obj.max_chars - len(marker))] + marker
        if self.root is not None:
            self.root.radio.burst(SelectionText(text=text))

    # -- lifecycle -----------------------------------------------------------

    def _release_all_held(self):
        """Safety: don't leave keys/mouse buttons stuck down if the brain
        disconnects or the endpoint shuts down mid-press."""
        for key in list(self._held_keys):
            try:
                _gui(pyautogui.keyUp, key)
            except Exception:
                pass
        self._held_keys.clear()
        for button in list(self._held_buttons):
            try:
                _gui(pyautogui.mouseUp, button=button)
            except Exception:
                pass
        self._held_buttons.clear()

    def halt(self):
        self._release_all_held()

    # -- pointer reporting ---------------------------------------------------

    def _pointer_loop(self, hz: float = 30.0, resend_s: float = 0.5):
        """Report the pointer position and whether a cursor is shown (XFixes
        cursor image has any opaque pixel) whenever it changes, and at least
        every resend_s. Without XFixes, nothing is reported."""
        try:
            from Xlib import display as xdisplay
            d = xdisplay.Display()
            d.xfixes_query_version()
            root = d.screen().root
        except Exception as e:
            log.info(f'[hardware] no pointer reporting (XFixes unavailable: {e})')
            return
        last_sent = 0.0
        while not self._kw_stop.wait(1.0 / hz):
            try:
                img = d.xfixes_get_cursor_image(root)
                visible = int(any((p >> 24) & 0xFF for p in img.cursor_image))
                state = (int(img.x), int(img.y), visible)
            except Exception as e:
                log.debug(f'[hardware] cursor query failed: {e}')
                continue
            now = time.monotonic()
            if state != self._last_pointer or now - last_sent > resend_s:
                self._last_pointer, last_sent = state, now
                loop = getattr(self.root, 'loop', None) if self.root is not None else None
                if loop is not None:
                    # the radio is an asyncio zmq socket: send from the event loop's thread
                    loop.call_soon_threadsafe(self.root.radio.burst,
                                              PointerState(x=state[0], y=state[1], visible=state[2]))

    def _key_watchdog_sweep(self, now: float):
        for key, last in list(self._held_keys.items()):
            if now - last > KEY_WATCHDOG_TIMEOUT_S:
                log.warning(f'[hardware] key watchdog releasing stuck key {key!r} '
                            f'(no refresh for {now - last:.2f}s)')
                try:
                    _gui(pyautogui.keyUp, key)
                except Exception:
                    pass
                self._held_keys.pop(key, None)

    def _key_watchdog_loop(self):
        while not self._kw_stop.wait(0.2):
            self._key_watchdog_sweep(time.monotonic())

    def stop(self):
        self._kw_stop.set()
        if self._kw_thread is not None:
            self._kw_thread.join(timeout=1.0)
        if self._ptr_thread is not None:
            self._ptr_thread.join(timeout=1.0)
        self._release_all_held()
        super().stop()

    def apply_tensor(self, idx_vec: np.ndarray, val_vec: np.ndarray):
        # The base class requires this method to exist.
        if len(idx_vec):
            log.debug(f'DesktopHw.apply_tensor called with {len(idx_vec)} entries -- ignored '
                     '(desktop control uses KeyEvent/MouseEvent, not SparseVectorBuffer)')
