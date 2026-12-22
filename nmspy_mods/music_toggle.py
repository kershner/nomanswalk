# /// script
# dependencies = ["pymhf[gui]==0.2.4"]
#
# [tool.pymhf]
# exe = "NMS.exe"
# steam_gameid = 275850
# start_paused = false
#
# [tool.pymhf.gui]
# always_on_top = true
#
# [tool.pymhf.logging]
# log_dir = "."
# log_level = "info"
# window_name_override = "Music Toggle"
# ///

import ctypes
import json
import logging
from pathlib import Path
import shutil
import threading
import time

from pymhf import Mod
from pymhf.core import _internal
from pymhf.core.hooking import on_key_pressed, static_function_hook, Structure
from pymhf.gui.decorators import BOOLEAN
from live_music import LiveMusic
from shared_state import _make_logger

# MASTER_MUSIC_LEVEL is NMS's own RTPC for the music volume bus —
# the same value the in-game audio slider writes to.
MASTER_MUSIC_LEVEL = ctypes.c_uint32(0xF8F6ACB4)
AK_INVALID_GAME_OBJECT = ctypes.c_uint64(0xFFFFFFFFFFFFFFFF)
LIVE_MUSIC_REQUEST_FILE = Path(__file__).with_name("live_music_request.json")
LIVE_MUSIC_STATUS_FILE = LIVE_MUSIC_REQUEST_FILE.with_name("live_music_status.json")


# SetRTPCValue isn't in nmspy's audiokinetic.py yet; defined here until
# it can be contributed upstream to nmspy/data/audiokinetic.py as AK.SoundEngine.SetRTPCValue.
class _AKExtra(Structure):
    @static_function_hook(
        exported_name=(
            "?SetRTPCValue@SoundEngine@AK@@YA?AW4AKRESULT@@"
            "IM_KHW4AkCurveInterpolation@@_N@Z"
        )
    )
    @staticmethod
    def SetRTPCValue(
        in_rtpcID: ctypes.c_uint32,
        in_value: ctypes.c_float,
        in_gameObjectID: ctypes.c_uint64,
        in_uDuration: ctypes.c_int32,
        in_eFadeCurve: ctypes.c_int32,
        in_bBypassInterp: ctypes.c_bool,
    ) -> ctypes.c_int32:
        pass


_flog = _make_logger("MusicToggle.file", "musicToggle.log")

logger = logging.getLogger("MusicToggle")


class MusicToggle(Mod):
    __author__ = "Tyler Kershner"
    __description__ = "Music Toggle"
    __version__ = "1.0"

    def __init__(self):
        super().__init__()
        self._music_enabled: bool = True  # reflects actual game state, not just intent
        self._music_lock = threading.RLock()
        self._live_music = None
        self._live_enabled_at = None
        self._restore_music = None
        self._request_stop = threading.Event()
        previous_worker = getattr(_internal, "_live_music_request_stop", None)
        if previous_worker is not None:
            previous_worker.set()
        _internal._live_music_request_stop = self._request_stop
        threading.Thread(target=self._service_live_requests, name="live-music-requests", daemon=True).start()

    def _service_live_requests(self):
        last_status = None
        next_status_write = 0.0
        while not self._request_stop.is_set():
            try:
                request = json.loads(LIVE_MUSIC_REQUEST_FILE.read_text(encoding="utf-8"))
                request_id = request["id"]
                last_request = getattr(_internal, "_live_music_last_request", None)
                if request_id != last_request and 0 <= time.time() - float(request["timestamp"]) <= 10:
                    _internal._live_music_last_request = request_id
                    action = request.get("action", "live")
                    if action == "toggle":
                        self.toggle_all_music()
                    elif action in {"live", "start_live"}:
                        self.toggle_live_music(start_only=action == "start_live")
            except (OSError, ValueError, TypeError, KeyError):
                pass
            with self._music_lock:
                stream = self._live_music
                enabled_at = self._live_enabled_at if stream and not stream.stopped.is_set() else None
            now = time.monotonic()
            if enabled_at != last_status or now >= next_status_write:
                try:
                    temporary = LIVE_MUSIC_STATUS_FILE.with_suffix(".json.tmp")
                    temporary.write_text(json.dumps(enabled_at), encoding="utf-8")
                    temporary.replace(LIVE_MUSIC_STATUS_FILE)
                except OSError:
                    pass
                else:
                    last_status = enabled_at
                    next_status_write = now + 5
            self._request_stop.wait(0.2)

    @property
    @BOOLEAN("Music enabled:")
    def music_enabled(self) -> bool:
        return self._music_enabled

    @music_enabled.setter
    def music_enabled(self, value: bool) -> None:
        with self._music_lock:
            if self._restore_music is not None:
                self._restore_music = value
            elif value != self._music_enabled:
                self._apply(value, "GUI")

    @on_key_pressed("m")
    def toggle_music(self) -> None:
        with self._music_lock:
            if self._restore_music is not None:
                self._restore_music = not self._restore_music
            else:
                self._apply(not self._music_enabled, "KEY M")

    def toggle_all_music(self) -> None:
        with self._music_lock:
            if self._live_music is None:
                self._apply(not self._music_enabled, "CHAT MUSIC")
                return
            self._restore_music = False
            self._live_music.stop()
            if self._music_enabled:
                self._apply(False, "CHAT MUSIC")

    def toggle_live_music(self, *, start_only=False) -> None:
        with self._music_lock:
            if self._live_music is not None:
                if not start_only:
                    self._live_music.stop()
                return
            project_ffmpeg = LIVE_MUSIC_REQUEST_FILE.resolve().parents[1] / "venv" / "Scripts" / "ffmpeg.exe"
            ffmpeg = str(project_ffmpeg) if project_ffmpeg.is_file() else shutil.which("ffmpeg")
            if not ffmpeg:
                _flog.error("Live music requires FFmpeg in venv/Scripts or on PATH")
                return
            stream = LiveMusic(self._live_started, self._live_finished, _flog, ffmpeg)
            self._live_music = stream
            self._live_enabled_at = time.time()
            _flog.info("Connecting and buffering livestream")
            try:
                threading.Thread(target=stream.run, daemon=True).start()
            except RuntimeError:
                self._live_music = None
                _flog.exception("Could not start the livestream worker")

    def _live_started(self, stream: LiveMusic) -> None:
        with self._music_lock:
            if stream.stopped.is_set() or self._restore_music is not None:
                return
            previous = self._music_enabled
            if previous:
                self._apply(False, "LIVE MUSIC")
                if self._music_enabled:
                    raise RuntimeError("Could not mute the No Man's Sky soundtrack")
            self._restore_music = previous
            _flog.info("Livestream playing from the game process")

    def _live_finished(self, stream: LiveMusic) -> None:
        with self._music_lock:
            if self._live_music is not stream:
                return
            if self._restore_music is not None and self._music_enabled != self._restore_music:
                self._apply(self._restore_music, "LIVE MUSIC ENDED")
            self._restore_music = None
            self._live_music = None
            _flog.info("Livestream stopped")

    def _apply(self, new_state: bool, source: str) -> None:
        self._music_enabled = new_state
        volume = ctypes.c_float(100.0 if new_state else 0.0)
        state = "ON" if new_state else "OFF"
        logger.info(f"[{source}] Music → {state}")
        # _flog.info(f"[{source}] Music → {state}  RTPC={volume.value}")
        try:
            result = _AKExtra.SetRTPCValue(
                MASTER_MUSIC_LEVEL,
                volume,
                AK_INVALID_GAME_OBJECT,
                ctypes.c_int32(0),    # 0ms = instant
                ctypes.c_int32(4),    # AkCurveInterpolation_Linear
                ctypes.c_bool(False),
            )
            if result != 1:  # AK_Success = 1; revert state so it reflects reality
                self._music_enabled = not new_state
                _flog.warning(f"SetRTPCValue failed — reverting state to {'ON' if not new_state else 'OFF'}")
        except Exception as exc:
            self._music_enabled = not new_state
            _flog.error(f"SetRTPCValue FAILED: {exc!r} — reverting state")
