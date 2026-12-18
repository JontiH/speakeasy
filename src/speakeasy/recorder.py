"""Mic capture. ffmpeg normally, started and stopped from separate processes.

The Windows tray listener records in-process instead (winmm.py), because
ffmpeg takes about 0.7 s to open the mic and the first words are lost.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import struct
import subprocess
import time
from pathlib import Path

from .config import PID_FILE, STATE_DIR, WAV_FILE, WINDOWS, mark

if WINDOWS:
    from . import win32, winmm

# Only the long-lived tray listener may record in-process; a command line run
# would end, and the recording with it, as soon as it returned.
_inprocess_ok = False
_active = None  # the running winmm.Recording


def allow_inprocess() -> None:
    global _inprocess_ok
    _inprocess_ok = True


def ffmpeg_exe() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    if WINDOWS:
        # winget puts ffmpeg here, but processes started before the install
        # (like the tray listener) don't have it on PATH yet.
        linked = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
        if linked.exists():
            return str(linked)
    return "ffmpeg"


def dshow_devices() -> list[str]:
    """Names of the DirectShow audio capture devices, as ffmpeg lists them."""
    try:
        listing = subprocess.run(
            [ffmpeg_exe(), "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            creationflags=win32.CREATE_NO_WINDOW if WINDOWS else 0,
        ).stderr
    except (OSError, subprocess.TimeoutExpired):
        return []
    return re.findall(r'\]\s+"(.+)"\s+\(audio\)', listing)


def pick_default(names: list[str], windows_default: str | None, ignore: list[str]) -> str:
    """The mic "default" means: Windows' default, unless it matches an ignore
    pattern (like a webcam), else the first mic that doesn't match one."""
    if not names:
        raise RuntimeError("ffmpeg found no microphone")

    def ignored(name: str) -> bool:
        return any(p.lower() in name.lower() for p in ignore)

    if windows_default in names and not ignored(windows_default):
        return windows_default
    return next((n for n in names if not ignored(n)), names[0])


def input_args(audio: dict, device: str | None = None) -> list[str]:
    """ffmpeg arguments that open the configured mic."""
    backend, device = audio["backend"], device or audio["device"]
    if backend == "winmm":  # in-process capture; ffmpeg (setup, fallback) uses DirectShow
        backend = "dshow"
    if backend != "dshow":
        return ["-f", backend, "-i", device]
    if device == "default":  # DirectShow has no default device
        device = pick_default(dshow_devices(), win32.default_capture_name() if WINDOWS else None,
                              audio.get("ignore_devices", []))
    # dshow buffers 500 ms by default, which would all be lost on stop.
    return ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={device}"]


def _alive(pid: int, kind: str = "ffmpeg") -> bool:
    if WINDOWS:
        return win32.pid_alive(pid, "python" if kind == "winmm" else "ffmpeg")
    os.kill(pid, 0)
    return True


def recording_pid() -> int | None:
    """The process doing the recording. For winmm that's the tray listener itself."""
    global _active
    if _active is not None:
        if _active.running:
            return os.getpid()
        _active = None  # reached max_seconds
    try:
        fields = PID_FILE.read_text().split()
        pid = int(fields[0])
        return pid if _alive(pid, fields[1] if len(fields) > 1 else "ffmpeg") else None
    except (OSError, ValueError, IndexError):
        return None


def recording_key() -> str | None:
    """Tells recordings apart, or None if nothing is recording.

    The pid alone isn't enough: with winmm every recording has the
    listener's pid, so the worker's streamer took the second recording for
    the first one, which it had already finished, and never streamed again.
    """
    pid = recording_pid()
    if pid is None:
        return None
    try:
        return PID_FILE.read_text().strip() or str(pid)
    except OSError:
        return str(pid)


def is_recording() -> bool:
    if recording_pid() is not None:
        return True
    PID_FILE.unlink(missing_ok=True)
    return False


def ended_by_itself() -> bool:
    """ffmpeg hit max_seconds and exited, leaving a recording nobody stopped.

    Stop and cancel always move or delete the file, so one with no live
    ffmpeg behind it is unprocessed audio.
    """
    return (recording_pid() is None and WAV_FILE.exists()
            and WAV_FILE.stat().st_size >= 1024)


def winmm_device(audio: dict, names: list[str], windows_default: str | None) -> int:
    """Index of the waveIn device for audio.device. Its names are cut to 31 characters."""
    device = audio["device"]
    if device == "default":
        name = pick_default(names, (windows_default or "")[:31] or None, audio.get("ignore_devices", []))
    else:
        name = next((n for n in names if device.startswith(n) or n.startswith(device)), None)
        if name is None:
            raise RuntimeError(f"no recording device called {device!r}")
    return names.index(name)


def _start_winmm(audio: dict) -> bool:
    """Record in this process. False if that isn't possible and ffmpeg should do it."""
    global _active
    if not (WINDOWS and _inprocess_ok and audio["backend"] == "winmm"):
        return False
    try:
        names = winmm.devices()
        index = winmm_device(audio, names, win32.default_capture_name())
        recording = winmm.Recording(index, WAV_FILE, audio["max_seconds"], on_end=_winmm_ended)
        recording.start()
    except (OSError, RuntimeError) as exc:
        mark(f"in-process capture failed, using ffmpeg: {exc}")
        return False
    _active = recording
    PID_FILE.write_text(f"{os.getpid()} winmm {time.time_ns()}")
    mark(f"capturing from {names[index]!r}")
    return True


def _winmm_ended() -> None:
    # Runs on the capture thread when it stops, or at max_seconds: other
    # processes (the worker) learn the recording is over from the pid file.
    PID_FILE.unlink(missing_ok=True)


def start(cfg: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    WAV_FILE.unlink(missing_ok=True)
    audio = cfg["audio"]
    if _start_winmm(audio):
        return
    cmd = [
        ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
        *input_args(audio),
        "-t", str(audio["max_seconds"]),
        "-ac", "1", "-ar", "16000",  # mono 16 kHz, what both engines expect
        # Without this ffmpeg writes in large blocks, and the worker can't read
        # the recording while it's still going.
        "-flush_packets", "1",
        str(WAV_FILE),
    ]
    # On Windows ffmpeg gets a console with no window, so stop() can send it Ctrl+C.
    if WINDOWS:
        win32.enable_ctrl_c()
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                            creationflags=win32.CREATE_NO_WINDOW if WINDOWS else 0)
    PID_FILE.write_text(str(proc.pid))


def _stop_winmm() -> bool:
    global _active
    if _active is None:
        return False
    recording, _active = _active, None
    recording.stop()
    return True


def stop() -> None:
    """Stop ffmpeg and wait until it has finished writing the file."""
    if _stop_winmm():
        PID_FILE.unlink(missing_ok=True)
        fix_wav_header(WAV_FILE)
        return
    pid = recording_pid()
    PID_FILE.unlink(missing_ok=True)
    if pid is None:
        return
    if WINDOWS:
        # Ctrl+C lets ffmpeg finalize the WAV. If it doesn't stop, kill it and
        # write the header sizes ourselves.
        if not (win32.send_ctrl_c(pid) and win32.wait_exit(pid, 5)):
            win32.terminate(pid)
            win32.wait_exit(pid, 2)
        fix_wav_header(WAV_FILE)
        return
    os.kill(pid, signal.SIGINT)  # SIGINT lets ffmpeg finalize the WAV
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.1)


def cancel() -> bool:
    """Stop ffmpeg and delete the recording. False if nothing was recording."""
    if _active is not None and _active.running:
        _stop_winmm()
        PID_FILE.unlink(missing_ok=True)
        for _ in range(20):
            try:
                WAV_FILE.unlink(missing_ok=True)
                break
            except PermissionError:
                time.sleep(0.05)
        return True
    pid = recording_pid()
    if pid is None:
        PID_FILE.unlink(missing_ok=True)
        return False
    PID_FILE.unlink(missing_ok=True)
    if WINDOWS:
        win32.terminate(pid)
        win32.wait_exit(pid, 2)  # Windows can't delete a file that's still open
    else:
        os.kill(pid, signal.SIGTERM)
    for _ in range(20):
        try:
            WAV_FILE.unlink(missing_ok=True)
            break
        except PermissionError:
            time.sleep(0.05)
    return True


def fix_wav_header(path: Path) -> None:
    """Set the RIFF and data sizes from the file length.

    ffmpeg writes them when it exits cleanly; a killed ffmpeg leaves
    placeholders, and the wave module then sees no samples.
    """
    try:
        size = path.stat().st_size
        with path.open("r+b") as fh:
            head = fh.read(512)
            data = head.find(b"data")
            if not head.startswith(b"RIFF") or data < 0:
                return
            riff_size, data_size = size - 8, size - data - 8
            if struct.unpack_from("<I", head, 4)[0] == riff_size and \
                    struct.unpack_from("<I", head, data + 4)[0] == data_size:
                return
            fh.seek(4)
            fh.write(struct.pack("<I", riff_size))
            fh.seek(data + 4)
            fh.write(struct.pack("<I", data_size))
    except OSError:
        pass
