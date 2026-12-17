"""A log of every dictation that survives logout, one JSON line each.

Records the raw and cleaned text, timings, audio levels, the focused window,
how the text was sent and the machine's state, so misheard words, slow runs
and failed pastes can be studied afterwards. timing.log lives on a tmpfs and
only has the steps; this is the durable version.

Nothing here may break a dictation: begin/note/finish swallow every error.
"""
from __future__ import annotations

import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import time
import wave
from datetime import datetime
from pathlib import Path

from . import config
from .config import mark

_run: dict | None = None

# Substrings of timing-log lines that mark a run worth a second look.
FLAGS = (
    ("ydotool timed out", "ydotool_timeout"),
    ("restarting ydotoold", "ydotoold_restart"),
    ("emitted no keys", "no_keys"),
    ("emitted late", "keys_late"),
    ("can't watch", "keywatch_unavailable"),
    ("FAILED", "failed"),
    ("wl-clipboard", "wl_clipboard_focus"),
    ("enter skipped", "enter_skipped"),
    ("worker unavailable", "worker_fallback"),
    ("worker failed", "worker_failed"),
    ("not streamed", "not_streamed"),
    ("stream error", "stream_error"),
    ("stream finish failed", "stream_error"),
    ("modifiers still held", "modifiers_held"),
)


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("history", {}).get("enabled", False))


def history_dir(cfg: dict) -> Path:
    custom = cfg.get("history", {}).get("dir")
    return Path(custom).expanduser() if custom else config.HISTORY_DIR


def begin(cfg: dict) -> None:
    """Start collecting for one dictation. Call at the top of the flow."""
    global _run
    try:
        if not enabled(cfg):
            _run = None
            return
        _run = {"events": [], "output": {}, "stamps": {"begin": config.elapsed()}}
        config.capture_marks(_run["events"])
    except Exception:
        _run = None


def note(**fields) -> None:
    if _run is not None:
        _run.update(fields)


def output(**fields) -> None:
    """Details of how the text reached the focused window."""
    if _run is not None:
        _run["output"].update(fields)


def stamp(name: str) -> None:
    """Remember how far into the process this step was reached."""
    if _run is not None:
        _run["stamps"][name] = config.elapsed()


def finish(cfg: dict, outcome: str) -> None:
    """Write the record. Run it after the text is delivered: it costs ~50 ms."""
    global _run
    run, _run = _run, None
    config.capture_marks(None)
    if run is None:
        return
    try:
        _append(cfg, _record(cfg, run, outcome))
    except Exception as exc:
        mark(f"history write failed: {type(exc).__name__}: {exc}")


def _record(cfg: dict, run: dict, outcome: str) -> dict:
    now = time.time()
    rid = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "-" + secrets.token_hex(2)
    events, stamps = run["events"], run["stamps"]
    wav = run.get("wav")
    audio = audio_stats(Path(wav)) if wav else None
    if audio is not None and cfg.get("history", {}).get("audio", False):
        audio["file"] = _keep_audio(cfg, Path(wav), rid)
    lines = events + ((run.get("transcription") or {}).get("events") or [])
    # Window lines carry titles, which can say anything ("Fix FAILED deploys").
    lines = [line for line in lines if "focused window" not in line]
    flags = sorted({flag for line in lines for needle, flag in FLAGS if needle in line})
    return {
        "v": 1,
        "id": rid,
        "ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "outcome": outcome,
        "ended_by_itself": run.get("ended_by_itself"),
        "error": run.get("error"),
        "traceback": run.get("traceback"),
        "text": run.get("text"),
        "raw": run.get("raw"),
        "audio": audio,
        "transcription": run.get("transcription"),
        "timing": _timing(stamps, config.elapsed()),
        "output": run["output"] or None,
        "flags": flags,
        "settings": _settings(cfg),
        "system": system_state(),
        "events": events,
    }


def _timing(stamps: dict, total: float) -> dict:
    def gap(a: str, b: str) -> float | None:
        return round(stamps[b] - stamps[a], 2) if a in stamps and b in stamps else None

    return {
        "stop_s": gap("begin", "stopped"),
        "transcribe_s": gap("stopped", "transcribed"),
        "emit_s": gap("transcribed", "emitted"),
        "wait_s": round(stamps["emitted"], 2) if "emitted" in stamps else None,
        "total_s": round(total, 2),
    }


def _settings(cfg: dict) -> dict:
    engine = cfg.get("engine")
    section = cfg.get(engine, {}) if engine else {}
    out = cfg.get("output", {})
    return {
        "engine": engine,
        "model": section.get("model") or section.get("size"),
        "quantization": section.get("quantization") or section.get("compute_type"),
        "stream": section.get("stream"),
        "output_mode": out.get("mode"),
        "press_enter": out.get("press_enter"),
        "commit": _git_commit(),
    }


def _git_commit() -> str | None:
    flags = {}
    if config.WINDOWS:
        from . import win32

        flags["creationflags"] = win32.CREATE_NO_WINDOW  # pythonw has no console to inherit
    try:
        done = subprocess.run(["git", "-C", str(config.REPO), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=2, check=False, **flags)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None


def _db(level: float) -> float:
    return round(20 * math.log10(max(level, 1e-5)), 1)


def audio_stats(path: Path) -> dict | None:
    """Length and levels of a 16-bit WAV, to tell a quiet mic from a bad transcript."""
    import numpy as np

    try:
        with wave.open(str(path)) as fh:
            rate, frames = fh.getframerate(), fh.readframes(fh.getnframes())
    except (OSError, EOFError, wave.Error):
        return None
    x = np.frombuffer(frames[: len(frames) // 2 * 2], dtype="<i2").astype(np.float32) / 32768
    if not x.size:
        return {"seconds": 0.0}
    win = max(rate // 10, 1)
    n = x.size // win
    # Share of 100 ms windows louder than -45 dBFS: roughly how much of it is speech.
    active = None
    if n:
        levels = np.sqrt((x[: n * win].reshape(n, win) ** 2).mean(axis=1))
        active = round(float((levels > 10 ** (-45 / 20)).mean()) * 100)
    return {
        "seconds": round(x.size / rate, 1),
        "peak_db": _db(float(np.abs(x).max())),
        "rms_db": _db(float(np.sqrt((x ** 2).mean()))),
        "active_pct": active,
        "clipped_pct": round(float((np.abs(x) >= 0.999).mean()) * 100, 3),
    }


def _keep_audio(cfg: dict, wav: Path, rid: str) -> str | None:
    folder = history_dir(cfg) / "audio"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = folder / f"{rid}.wav"
    shutil.copyfile(wav, dest)
    return str(dest.relative_to(history_dir(cfg)))


def rss_mb() -> int | None:
    """This process's resident memory (Linux only)."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def _meminfo_available_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def _battery() -> dict | None:
    for bat in sorted(Path("/sys/class/power_supply").glob("BAT*")):
        try:
            return {"status": (bat / "status").read_text().strip(),
                    "pct": int((bat / "capacity").read_text())}
        except (OSError, ValueError):
            continue
    return None


def _command(*cmd: str) -> str | None:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None


def system_state() -> dict:
    """Machine state that could explain a slow or failed dictation."""
    state: dict = {"host": socket.gethostname()}
    try:
        state["load"] = [round(v, 2) for v in os.getloadavg()]
    except (OSError, AttributeError):  # no getloadavg on Windows
        pass
    if not config.WINDOWS:
        from . import output as out_mod

        state["mem_available_mb"] = _meminfo_available_mb()
        state["battery"] = _battery()
        state["power_profile"] = _command("powerprofilesctl", "get")
        try:
            state["ydotoold_age_h"] = round((time.time() - out_mod.YDOTOOL_SOCKET.stat().st_mtime) / 3600, 1)
        except OSError:
            state["ydotoold_age_h"] = None
        state["ydotoold_device"] = out_mod.ydotoold_device() is not None
        state["ydotoold_state"] = _command("systemctl", "--user", "is-active", "ydotoold")
    return {k: v for k, v in state.items() if v is not None}


def _append(cfg: dict, record: dict) -> None:
    folder = history_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / (time.strftime("%Y-%m") + ".jsonl")
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
