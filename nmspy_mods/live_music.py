"""Decode a fixed livestream and play its PCM from the game process."""

import ctypes as ct
from ctypes import wintypes as wt
from collections import deque
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading


STREAM_URL = "https://www.youtube.com/watch?v=rlFrmd1xJ2w"
RATE = 48000
CHANNELS = 2
FRAME_SIZE = CHANNELS * 2
CHUNKS_PER_SECOND = 20
CHUNK_SIZE = RATE * FRAME_SIZE // CHUNKS_PER_SECOND
START_BUFFER_CHUNKS = 6 * CHUNKS_PER_SECOND
MAX_BUFFER_CHUNKS = 12 * CHUNKS_PER_SECOND
STREAM_GAIN_DB = -15
WHDR_DONE = 1


class WaveFormat(ct.Structure):
    _pack_ = 1
    _fields_ = [
        ("tag", wt.WORD), ("channels", wt.WORD), ("rate", wt.DWORD),
        ("byte_rate", wt.DWORD), ("frame_size", wt.WORD),
        ("bits", wt.WORD), ("extra_size", wt.WORD),
    ]


class WaveHeader(ct.Structure):
    _fields_ = [
        ("data", ct.c_void_p), ("length", wt.DWORD), ("recorded", wt.DWORD),
        ("user", ct.c_size_t), ("flags", wt.DWORD), ("loops", wt.DWORD),
        ("next", ct.c_void_p), ("reserved", ct.c_size_t),
    ]


def _check(result, operation):
    if result:
        raise OSError(f"{operation} failed with WinMM error {result}")


class WaveOutput:
    def __enter__(self):
        self.api = ct.WinDLL("winmm")
        self.handle = wt.HANDLE()
        self.buffers = deque()
        fmt = WaveFormat(1, CHANNELS, RATE, RATE * FRAME_SIZE, FRAME_SIZE, 16, 0)
        _check(self.api.waveOutOpen(
            ct.byref(self.handle), wt.UINT(-1), ct.byref(fmt),
            ct.c_size_t(0), ct.c_size_t(0), wt.DWORD(0),
        ), "waveOutOpen")
        return self

    def _release(self):
        while self.buffers and self.buffers[0][1].flags & WHDR_DONE:
            _, header = self.buffers[0]
            _check(self.api.waveOutUnprepareHeader(
                self.handle, ct.byref(header), ct.sizeof(header)
            ), "waveOutUnprepareHeader")
            self.buffers.popleft()

    def write(self, pcm, stopped):
        self._release()
        while len(self.buffers) >= MAX_BUFFER_CHUNKS:
            if stopped.wait(0.01):
                return False
            self._release()
        if stopped.is_set():
            return False
        data = ct.create_string_buffer(pcm)
        header = WaveHeader(ct.addressof(data), len(pcm))
        _check(self.api.waveOutPrepareHeader(
            self.handle, ct.byref(header), ct.sizeof(header)
        ), "waveOutPrepareHeader")
        result = self.api.waveOutWrite(self.handle, ct.byref(header), ct.sizeof(header))
        if result:
            self.api.waveOutUnprepareHeader(self.handle, ct.byref(header), ct.sizeof(header))
            _check(result, "waveOutWrite")
        self.buffers.append((data, header))
        return True

    def pause(self):
        _check(self.api.waveOutPause(self.handle), "waveOutPause")

    def resume(self):
        _check(self.api.waveOutRestart(self.handle), "waveOutRestart")

    def empty(self):
        self._release()
        return not self.buffers

    def __exit__(self, *_):
        try:
            _check(self.api.waveOutReset(self.handle), "waveOutReset")
            self._release()
        finally:
            _check(self.api.waveOutClose(self.handle), "waveOutClose")


class LiveMusic:
    def __init__(self, started, finished, log, ffmpeg):
        self.started = started
        self.finished = finished
        self.log = log
        self.ffmpeg = ffmpeg
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._children = []

    def stop(self):
        self.stopped.set()
        with self._lock:
            for process in self._children:
                process.terminate()

    def _spawn(self, command, **kwargs):
        with self._lock:
            if self.stopped.is_set():
                return None
            process = subprocess.Popen(
                command, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs
            )
            self._children.append(process)
            return process

    def run(self):
        try:
            for attempt in range(3):
                if self.stopped.is_set():
                    break
                try:
                    self._play()
                except (OSError, RuntimeError) as exc:
                    if not self.stopped.is_set():
                        self.log.warning("Live music attempt %s failed: %s", attempt + 1, exc)
                if attempt < 2 and self.stopped.wait(2 ** (attempt + 1)):
                    break
        finally:
            self.finished(self)

    def _play(self):
        python = Path(__file__).resolve().parents[1] / "venv" / "Scripts" / "python.exe"
        ffmpeg = self.ffmpeg
        if not python.is_file() or not ffmpeg:
            raise RuntimeError("The project Python environment and FFmpeg are required")
        with tempfile.TemporaryFile() as errors:
            try:
                self._decode(python, ffmpeg, errors)
            finally:
                with self._lock:
                    for process in self._children:
                        process.terminate()
                    for process in self._children:
                        process.wait()
                    self._children.clear()

    def _decode(self, python, ffmpeg, errors):
        resolver = [
            str(python), "-m", "yt_dlp", "--ignore-config", "--no-playlist",
            "--no-progress", "--socket-timeout", "10", "--retries", "1",
            "--ffmpeg-location", ffmpeg,
        ]
        if shutil.which("node"):
            resolver.extend(["--js-runtimes", "node"])
        source = self._spawn(
            resolver + ["-f", "bestaudio/best", "-o", "-", STREAM_URL],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
        )
        if source is None:
            return
        with source.stdout:
            decoder = self._spawn(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                 "-i", "pipe:0", "-vn", "-af", f"volume={STREAM_GAIN_DB}dB",
                 "-f", "s16le", "-ar", str(RATE),
                 "-ac", str(CHANNELS), "pipe:1"],
                stdin=source.stdout, stdout=subprocess.PIPE, stderr=errors,
            )
        if decoder is None:
            return
        with decoder.stdout:
            pcm = decoder.stdout.read(CHUNK_SIZE)
            if pcm and not self.stopped.is_set():
                with WaveOutput() as output:
                    self._play_pcm(decoder.stdout, pcm, output)
        if not self.stopped.is_set():
            errors.seek(0, 2)
            errors.seek(max(0, errors.tell() - 1500))
            detail = errors.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(detail or "The live audio ended")

    def _play_pcm(self, source, pcm, output):
        output.pause()
        buffering = True
        queued_chunks = 0
        while pcm and not self.stopped.is_set():
            if not buffering and output.empty():
                self.log.warning("Livestream underrun; refilling audio buffer")
                output.pause()
                buffering = True
                queued_chunks = 0
            whole_frames = len(pcm) // FRAME_SIZE * FRAME_SIZE
            if not whole_frames or not output.write(pcm[:whole_frames], self.stopped):
                break
            if buffering:
                queued_chunks += 1
                if queued_chunks == START_BUFFER_CHUNKS and not self.stopped.is_set():
                    self.started(self)
                    if self.stopped.is_set():
                        break
                    output.resume()
                    buffering = False
            pcm = source.read(CHUNK_SIZE)
        # At EOF, let already queued audio finish before reconnecting.
        if not buffering:
            while not self.stopped.is_set() and not output.empty():
                self.stopped.wait(0.05)
