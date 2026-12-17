"""A log of every dictation that survives logout, one JSON line each.

Records the raw and cleaned text, timings, audio levels, the focused window,
how the text was sent and the machine's state, so misheard words, slow runs
and failed pastes can be studied afterwards. timing.log lives on a tmpfs and
only has the steps; this is the durable version.

It must never slow or break a dictation, so the hotkey process does the least
it can, after the text is sent: finish() copies the recording and writes what
it already knows into a spool folder, then starts a detached, low-priority
`speakeasy --log-history` process for the rest (audio stats, system probes,
appending the line). The copy matters on Windows, where a file another process
has open can't be replaced, so the writer must never hold last.wav. A spool
entry the writer never got to is picked up by the next one. Every public
function here swallows its errors.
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


def spool_dir(cfg: dict) -> Path:
    return history_dir(cfg) / ".spool"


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


def note_call(name: str, fn) -> None:
    """note(name=fn()), but only runs fn when history is on, and never raises."""
    if _run is None:
        return
    try:
        _run[name] = fn()
    except Exception:
        pass


def note_transcription(detail: dict) -> None:
    """Keep the worker reply's raw text and details for the record."""
    if _run is None:
        return
    try:
        _run["raw"] = detail.get("raw")
        _run["transcription"] = {k: detail[k] for k in ("path", "chunks", "took_s", "worker", "events")
                                 if detail.get(k) is not None}
    except Exception:
        pass


def output(**fields) -> None:
    """Details of how the text reached the focused window."""
    if _run is not None:
        _run["output"].update(fields)


def stamp(name: str) -> None:
    """Remember how far into the process this step was reached."""
    if _run is not None:
        _run["stamps"][name] = config.elapsed()


def finish(cfg: dict, outcome: str) -> None:
    """Queue the record and start the process that writes it. Returns in a few ms."""
    global _run
    run, _run = _run, None
    config.capture_marks(None)
    if run is None:
        return
    try:
        began = time.perf_counter()
        payload = _payload(cfg, run, outcome)
        folder = spool_dir(cfg)
        _private_dir(history_dir(cfg))
        _private_dir(folder)
        payload["has_wav"] = _spool_wav(run.get("wav"), folder / f"{payload['id']}.wav")
        payload["queue_ms"] = round((time.perf_counter() - began) * 1000, 2)
        tmp = folder / f"{payload['id']}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(folder / f"{payload['id']}.json")  # the writer never sees a half-written file
        _spawn_writer(cfg)
        mark(f"history queued in {(time.perf_counter() - began) * 1000:.1f} ms")
    except Exception as exc:
        mark(f"history queue failed: {type(exc).__name__}: {exc}")


def _payload(cfg: dict, run: dict, outcome: str) -> dict:
    now = time.time()
    # Sorts by time to the microsecond, so the writer appends in dictation order.
    rid = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{int(now * 1e6) % 1000000:06d}-{secrets.token_hex(2)}"
    stamps = run["stamps"]
    return {
        "v": 1,
        "id": rid,
        "ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "finished": now,
        "outcome": outcome,
        "ended_by_itself": run.get("ended_by_itself"),
        "error": run.get("error"),
        "traceback": run.get("traceback"),
        "text": run.get("text"),
        "raw": run.get("raw"),
        "transcription": run.get("transcription"),
        "timing": _timing(stamps, config.elapsed()),
        "output": run["output"] or None,
        "settings": _settings(cfg),
        "events": run["events"],
        "history_dir": str(history_dir(cfg)),
        "keep_audio": bool(cfg.get("history", {}).get("audio", False)),
    }


def _spool_wav(wav: str | None, dest: Path) -> bool:
    if not wav:
        return False
    try:
        shutil.copyfile(wav, dest)
        dest.chmod(0o600)
        return True
    except OSError:
        return False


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
    }


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def _spawn_writer(cfg: dict) -> None:
    cmd, env = config.self_command("--log-history", str(spool_dir(cfg)), console=False)
    kwargs: dict = dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if config.WINDOWS:
        from . import win32

        kwargs["creationflags"] = win32.detached_flags() | win32.BELOW_NORMAL_PRIORITY_CLASS
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


# --- the detached writer: everything below runs in `speakeasy --log-history` ---


def run_detached(spool: Path) -> None:
    """Entry point of `speakeasy --log-history`."""
    config.set_role("history: ")
    if hasattr(os, "nice"):
        try:
            os.nice(10)  # never compete with the next dictation
        except OSError:
            pass
    drain(spool)


def drain(spool: Path) -> None:
    """Turn every spooled payload into a history line. One writer at a time."""
    from .worker import release_lock, take_lock

    for _ in range(3):
        lock = take_lock(spool / ".lock")
        if lock is None:
            return  # a writer is running and will see new files
        try:
            for path in sorted(spool.glob("*.json")):
                _drain_one(path)
        finally:
            release_lock(lock)
        if not any(spool.glob("*.json")):  # one may have landed as the lock was released
            return


def _drain_one(path: Path) -> None:
    began = time.perf_counter()
    payload: dict = {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        record = _finalize(payload, path)
        _append(Path(payload["history_dir"]), payload["finished"], record)
        path.with_suffix(".wav").unlink(missing_ok=True)  # still here when the audio isn't kept
        path.unlink()
        mark(f"history written in {(time.perf_counter() - began) * 1000:.0f} ms")
    except Exception as exc:
        mark(f"history write failed: {type(exc).__name__}: {exc}")
        try:
            path.replace(path.with_suffix(".failed"))  # kept with its .wav for a look, not retried
        except OSError:
            pass


def _finalize(payload: dict, path: Path) -> dict:
    """The slow half of the record: audio, system state, code version."""
    events = payload["events"]
    lines = events + ((payload.get("transcription") or {}).get("events") or [])
    # Window lines carry titles, which can say anything ("Fix FAILED deploys").
    lines = [line for line in lines if "focused window" not in line]
    flags = sorted({flag for line in lines for needle, flag in FLAGS if needle in line})
    return {
        "v": payload["v"],
        "id": payload["id"],
        "ts": payload["ts"],
        "outcome": payload["outcome"],
        "ended_by_itself": payload["ended_by_itself"],
        "error": payload["error"],
        "traceback": payload["traceback"],
        "text": payload["text"],
        "raw": payload["raw"],
        "audio": _audio(payload, path.with_suffix(".wav")),
        "transcription": payload["transcription"],
        "timing": payload["timing"],
        "output": payload["output"],
        "flags": flags,
        "queue_ms": payload.get("queue_ms"),
        "settings": {**payload["settings"], "commit": _git_commit()},
        "system": system_state(),
        "events": events,
    }


def _audio(payload: dict, wav: Path) -> dict | None:
    if not payload.get("has_wav"):
        return None
    stats = audio_stats(wav)
    if stats is not None and payload.get("keep_audio"):
        folder = Path(payload["history_dir"]) / "audio"
        _private_dir(folder)
        dest = folder / f"{payload['id']}.wav"
        os.replace(wav, dest)  # same disk as the spool, so a rename, not a copy
        stats["file"] = str(dest.relative_to(folder.parent))
    return stats


def _append(folder: Path, finished: float, record: dict) -> None:
    _private_dir(folder)
    path = folder / (time.strftime("%Y-%m", time.localtime(finished)) + ".jsonl")
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)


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
