"""Mic capture inside the tray listener, with Windows' waveIn API.

ffmpeg needs 0.6 to 0.7 s to start and open the mic through DirectShow, and
the start of the first word is lost meanwhile. waveIn opens the device in
about 10 ms, so recording starts when the key is pressed. The listener is a
long-lived process, so it can own the recording; stop() just flags the capture
thread. The file has the same layout as ffmpeg's (16 kHz mono 16-bit WAV that
grows while recording), so the worker streams it the same way.
"""
from __future__ import annotations

import ctypes
import struct
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

winmm = ctypes.WinDLL("winmm")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WAVE_MAPPER = 0xFFFFFFFF
CALLBACK_EVENT = 0x00050000
WHDR_DONE = 0x1
RATE, BUFFER_MS, BUFFERS = 16000, 40, 8
BUFFER_BYTES = RATE * 2 * BUFFER_MS // 1000
HEADER = (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
          + b"data" + struct.pack("<I", 0xFFFFFFFF))


class WAVEINCAPSW(ctypes.Structure):
    _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD), ("vDriverVersion", wintypes.UINT),
                ("szPname", wintypes.WCHAR * 32), ("dwFormats", wintypes.DWORD), ("wChannels", wintypes.WORD),
                ("wReserved1", wintypes.WORD)]


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class WAVEHDR(ctypes.Structure):
    _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD), ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD), ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


HWAVEIN = ctypes.c_void_p
winmm.waveInGetNumDevs.restype = wintypes.UINT
winmm.waveInGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(WAVEINCAPSW), wintypes.UINT]
winmm.waveInOpen.argtypes = [ctypes.POINTER(HWAVEIN), wintypes.UINT, ctypes.POINTER(WAVEFORMATEX), ctypes.c_size_t,
                             ctypes.c_size_t, wintypes.DWORD]
for _name in ("waveInPrepareHeader", "waveInUnprepareHeader", "waveInAddBuffer"):
    getattr(winmm, _name).argtypes = [HWAVEIN, ctypes.POINTER(WAVEHDR), wintypes.UINT]
for _name in ("waveInStart", "waveInStop", "waveInReset", "waveInClose"):
    getattr(winmm, _name).argtypes = [HWAVEIN]
winmm.waveInGetErrorTextW.argtypes = [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.SetEvent.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]


def devices() -> list[str]:
    """Names of the recording devices. The API cuts them to 31 characters."""
    names = []
    for i in range(winmm.waveInGetNumDevs()):
        caps = WAVEINCAPSW()
        winmm.waveInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps))
        names.append(caps.szPname)
    return names


def _error(code: int) -> str:
    text = ctypes.create_unicode_buffer(256)
    winmm.waveInGetErrorTextW(code, text, 256)
    return f"{text.value or 'error'} ({code})"


class Recording:
    """One recording to a WAV file, running on its own thread until stopped or max_seconds."""

    def __init__(self, device: int, path: Path, max_seconds: float, on_end: Callable[[], None] | None = None):
        self.device = device
        self.path = path
        self.max_seconds = max_seconds
        self.on_end = on_end
        self.running = False
        self.bytes = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Open the mic and start capturing. Raises OSError if the device won't open."""
        fmt = WAVEFORMATEX(1, 1, RATE, RATE * 2, 2, 16, 0)
        self._event = kernel32.CreateEventW(None, False, False, None)
        self._handle = HWAVEIN()
        code = winmm.waveInOpen(ctypes.byref(self._handle), self.device, ctypes.byref(fmt),
                                int(self._event), 0, CALLBACK_EVENT)
        if code:
            kernel32.CloseHandle(self._event)
            raise OSError(f"waveInOpen: {_error(code)}")
        self._buffers = [ctypes.create_string_buffer(BUFFER_BYTES) for _ in range(BUFFERS)]
        self._headers = []
        for buf in self._buffers:
            hdr = WAVEHDR(ctypes.addressof(buf), BUFFER_BYTES, 0, 0, 0, 0, None, 0)
            winmm.waveInPrepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._headers.append(hdr)
        self._file = self.path.open("wb")
        self._file.write(HEADER)
        self._file.flush()
        code = winmm.waveInStart(self._handle)
        if code:
            self._close()
            raise OSError(f"waveInStart: {_error(code)}")
        self.running = True
        self._thread = threading.Thread(target=self._run, name="winmm-capture", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        """Stop capturing and wait until the file is complete."""
        self._stop.set()
        if self.running:
            kernel32.SetEvent(self._event)
        if self._thread is not None:
            self._thread.join(timeout)

    def _drain(self, index: int, requeue: bool) -> int:
        """Write every finished buffer, in order. Returns the next buffer to look at."""
        while self._headers[index].dwFlags & WHDR_DONE:
            hdr = self._headers[index]
            if hdr.dwBytesRecorded:
                self._file.write(ctypes.string_at(hdr.lpData, hdr.dwBytesRecorded))
                self.bytes += hdr.dwBytesRecorded
            hdr.dwFlags &= ~WHDR_DONE
            hdr.dwBytesRecorded = 0
            if requeue:
                winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            index = (index + 1) % BUFFERS
        self._file.flush()
        return index

    def _run(self) -> None:
        index = 0
        deadline = time.monotonic() + self.max_seconds
        try:
            while not self._stop.is_set() and time.monotonic() < deadline:
                kernel32.WaitForSingleObject(self._event, 100)
                index = self._drain(index, requeue=True)
        finally:
            winmm.waveInStop(self._handle)
            winmm.waveInReset(self._handle)  # hands back the partly filled buffer too
            self._drain(index, requeue=False)
            self._close()
            self.running = False
            if self.on_end is not None:
                self.on_end()

    def _close(self) -> None:
        for hdr in getattr(self, "_headers", []):
            winmm.waveInUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
        winmm.waveInClose(self._handle)
        kernel32.CloseHandle(self._event)
        try:
            self._file.seek(4)
            self._file.write(struct.pack("<I", 36 + self.bytes))
            self._file.seek(40)
            self._file.write(struct.pack("<I", self.bytes))
        finally:
            self._file.close()
