import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from speakeasy import config, history, output


def completed(code=0):
    return subprocess.CompletedProcess([], code)


def timed_out(*args, **kwargs):
    raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])


def fake_run(ydotool_results, restart_code=0):
    """subprocess.run stand-in: ydotool calls pop from the list, systemctl succeeds."""
    calls = []
    results = list(ydotool_results)

    def run(cmd, **kwargs):
        if cmd[0] == "systemctl":
            action = cmd[2] if cmd[2] != "kill" else f"kill {cmd[4]}"
            calls.append(f"systemctl {action}")
            return completed(restart_code if action == "restart" else 0)
        calls.append(cmd[0])
        result = results.pop(0)
        return result(cmd, **kwargs) if callable(result) else result

    return run, calls


class LinuxPaths(unittest.TestCase):
    """Runs the Linux code paths on any OS, so the tests never type for real on Windows."""

    def setUp(self):
        patcher = mock.patch.object(output, "WINDOWS", False)
        patcher.start()
        self.addCleanup(patcher.stop)


_patches = []


def setUpModule():
    # Keep tests off the real ydotoold device and out of the post-restart wait.
    for p in (mock.patch.object(output, "ydotoold_device", return_value=None),
              mock.patch.object(output, "_wait_for_ydotoold")):
        p.start()
        _patches.append(p)


def tearDownModule():
    for p in _patches:
        p.stop()


class FakeWatch:
    """KeyWatch stand-in. Each attempt pops what saw_events returns: a bool
    for every check, or a tuple for the in-window check then the frozen one."""

    def __init__(self, seen):
        self.seen = list(seen)
        self.waits = []

    def open(self, out):
        if not out.get("check_keys_sent", True):
            return None
        seen = self.seen.pop(0)
        results = list(seen) if isinstance(seen, tuple) else [seen, seen]
        watch = mock.Mock()
        watch.saw_events.side_effect = lambda wait_s: results.pop(0)
        return watch


class KeyCheck(LinuxPaths):
    STOP = "systemctl kill STOP"

    def call(self, fn, ydotool_results, seen, out=None, text="ctrl+shift+v", restart_code=0):
        run, calls = fake_run(ydotool_results, restart_code)
        marks = []
        with mock.patch.object(output.subprocess, "run", run), \
                mock.patch.object(output.KeyWatch, "open", FakeWatch(seen).open), \
                mock.patch.object(output, "_wait_for_ydotoold", lambda: calls.append("wait")), \
                mock.patch.object(output, "mark", marks.append):
            return fn(text, out or {}), calls, marks

    def test_keys_seen_is_success(self):
        ok, calls, _ = self.call(output.press_keys, [completed()], [True])
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool"])

    def test_silent_paste_freezes_restarts_waits_and_retries(self):
        ok, calls, marks = self.call(output.press_keys, [completed(), completed()], [False, True])
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool", self.STOP, "systemctl restart", "wait", "ydotool"])
        self.assertIn("ydotoold emitted no keys", marks)

    def test_late_events_are_not_pasted_twice(self):
        ok, calls, marks = self.call(output.press_keys, [completed()], [(False, True)])
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool", self.STOP, "systemctl kill CONT"])
        self.assertIn("ydotoold emitted late", marks)

    def test_silent_typing_is_retried_since_nothing_was_typed(self):
        ok, calls, _ = self.call(output.type_text, [completed(), completed()], [False, True], text="hi")
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool", self.STOP, "systemctl restart", "wait", "ydotool"])

    def test_silent_retry_fails_without_another_restart(self):
        ok, calls, _ = self.call(output.press_keys, [completed(), completed()], [False, False])
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool", self.STOP, "systemctl restart", "wait", "ydotool"])

    def test_typing_timeout_after_some_keys_is_not_retried(self):
        ok, calls, _ = self.call(output.type_text, [timed_out], [True], text="hi")
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool", "systemctl restart"])

    def test_combo_timeout_after_keys_went_out_is_not_repeated(self):
        ok, calls, _ = self.call(output.press_keys, [timed_out], [True])
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool", "systemctl restart"])

    def test_typing_timeout_with_no_keys_is_retried(self):
        ok, calls, _ = self.call(output.type_text, [timed_out, completed()], [False, True], text="hi")
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool", self.STOP, "systemctl restart", "wait", "ydotool"])

    def test_failed_restart_resumes_the_frozen_daemon(self):
        ok, calls, _ = self.call(output.press_keys, [completed()], [False], restart_code=1)
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool", self.STOP, "systemctl restart", "systemctl kill CONT"])

    def test_nonzero_exit_does_not_restart(self):
        ok, calls, _ = self.call(output.press_keys, [completed(1)], [True])
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool"])

    def test_silent_paste_without_restart_fails_and_never_freezes(self):
        ok, calls, _ = self.call(output.press_keys, [completed()], [False], {"restart_ydotoold": False})
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool"])

    def test_check_can_be_turned_off(self):
        ok, calls, _ = self.call(output.press_keys, [completed()], [], {"check_keys_sent": False})
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool"])


@unittest.skipIf(os.name == "nt", "evdev is Linux only")
class WatchOpen(LinuxPaths):
    def test_unreadable_device_is_skipped(self):
        marks = []
        with mock.patch.object(output, "ydotoold_device", return_value=Path("/dev/input/event8")), \
                mock.patch.object(output.os, "open", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch.object(output, "mark", marks.append):
            self.assertIsNone(output.KeyWatch.open({}))
        self.assertEqual(marks, ["can't watch /dev/input/event8: Permission denied"])

    def test_vanished_device_counts_as_sent(self):
        r, w = os.pipe()
        os.write(w, b"x")
        watch = output.KeyWatch(r)
        try:
            with mock.patch.object(output.os, "read", side_effect=OSError(19, "No such device")):
                self.assertTrue(watch.saw_events(0))
        finally:
            watch.close()
            os.close(w)


class DeviceLookup(LinuxPaths):
    DEVICES = (
        'I: Bus=0011\nN: Name="AT Translated Set 2 keyboard"\nH: Handlers=sysrq kbd event3 leds\n\n'
        'I: Bus=0003\nN: Name="ydotoold virtual device"\nH: Handlers=sysrq rfkill kbd mouse3 event8 \n\n'
    )

    def lookup(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "devices"
            path.write_text(text)
            with mock.patch.object(output, "INPUT_DEVICES", path):
                # setUpModule stubs the lookup; call the real one.
                return _real_ydotoold_device()

    def test_finds_event_node(self):
        self.assertEqual(self.lookup(self.DEVICES), Path("/dev/input/event8"))

    def test_missing_device(self):
        self.assertIsNone(self.lookup(self.DEVICES.split("\n\n")[0]))

    def test_newest_of_several_daemons_wins(self):
        newer = 'N: Name="ydotoold virtual device"\nH: Handlers=kbd event21\n\n'
        self.assertEqual(self.lookup(self.DEVICES + newer), Path("/dev/input/event21"))

    def test_match_without_event_handler(self):
        self.assertIsNone(self.lookup('N: Name="ydotoold virtual device"\nH: Handlers=kbd mouse3\n'))

    def test_undecodable_name_does_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "devices"
            path.write_bytes(b'N: Name="\xff\xfe"\n\n' + self.DEVICES.encode())
            with mock.patch.object(output, "INPUT_DEVICES", path):
                self.assertEqual(_real_ydotoold_device(), Path("/dev/input/event8"))


@unittest.skipIf(os.name == "nt", "select() needs sockets on Windows")
class RealWatch(LinuxPaths):
    def test_reads_events_from_the_device(self):
        r, w = os.pipe()
        watch = output.KeyWatch(r)
        try:
            self.assertFalse(watch.saw_events(0.01))
            os.write(w, b"\0" * 24)
            self.assertTrue(watch.saw_events(0.01))
        finally:
            watch.close()
            os.close(w)


_real_ydotoold_device = output.ydotoold_device


class YdotoolTimeout(LinuxPaths):
    def press(self, results, out=None):
        run, calls = fake_run(results)
        with mock.patch.object(output.subprocess, "run", run):
            return output.press_keys("ctrl+shift+v", out or {}), calls

    def test_success_does_not_restart(self):
        ok, calls = self.press([completed()])
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool"])

    def test_timeout_restarts_and_retries_keys(self):
        ok, calls = self.press([timed_out, completed()])
        self.assertTrue(ok)
        self.assertEqual(calls, ["ydotool", "systemctl restart", "ydotool"])

    def test_retry_that_also_times_out_fails(self):
        ok, calls = self.press([timed_out, timed_out])
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool", "systemctl restart", "ydotool"])

    def test_restart_can_be_turned_off(self):
        ok, calls = self.press([timed_out], {"restart_ydotoold": False})
        self.assertFalse(ok)
        self.assertEqual(calls, ["ydotool"])

    def test_typing_restarts_but_is_not_retried(self):
        run, calls = fake_run([timed_out])
        with mock.patch.object(output.subprocess, "run", run):
            self.assertFalse(output.type_text("hello", {}))
        self.assertEqual(calls, ["ydotool", "systemctl restart"])

    def test_typing_timeout_grows_with_text(self):
        seen = []

        def run(cmd, **kwargs):
            seen.append(kwargs["timeout"])
            return completed()

        with mock.patch.object(output.subprocess, "run", run):
            output.type_text("x" * 1000, {"ydotool_timeout_s": 3, "key_delay_ms": 4})
        self.assertEqual(seen, [7])


class StaleDaemon(LinuxPaths):
    def refresh(self, age_h, out=None):
        with tempfile.TemporaryDirectory() as d:
            sock = Path(d) / "sock"
            sock.touch()
            then = time.time() - age_h * 3600
            os.utime(sock, (then, then))
            run, calls = fake_run([])
            with mock.patch.object(output.subprocess, "run", run), \
                    mock.patch.object(output, "YDOTOOL_SOCKET", sock), \
                    mock.patch.object(output, "mark"):
                output._refresh_stale_ydotoold(out or {})
        return calls

    def test_old_daemon_is_restarted(self):
        self.assertEqual(self.refresh(13), ["systemctl restart"])

    def test_young_daemon_is_left_alone(self):
        self.assertEqual(self.refresh(1), [])

    def test_limit_can_be_turned_off(self):
        self.assertEqual(self.refresh(100, {"ydotoold_max_age_h": 0}), [])

    def test_no_restart_when_restarts_are_off(self):
        self.assertEqual(self.refresh(100, {"restart_ydotoold": False}), [])

    def test_missing_socket_is_ignored(self):
        run, calls = fake_run([])
        with mock.patch.object(output.subprocess, "run", run), \
                mock.patch.object(output, "YDOTOOL_SOCKET", Path("/nonexistent/socket")):
            output._refresh_stale_ydotoold({})
        self.assertEqual(calls, [])


class EmitLog(LinuxPaths):
    OUT = {"mode": "type_text", "press_enter": True, "enter_only_in": ["oc | "],
           "paste_in": ["gnome-terminal"], "paste_enter_delay_ms": 0,
           "paste_enter_delay_per_char_ms": 0}
    TERMINAL = {"wm_class": "gnome-terminal-server", "title": "OC | x", "app_id": "org.gnome.Terminal.desktop"}

    def emit(self, windows, out=None, text="hi"):
        marks = []
        run, _ = fake_run([completed()] * 3)  # wl-copy, then each ydotool call
        with mock.patch.object(output.subprocess, "run", run), \
                mock.patch.object(output, "focused_window", side_effect=windows), \
                mock.patch.object(output, "mark", marks.append), \
                mock.patch.object(output, "notify"), \
                mock.patch.object(output, "YDOTOOL_SOCKET", Path("/nonexistent/socket")), \
                mock.patch.object(output.time, "sleep"):
            output.emit({"output": out or self.OUT}, text)
        return marks

    CLIPBOARD = {"wm_class": "", "title": "wl-clipboard", "app_id": "window:1"}

    def test_logs_enter_and_window_after(self):
        marks = self.emit([self.TERMINAL, self.TERMINAL])
        self.assertEqual([m for m in marks if not m.startswith("focused")],
                         ["copied (exit 0)", "pasted", "waiting 0 ms before Enter", "enter sent"])
        self.assertTrue(marks[-1].startswith("focused window after Enter"))

    def history_output(self, windows, out=None):
        history.begin({"history": {"enabled": True}})
        self.addCleanup(config.capture_marks, None)
        self.emit(windows, out)
        recorded, history._run = history._run["output"], None
        return recorded

    def test_history_gets_how_the_text_was_sent(self):
        recorded = self.history_output([self.TERMINAL, self.TERMINAL])
        self.assertEqual((recorded["method"], recorded["sent"], recorded["enter"]), ("paste", True, "sent"))
        self.assertEqual(recorded["window"], self.TERMINAL)
        self.assertEqual(recorded["window_after"], self.TERMINAL)
        self.assertEqual(recorded["copy_exit"], 0)

    def test_history_gets_why_enter_was_skipped(self):
        bash = {"wm_class": "gnome-terminal-server", "title": "bash", "app_id": ""}
        recorded = self.history_output([bash])
        self.assertEqual((recorded["method"], recorded["enter"]), ("paste", "skipped"))

    def test_enter_waits_longer_after_a_long_paste(self):
        out = {**self.OUT, "paste_enter_delay_ms": 150, "paste_enter_delay_per_char_ms": 0.1}
        marks = self.emit([self.TERMINAL, self.TERMINAL], out, "x" * 2000)
        self.assertIn("waiting 350 ms before Enter", marks)

    def test_logs_why_enter_was_skipped(self):
        bash = {"wm_class": "gnome-terminal-server", "title": "bash", "app_id": ""}
        marks = self.emit([bash])
        self.assertIn("pasted", marks)
        self.assertIn("enter skipped: window doesn't match enter_only_in", marks)

    def test_rereads_window_while_wl_clipboard_has_focus(self):
        marks = self.emit([self.CLIPBOARD, self.CLIPBOARD, self.TERMINAL, self.TERMINAL])
        retries = [m for m in marks if m.startswith("focus still on wl-clipboard")]
        self.assertEqual(len(retries), 2)
        self.assertIn(f"focused window: {self.TERMINAL}", marks)
        self.assertIn("pasted", marks)
        self.assertIn("enter sent", marks)

    def test_stale_daemon_is_restarted_after_the_text_is_sent(self):
        events = []
        with mock.patch.object(output, "_refresh_stale_ydotoold", lambda out: events.append("refresh")):
            marks = []
            run, _ = fake_run([completed()] * 3)
            with mock.patch.object(output.subprocess, "run", run), \
                    mock.patch.object(output, "focused_window", side_effect=[self.TERMINAL] * 2), \
                    mock.patch.object(output, "mark", lambda m: events.append(m)), \
                    mock.patch.object(output, "notify"), \
                    mock.patch.object(output.time, "sleep"):
                output.emit({"output": self.OUT}, "hi")
        self.assertEqual(events[-1], "refresh")
        self.assertLess(events.index("enter sent"), events.index("refresh"))

    def test_wl_clipboard_retries_are_bounded(self):
        windows = [self.CLIPBOARD] * (output.WL_CLIPBOARD_RETRIES + 1)
        marks = self.emit(windows)
        retries = [m for m in marks if m.startswith("focus still on wl-clipboard")]
        self.assertEqual(len(retries), output.WL_CLIPBOARD_RETRIES)
        self.assertIn("typed", marks)
        self.assertIn("enter skipped: window doesn't match enter_only_in", marks)


class WindowsEmit(unittest.TestCase):
    """The Windows path with the Win32 calls faked, so it runs on any OS."""

    OUT = {"mode": "type_text", "press_enter": True, "enter_only_in": ["oc | "],
           "paste_in": ["windowsterminal.exe", "consolewindowclass"], "paste_keys": "ctrl+v",
           "paste_enter_delay_ms": 0, "paste_enter_delay_per_char_ms": 0}
    TERMINAL = {"wm_class": "CASCADIA_HOSTING_WINDOW_CLASS", "title": "OC | x", "app_id": "windowsterminal.exe"}
    NOTEPAD = {"wm_class": "Notepad", "title": "Untitled - Notepad", "app_id": "notepad.exe"}

    def emit(self, window, out=None, text="hi"):
        fake = mock.Mock()
        fake.set_clipboard.return_value = True
        fake.wait_modifiers_released.return_value = True
        fake.type_unicode.return_value = True
        fake.send_keys.return_value = True
        fake.foreground_window.return_value = window
        marks = []
        with mock.patch.object(output, "WINDOWS", True), \
                mock.patch.object(output, "win32", fake, create=True), \
                mock.patch.object(output.subprocess, "run", side_effect=AssertionError("no subprocess on Windows")), \
                mock.patch.object(output, "mark", marks.append), \
                mock.patch.object(output, "notify"), \
                mock.patch.object(output.time, "sleep"):
            output.emit({"output": out or self.OUT}, text)
        return fake, marks

    def test_terminal_pastes_and_sends(self):
        fake, marks = self.emit(self.TERMINAL)
        fake.set_clipboard.assert_called_once_with("hi")
        fake.wait_modifiers_released.assert_called_once()
        self.assertEqual([c.args[0] for c in fake.send_keys.call_args_list], ["ctrl+v", "Enter"])
        fake.type_unicode.assert_not_called()
        self.assertIn("pasted", marks)
        self.assertIn("enter sent", marks)

    def test_other_apps_are_typed_without_enter(self):
        fake, marks = self.emit(self.NOTEPAD)
        fake.type_unicode.assert_called_once_with("hi", 4)
        fake.send_keys.assert_not_called()
        self.assertIn("typed", marks)
        self.assertIn("enter skipped: window doesn't match enter_only_in", marks)

    def test_clipboard_mode_only_copies(self):
        fake, marks = self.emit(self.TERMINAL, {"mode": "clipboard"})
        fake.set_clipboard.assert_called_once_with("hi")
        fake.send_keys.assert_not_called()
        fake.type_unicode.assert_not_called()
        self.assertEqual(marks, ["copied (exit 0)"])


if __name__ == "__main__":
    unittest.main()
