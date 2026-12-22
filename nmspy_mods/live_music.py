"""Decode a fixed livestream and play its PCM from the game process."""

import audioop
import ctypes as ct
from ctypes import wintypes as wt
from collections import deque
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
import subprocess
import tempfile
import threading
import time


STREAM_URL = "https://www.youtube.com/watch?v=rlFrmd1xJ2w"
RATE = 48000
CHANNELS = 2
FRAME_SIZE = CHANNELS * 2
CHUNKS_PER_SECOND = 10
CHUNK_SIZE = RATE * FRAME_SIZE // CHUNKS_PER_SECOND
START_BUFFER_SECONDS = 6
MAX_BUFFER_SECONDS = 90
START_BUFFER_CHUNKS = START_BUFFER_SECONDS * CHUNKS_PER_SECOND
MAX_BUFFER_CHUNKS = MAX_BUFFER_SECONDS * CHUNKS_PER_SECOND
LOW_BUFFER_CHUNKS = 5 * CHUNKS_PER_SECOND
HIGH_BUFFER_CHUNKS = 85 * CHUNKS_PER_SECOND
RATE_ADJUSTMENT = RATE // 200  # 0.5% speed correction
DECODER_STALL_SECONDS = MAX_BUFFER_SECONDS
UNDERRUN_WINDOW_SECONDS = 60
STREAM_GAIN_DB = 0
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

    def queued_chunks(self):
        self._release()
        return len(self.buffers)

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
        self._playing_since = None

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
            python = Path(__file__).resolve().parents[1] / "venv" / "Scripts" / "python.exe"
            if not python.is_file() or not self.ffmpeg:
                self.log.error("The project Python environment and FFmpeg are required")
                return
            retry_delay = 2
            while not self.stopped.is_set():
                self._playing_since = None
                try:
                    self._play(python)
                except (OSError, RuntimeError) as exc:
                    if not self.stopped.is_set():
                        self.log.warning("Live music connection ended: %s", exc)
                if self.stopped.is_set():
                    break
                if (self._playing_since is not None
                        and time.monotonic() - self._playing_since >= UNDERRUN_WINDOW_SECONDS):
                    retry_delay = 2
                self.log.info("Reconnecting livestream in %s seconds", retry_delay)
                if self.stopped.wait(retry_delay):
                    break
                retry_delay = min(retry_delay * 2, 30)
        finally:
            self.finished(self)

    def _play(self, python):
        with tempfile.TemporaryFile() as errors:
            try:
                self._decode(python, self.ffmpeg, errors)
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
            chunks = Queue(maxsize=1)
            reader_stop = threading.Event()
            reader = threading.Thread(
                target=self._read_pcm, args=(decoder.stdout, chunks, reader_stop),
                name="live-music-decoder", daemon=True,
            )
            reader.start()
            try:
                pcm = self._next_pcm(chunks)
                if pcm and not self.stopped.is_set():
                    with WaveOutput() as output:
                        self._play_pcm(chunks, pcm, output)
            finally:
                reader_stop.set()
                decoder.terminate()
                reader.join()
        if not self.stopped.is_set():
            errors.seek(0, 2)
            errors.seek(max(0, errors.tell() - 1500))
            detail = errors.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(detail or "The live audio ended")

    @staticmethod
    def _read_pcm(source, chunks, stopped):
        while not stopped.is_set():
            try:
                pcm = source.read(CHUNK_SIZE)
            except OSError:
                pcm = b""
            while not stopped.is_set():
                try:
                    chunks.put(pcm, timeout=0.1)
                    break
                except Full:
                    continue
            if not pcm:
                return

    def _next_pcm(self, chunks):
        deadline = time.monotonic() + DECODER_STALL_SECONDS
        while not self.stopped.is_set():
            try:
                return chunks.get(timeout=0.1)
            except Empty:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Livestream decoder stalled; reconnecting")
        return b""

    def _play_pcm(self, chunks, pcm, output):
        output.pause()
        buffering = True
        queued_chunks = 0
        buffer_average = START_BUFFER_CHUNKS
        resample_rate = RATE
        resample_state = None
        last_underrun = None
        while pcm and not self.stopped.is_set():
            depth = output.queued_chunks()
            if not buffering and depth == 0:
                now = time.monotonic()
                if last_underrun is not None and now - last_underrun < UNDERRUN_WINDOW_SECONDS:
                    raise RuntimeError("Repeated livestream underruns; reconnecting")
                last_underrun = now
                self.log.warning("Livestream underrun; refilling audio buffer")
                output.pause()
                buffering = True
                queued_chunks = 0
                buffer_average = START_BUFFER_CHUNKS
                resample_rate = RATE
                resample_state = None
            whole_frames = len(pcm) // FRAME_SIZE * FRAME_SIZE
            if not whole_frames:
                break
            pcm = pcm[:whole_frames]
            if not buffering:
                # Average over roughly ten seconds so source segment bursts do not drive the correction.
                buffer_average += (depth - buffer_average) / (10 * CHUNKS_PER_SECOND)
                # Keep surplus audio available for gaps in the feed, and
                # only slow down when the reserve is near the refill threshold.
                if buffer_average > HIGH_BUFFER_CHUNKS:
                    target_rate = RATE - RATE_ADJUSTMENT
                elif buffer_average < LOW_BUFFER_CHUNKS:
                    target_rate = RATE + RATE_ADJUSTMENT
                else:
                    target_rate = RATE
                if target_rate != resample_rate:
                    resample_rate = target_rate
                    resample_state = None
                if resample_rate != RATE:
                    pcm, resample_state = audioop.ratecv(
                        pcm, 2, CHANNELS, RATE, resample_rate, resample_state,
                    )
            if not output.write(pcm, self.stopped):
                break
            if buffering:
                queued_chunks += 1
                if queued_chunks == START_BUFFER_CHUNKS and not self.stopped.is_set():
                    self.started(self)
                    if self.stopped.is_set():
                        break
                    output.resume()
                    self._playing_since = time.monotonic()
                    buffering = False
            pcm = self._next_pcm(chunks)
        # At EOF, let already queued audio finish before reconnecting.
        if not buffering:
            while not self.stopped.is_set() and output.queued_chunks():
                self.stopped.wait(0.05)
