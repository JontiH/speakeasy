"""Getting text into the focused window on GNOME Wayland, or on Windows.

On Windows the clipboard, typing, key presses and the focused window go
through the Win32 API (win32.py) instead of wl-copy, ydotool and the GNOME
extension. Everything else, like when to paste and when to press Enter, is
shared.
"""
from __future__ import annotations

import ast
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

from . import history
from .config import WINDOWS, mark
from .notify import notify

if WINDOWS:
    from . import win32

# Ubuntu's ydotoold 0.1.8 always listens here; 1.x reads YDOTOOL_SOCKET.
YDOTOOL_SOCKET = Path(os.environ.get("YDOTOOL_SOCKET", "/tmp/.ydotool_socket"))


def _ydotool_delay() -> str:
    # Without ydotoold, each call makes a fresh uinput device and GNOME drops
    # the first keys while it registers it.
    return "0" if YDOTOOL_SOCKET.exists() else "400"


def _restart_ydotoold() -> bool:
    mark("restarting ydotoold")
    try:
        done = subprocess.run(["systemctl", "--user", "restart", "ydotoold"],
                              capture_output=True, check=False, timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _refresh_stale_ydotoold(out: dict) -> None:
    # A long-running ydotoold wedges: it accepts the paste, drops it without
    # an error, and only the next call blocks. The socket is created at daemon
    # start, so its mtime is the daemon's age. Runs after the text is sent:
    # GNOME drops the first keys from a fresh daemon's new device, so a restart
    # needs to happen well before the next dictation.
    max_age_h = out.get("ydotoold_max_age_h", 12)
    if not max_age_h or not out.get("restart_ydotoold", True):
        return
    try:
        age_s = time.time() - YDOTOOL_SOCKET.stat().st_mtime
    except OSError:
        return
    if age_s <= max_age_h * 3600:
        return
    mark(f"ydotoold up {age_s / 3600:.0f}h, restarting after this dictation")
    _restart_ydotoold()


INPUT_DEVICES = Path("/proc/bus/input/devices")
YDOTOOLD_DEVICE_NAME = "ydotoold virtual device"


def ydotoold_device() -> Path | None:
    """The /dev/input node of ydotoold's virtual keyboard, if it exists."""
    try:
        blocks = INPUT_DEVICES.read_text(errors="replace").split("\n\n")
    except OSError:
        return None
    # Keep the last match: during a restart the newest device is the one
    # whose daemon owns the socket.
    node = None
    for block in blocks:
        if f'Name="{YDOTOOLD_DEVICE_NAME}"' not in block:
            continue
        for line in block.splitlines():
            if line.startswith("H: Handlers="):
                node = next((h for h in line.split("=", 1)[1].split() if h.startswith("event")), node)
    return Path("/dev/input") / node if node else None


class KeyWatch:
    """Reads ydotoold's device to tell whether a ydotool call emitted anything.

    A wedged ydotoold accepts a call and exits 0 but sends no events, which
    is otherwise indistinguishable from a paste that worked.
    """

    def __init__(self, fd: int):
        self.fd = fd

    @classmethod
    def open(cls, out: dict) -> KeyWatch | None:
        if not out.get("check_keys_sent", True):
            return None
        device = ydotoold_device()
        if device is None:
            return None
        try:
            return cls(os.open(device, os.O_RDONLY | os.O_NONBLOCK))
        except OSError as e:
            mark(f"can't watch {device}: {e.strerror}")
            return None

    def saw_events(self, wait_s: float) -> bool:
        # Any event counts, including SYN_DROPPED after a long type overflows
        # the kernel's per-client buffer.
        ready, _, _ = select.select([self.fd], [], [], wait_s)
        if not ready:
            return False
        try:
            return bool(os.read(self.fd, 4096))
        except OSError:
            # The device vanished mid-call. Unknown, so count it as sent
            # rather than risk typing the text twice.
            return True

    def close(self) -> None:
        os.close(self.fd)


def _wait_for_ydotoold(timeout_s: float = 2.0) -> None:
    # GNOME drops the first keys from a device it hasn't registered yet.
    deadline = time.monotonic() + timeout_s
    while ydotoold_device() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.4)


def _signal_ydotoold(signal: str) -> None:
    try:
        subprocess.run(["systemctl", "--user", "kill", "-s", signal, "ydotoold"],
                       capture_output=True, check=False, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def _attempt(cmd: list[str], out: dict, timeout: float, stdin: bytes | None,
             can_restart: bool) -> tuple[bool | None, bool | None]:
    """(ydotool exit ok, None on timeout; events seen, None when unwatched)."""
    watch = KeyWatch.open(out)
    try:
        try:
            ok = subprocess.run(cmd, input=stdin, capture_output=True, check=False,
                                timeout=timeout).returncode == 0
        except subprocess.TimeoutExpired:
            mark(f"ydotool timed out after {timeout:.1f}s")
            ok = None
        if watch is None or ok is False:
            return ok, None
        sent = watch.saw_events(out.get("check_keys_wait_ms", 300) / 1000)
        if not sent and can_restart:
            # A slow daemon could still emit between this check and the
            # restart, and the retry would then paste twice. Freeze it and
            # look once more; the restart sends SIGCONT along with SIGTERM.
            _signal_ydotoold("STOP")
            if watch.saw_events(0):
                mark("ydotoold emitted late")
                _signal_ydotoold("CONT")
                sent = True
        if ok and not sent:
            mark("ydotoold emitted no keys")
        return ok, sent
    finally:
        if watch is not None:
            watch.close()


def _run_ydotool(cmd: list[str], out: dict, timeout: float, stdin: bytes | None = None,
                 retry: bool = False) -> bool:
    # A hung ydotoold either blocks ydotool forever or accepts the call and
    # drops it. Kill the call at the deadline, watch the device for events,
    # and on either failure restart the daemon. `retry` marks calls that are
    # safe to repeat blind (key combos); with a watch, anything is retried
    # only when no events went out, so partial typing never repeats.
    can_restart = bool(out.get("restart_ydotoold", True))
    ok, sent = _attempt(cmd, out, timeout, stdin, can_restart)
    if ok and sent is not False:
        return True
    if ok is False:
        return False
    if not can_restart:
        return False
    if not _restart_ydotoold():
        if sent is False:
            _signal_ydotoold("CONT")
        return False
    if sent is True:
        # Timed out after the events went out: a combo is done, typing may be partial.
        return retry
    if not (retry or sent is False):
        return False
    _wait_for_ydotoold()
    ok, sent = _attempt(cmd, out, timeout, stdin, can_restart=False)
    return bool(ok and sent is not False)


def type_text(text: str, out: dict) -> bool:
    if WINDOWS:
        return win32.type_unicode(text, out.get("key_delay_ms", 4))
    # wtype can't be used: Mutter has no virtual-keyboard protocol.
    # Text goes on stdin so a leading "-" isn't read as a flag.
    key_delay_ms = out.get("key_delay_ms", 4)
    cmd = ["ydotool", "type", "--key-delay", str(key_delay_ms), "--delay", _ydotool_delay(), "--file", "-"]
    timeout = out.get("ydotool_timeout_s", 3) + len(text) * key_delay_ms / 1000
    return _run_ydotool(cmd, out, timeout, stdin=text.encode())


def press_keys(combo: str, out: dict) -> bool:
    if WINDOWS:
        return win32.send_keys(combo)
    # ydotool 0.1.8 exits 0 on unknown key names, so a typo fails silently.
    cmd = ["ydotool", "key", "--delay", _ydotool_delay(), combo]
    return _run_ydotool(cmd, out, out.get("ydotool_timeout_s", 3), retry=True)


def focused_window() -> dict | None:
    """App and title of the focused window, from the focused-window GNOME extension."""
    if WINDOWS:
        return win32.foreground_window()
    try:
        result = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.gnome.Shell",
             "--object-path", "/org/gnome/Shell/FocusedWindow",
             "--method", "org.gnome.Shell.FocusedWindow.Get"],
            capture_output=True, text=True, check=False, timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(ast.literal_eval(result.stdout.strip())[0])
    except (ValueError, SyntaxError, IndexError):
        return None


WL_CLIPBOARD_RETRIES = 5
WL_CLIPBOARD_RETRY_DELAY_S = 0.05


def _focused_window_after_copy() -> dict | None:
    # wl-copy maps a short-lived "wl-clipboard" surface that can still hold
    # focus right after it returns, which would mean typing instead of pasting
    # and no Enter. Give focus up to ~250 ms to return to the real window.
    win = focused_window()
    for attempt in range(1, WL_CLIPBOARD_RETRIES + 1):
        if win is None or win.get("title") != "wl-clipboard":
            break
        mark(f"focus still on wl-clipboard, re-reading ({attempt}/{WL_CLIPBOARD_RETRIES})")
        time.sleep(WL_CLIPBOARD_RETRY_DELAY_S)
        win = focused_window()
    return win


def window_matches(win: dict | None, patterns: list[str], keys: tuple[str, ...]) -> bool:
    if win is None:
        return False
    haystack = " ".join(win.get(k, "") for k in keys).lower()
    return any(p.lower() in haystack for p in patterns)


def copy(text: str) -> int:
    """Put text on the clipboard. Returns an exit code: 0 is success."""
    if WINDOWS:
        return 0 if win32.set_clipboard(text) else 1
    return subprocess.run(["wl-copy"], input=text.encode(), check=False).returncode


def emit(cfg: dict, text: str) -> None:
    out = cfg["output"]
    mode = out["mode"]
    if mode == "stdout":
        sys.stdout.write(text)
        return
    # Every other mode copies too, so a failed type never loses the text.
    copied = copy(text)
    mark(f"copied (exit {copied})")
    history.output(mode=mode, copy_exit=copied)
    if mode == "clipboard":
        return

    if WINDOWS and not win32.wait_modifiers_released():
        # The hotkey's Win key is still down; typing now would fire shortcuts.
        mark("modifiers still held after 2 s")
    enter_only_in = out.get("enter_only_in", [])
    paste_in = out.get("paste_in", [])
    try:
        _send(out, text, enter_only_in, paste_in)
    finally:
        _refresh_stale_ydotoold(out)


def _send(out: dict, text: str, enter_only_in: list, paste_in: list) -> None:
    win = _focused_window_after_copy() if enter_only_in or paste_in else None
    mark(f"focused window: {win}")
    paste = window_matches(win, paste_in, ("wm_class", "app_id"))
    ok = press_keys(out.get("paste_keys", "ctrl+shift+v"), out) if paste else type_text(text, out)
    mark(("pasted" if paste else "typed") + ("" if ok else " FAILED"))
    history.output(window=win, method="paste" if paste else "type", sent=bool(ok), chars=len(text))
    if not ok:
        notify("typing failed, text is on the clipboard", important=True)
        return
    if not out.get("press_enter", False):
        mark("enter off (press_enter=false)")
        history.output(enter="off")
        return
    if enter_only_in and not window_matches(win, enter_only_in, ("title", "wm_class", "app_id")):
        mark("enter skipped: window doesn't match enter_only_in")
        history.output(enter="skipped")
        notify("not sent: focused window isn't in enter_only_in", final=True)
        return
    if paste:
        # The terminal fetches the clipboard asynchronously; an immediate
        # Enter can land before the pasted text, and a long paste takes longer.
        delay_ms = out.get("paste_enter_delay_ms", 150) + len(text) * out.get("paste_enter_delay_per_char_ms", 0.1)
        mark(f"waiting {delay_ms:.0f} ms before Enter")
        history.output(enter_delay_ms=round(delay_ms))
        time.sleep(delay_ms / 1000)
    sent = press_keys("Enter", out)
    mark("enter sent" if sent else "enter FAILED")
    history.output(enter="sent" if sent else "failed")
    # Read after Enter so the check adds no delay before it.
    after = focused_window()
    mark(f"focused window after Enter: {after}")
    history.output(window_after=after)
    if not sent:
        notify("Enter not sent, text is in the window", important=True)
