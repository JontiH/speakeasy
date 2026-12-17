import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
import warnings
import wave
from pathlib import Path
from unittest import mock

import numpy as np

from speakeasy import cli, config, history
from speakeasy.worker import release_lock, take_lock

SAMPLE_RATE = 16000


def write_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(SAMPLE_RATE)
        fh.writeframes(samples.astype("<i2").tobytes())


def tone(seconds: float, amplitude: float) -> np.ndarray:
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (np.sin(2 * np.pi * 220 * t) * amplitude * 32767).astype(np.int16)


def read_records(folder: str) -> list[dict]:
    files = sorted(Path(folder).glob("*.jsonl"))
    return [json.loads(line) for f in files for line in f.read_text(encoding="utf-8").splitlines()]


def run_writer_inline(cfg: dict) -> None:
    """Stand-in for starting the detached process: do its work right here."""
    history.drain(history.spool_dir(cfg))


class WithHistoryDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cfg = {"engine": "parakeet", "parakeet": {"model": "m", "quantization": "int8", "stream": True},
                    "output": {"mode": "type_text", "press_enter": True},
                    "history": {"enabled": True, "dir": self.dir.name}}
        self.addCleanup(config.capture_marks, None)

    def records(self) -> list[dict]:
        return read_records(self.dir.name)

    def inline_writer(self):
        patcher = mock.patch.object(history, "_spawn_writer", run_writer_inline)
        patcher.start()
        self.addCleanup(patcher.stop)


class HistoryTest(WithHistoryDir):
    def setUp(self):
        super().setUp()
        self.inline_writer()

    def test_disabled_writes_nothing(self):
        cfg = {**self.cfg, "history": {"enabled": False, "dir": self.dir.name}}
        history.begin(cfg)
        history.note(text="hello")
        history.finish(cfg, "ok")
        self.assertEqual(list(Path(self.dir.name).iterdir()), [])

    def test_record_has_text_events_and_flags(self):
        history.begin(self.cfg)
        history.stamp("stopped")
        config.mark("ydotool timed out after 3.0s")
        history.stamp("transcribed")
        history.note(text="Open code", raw="open code um")
        history.note_transcription({"raw": "open code um", "path": "streamed"})
        history.output(window={"title": "OC | x"}, method="paste", sent=True)
        history.stamp("emitted")
        history.finish(self.cfg, "ok")
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["text"], rec["raw"]), ("ok", "Open code", "open code um"))
        self.assertEqual(rec["transcription"]["path"], "streamed")
        self.assertEqual(rec["output"]["method"], "paste")
        self.assertEqual(rec["flags"], ["ydotool_timeout"])
        self.assertTrue(any("ydotool timed out" in e for e in rec["events"]))
        self.assertEqual(rec["settings"]["model"], "m")
        self.assertIsNotNone(rec["timing"]["wait_s"])
        self.assertIn("host", rec["system"])
        self.assertIsNotNone(rec["queue_ms"])

    def test_window_titles_do_not_raise_flags(self):
        history.begin(self.cfg)
        config.mark("focused window: {'title': 'OC | Fix FAILED deploys'}")
        history.finish(self.cfg, "ok")
        (rec,) = self.records()
        self.assertEqual(rec["flags"], [])

    def test_marks_after_finish_are_not_captured(self):
        history.begin(self.cfg)
        history.finish(self.cfg, "ok")
        config.mark("later")
        (rec,) = self.records()
        self.assertFalse(any("later" in e for e in rec["events"]))

    def test_appends_to_one_file_per_month_and_empties_the_spool(self):
        for _ in range(3):
            history.begin(self.cfg)
            history.finish(self.cfg, "ok")
        self.assertEqual(len(list(Path(self.dir.name).glob("*.jsonl"))), 1)
        self.assertEqual(len(self.records()), 3)
        self.assertEqual(list(history.spool_dir(self.cfg).glob("*")), [history.spool_dir(self.cfg) / ".lock"])

    @unittest.skipIf(config.WINDOWS, "POSIX permissions")
    def test_everything_is_private(self):
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(1, 0.3))
        cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": True}}
        history.begin(cfg)
        history.note(wav=str(wav))
        history.finish(cfg, "ok")
        (rec,) = self.records()
        base = Path(self.dir.name)
        modes = {str(p.relative_to(base)): stat.S_IMODE(p.stat().st_mode)
                 for p in (base, base / ".spool", base / "audio", base / rec["audio"]["file"],
                           next(base.glob("*.jsonl")))}
        self.assertEqual(set(modes.values()), {0o700, 0o600}, modes)
        self.assertEqual(modes[rec["audio"]["file"]], 0o600)
        self.assertEqual(modes["."], 0o700)

    def test_unwritable_directory_does_not_raise(self):
        blocker = Path(self.dir.name) / "file"
        blocker.write_text("x")
        cfg = {**self.cfg, "history": {"enabled": True, "dir": str(blocker / "sub")}}
        history.begin(cfg)
        history.note(text="hello")
        history.finish(cfg, "ok")  # must not raise

    def test_audio_stats(self):
        path = Path(self.dir.name) / "a.wav"
        write_wav(path, np.concatenate([tone(1, 0.5), np.zeros(SAMPLE_RATE, dtype=np.int16)]))
        stats = history.audio_stats(path)
        self.assertEqual(stats["seconds"], 2.0)
        self.assertAlmostEqual(stats["peak_db"], -6.0, delta=0.2)
        self.assertEqual(stats["active_pct"], 50)
        self.assertEqual(stats["clipped_pct"], 0)

    def test_audio_stats_of_silence_and_garbage(self):
        path = Path(self.dir.name) / "a.wav"
        write_wav(path, np.zeros(SAMPLE_RATE, dtype=np.int16))
        self.assertEqual(history.audio_stats(path)["active_pct"], 0)
        path.write_bytes(b"not a wav")
        self.assertIsNone(history.audio_stats(path))

    def test_audio_is_kept_only_when_asked(self):
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(1, 0.3))
        for keep in (False, True):
            cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": keep}}
            history.begin(cfg)
            history.note(wav=str(wav))
            history.finish(cfg, "ok")
        first, second = self.records()
        self.assertNotIn("file", first["audio"])
        self.assertTrue((Path(self.dir.name) / second["audio"]["file"]).exists())


class SpoolTest(WithHistoryDir):
    """The queue between the hotkey process and the writer."""

    def queue(self, text="hi", wav: Path | None = None, cfg: dict | None = None):
        cfg = cfg or self.cfg
        history.begin(cfg)
        history.note(text=text, wav=str(wav) if wav else None)
        history.finish(cfg, "ok")

    def test_the_writer_never_reads_last_wav(self):
        # The next dictation replaces last.wav, and on Windows that fails while
        # another process has it open. The writer works from its own copy.
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(1, 0.3))
        with mock.patch.object(history, "_spawn_writer"):
            self.queue(wav=wav)
        write_wav(wav, tone(3, 0.3))  # the next dictation
        opened = []
        real_open = wave.open
        with mock.patch.object(history.wave, "open", lambda f, *a: opened.append(Path(f)) or real_open(f, *a)):
            history.drain(history.spool_dir(self.cfg))
        (rec,) = self.records()
        self.assertEqual(rec["audio"]["seconds"], 1.0)
        self.assertNotIn(wav, opened)
        self.assertEqual(list(history.spool_dir(self.cfg).glob("*.wav")), [])

    def test_kept_audio_is_moved_out_of_the_spool(self):
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(1, 0.3))
        cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": True}}
        with mock.patch.object(history, "_spawn_writer"):
            self.queue(wav=wav, cfg=cfg)
        history.drain(history.spool_dir(cfg))
        (rec,) = self.records()
        self.assertTrue((Path(self.dir.name) / rec["audio"]["file"]).exists())
        self.assertEqual(list(history.spool_dir(cfg).glob("*.wav")), [])
        self.assertTrue(wav.exists())  # last.wav itself is left alone

    def test_a_writer_that_never_started_loses_nothing(self):
        with mock.patch.object(history.subprocess, "Popen", side_effect=OSError("no fork")):
            self.queue("first")  # must not raise
        self.assertEqual(self.records(), [])
        self.assertEqual(len(list(history.spool_dir(self.cfg).glob("*.json"))), 1)
        with mock.patch.object(history, "_spawn_writer", run_writer_inline):
            self.queue("second")
        self.assertEqual([r["text"] for r in self.records()], ["first", "second"])

    def test_a_broken_entry_is_set_aside_and_the_rest_still_written(self):
        with mock.patch.object(history, "_spawn_writer"):
            self.queue("good 1")
            (history.spool_dir(self.cfg) / "00000000-000000-bad.json").write_text("{not json")
            self.queue("good 2")
        history.drain(history.spool_dir(self.cfg))
        self.assertEqual([r["text"] for r in self.records()], ["good 1", "good 2"])
        self.assertEqual(len(list(history.spool_dir(self.cfg).glob("*.failed"))), 1)
        self.assertEqual(list(history.spool_dir(self.cfg).glob("*.json")), [])

    def test_only_one_writer_at_a_time(self):
        with mock.patch.object(history, "_spawn_writer"):
            self.queue("waiting")
        spool = history.spool_dir(self.cfg)
        lock = take_lock(spool / ".lock")
        try:
            history.drain(spool)  # a writer already holds the lock, so this one leaves it be
        finally:
            release_lock(lock)
        self.assertEqual(self.records(), [])
        history.drain(spool)
        self.assertEqual([r["text"] for r in self.records()], ["waiting"])

    def test_the_record_lands_in_the_month_it_was_made(self):
        with mock.patch.object(history, "_spawn_writer"):
            self.queue("old")
        spool = history.spool_dir(self.cfg)
        (entry,) = spool.glob("*.json")
        payload = json.loads(entry.read_text())
        payload["finished"] = time.mktime((2026, 11, 30, 23, 59, 0, 0, 0, -1))
        entry.write_text(json.dumps(payload))
        history.drain(spool)
        self.assertEqual([p.name for p in Path(self.dir.name).glob("*.jsonl")], ["2026-11.jsonl"])


class Overhead(WithHistoryDir):
    """Logging must never make a dictation slower or fail."""

    SLOW_STEPS = ("audio_stats", "system_state", "_git_commit", "_audio", "_append", "_finalize")

    def test_finish_runs_none_of_the_slow_steps_in_the_dictation_process(self):
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(1, 0.2))
        calls = []
        patchers = [mock.patch.object(history, name, side_effect=lambda *a, _n=name, **k: calls.append(_n))
                    for name in self.SLOW_STEPS]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(history.subprocess, "Popen") as popen:
            cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": True}}
            history.begin(cfg)
            history.note(wav=str(wav), text="hi")
            history.finish(cfg, "ok")
        self.assertEqual(calls, [])
        popen.assert_called_once()
        self.assertEqual(len(list(history.spool_dir(cfg).glob("*.json"))), 1)
        self.assertEqual(len(list(history.spool_dir(cfg).glob("*.wav"))), 1)

    def test_the_writer_is_a_detached_process_with_no_pipes(self):
        with mock.patch.object(history.subprocess, "Popen") as popen:
            history.begin(self.cfg)
            history.finish(self.cfg, "ok")
        (cmd,), kwargs = popen.call_args
        self.assertEqual(cmd[-2:], ["--log-history", str(history.spool_dir(self.cfg))])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(kwargs[stream], subprocess.DEVNULL)
        if not config.WINDOWS:
            self.assertTrue(kwargs["start_new_session"])

    def test_every_failure_while_queueing_is_swallowed(self):
        for name, error in (("_payload", RuntimeError("boom")), ("_spawn_writer", OSError("no fork")),
                            ("_private_dir", PermissionError("read-only"))):
            with self.subTest(step=name), mock.patch.object(history, name, side_effect=error):
                history.begin(self.cfg)
                history.finish(self.cfg, "ok")  # must not raise

    def test_the_note_helpers_swallow_errors(self):
        history.begin(self.cfg)
        history.note_call("x", lambda: 1 / 0)
        history.note_transcription(None)  # not a dict
        with mock.patch.object(history, "_spawn_writer"):
            history.finish(self.cfg, "ok")

    def test_off_costs_nothing_and_touches_no_files_or_processes(self):
        off = {"history": {"enabled": False, "dir": self.dir.name}}
        began = time.perf_counter()
        with mock.patch.object(history.subprocess, "Popen") as popen:
            for _ in range(2000):
                history.begin(off)
                history.note(text="x")
                history.note_call("y", lambda: 1)
                history.note_transcription({"raw": "x"})
                history.stamp("stopped")
                history.output(method="paste")
                history.finish(off, "ok")
        self.assertLess(time.perf_counter() - began, 0.5)  # about 2 microseconds a call in practice
        popen.assert_not_called()
        self.assertEqual(list(Path(self.dir.name).iterdir()), [])

    def test_on_costs_a_few_milliseconds_at_most_in_the_dictation_process(self):
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(2, 0.2))
        runs, spent = 40, 0.0
        with mock.patch.object(history.subprocess, "Popen"):
            for _ in range(runs):
                began = time.perf_counter()
                history.begin(self.cfg)
                history.stamp("stopped")
                history.note(text="some dictated text", raw="some dictated text", wav=str(wav))
                history.note_transcription({"raw": "x", "path": "streamed", "chunks": [{"audio_s": 3, "took_s": 0.1}]})
                history.output(window={"title": "t"}, method="paste", sent=True)
                history.stamp("emitted")
                history.finish(self.cfg, "ok")
                spent += time.perf_counter() - began
        self.assertLess(spent / runs, 0.005, f"{spent / runs * 1000:.2f} ms per dictation")

    @unittest.skipIf(config.WINDOWS, "starts a real process through the Linux launcher")
    def test_a_real_detached_writer_produces_the_record(self):
        wav = Path(self.dir.name) / "last.wav"
        write_wav(wav, tone(1, 0.3))
        cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": True}}
        history.begin(cfg)
        history.note(text="through a real process", raw="through a real process", wav=str(wav))
        began = time.perf_counter()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)  # the detached child is deliberately not waited for
            history.finish(cfg, "ok")
        returned_after = time.perf_counter() - began
        self.assertLess(returned_after, 0.25, "finish() waited for something")
        deadline = time.time() + 30
        while time.time() < deadline and not (self.records() if list(Path(self.dir.name).glob("*.jsonl")) else None):
            time.sleep(0.1)
        (rec,) = self.records()
        self.assertEqual(rec["text"], "through a real process")
        self.assertEqual(rec["audio"]["seconds"], 1.0)
        self.assertTrue((Path(self.dir.name) / rec["audio"]["file"]).exists())
        self.assertIn("commit", rec["settings"])
        self.assertEqual(list(history.spool_dir(cfg).glob("*.json")), [])


class WindowsPaths(WithHistoryDir):
    """The Windows branches, run on any OS with win32 faked."""

    def setUp(self):
        super().setUp()
        fake = mock.Mock(CREATE_NO_WINDOW=0x08000000, BELOW_NORMAL_PRIORITY_CLASS=0x4000)
        fake.detached_flags.return_value = 0x08000208
        for patcher in (mock.patch.object(config, "WINDOWS", True),
                        mock.patch.dict("sys.modules", {"speakeasy.win32": fake}),
                        mock.patch("speakeasy.win32", fake, create=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_writer_is_detached_hidden_and_below_normal_priority(self):
        with mock.patch.object(history.subprocess, "Popen") as popen, \
                mock.patch.object(config, "self_command", return_value=(["pythonw.exe", "-m", "speakeasy"], {})) as cmd:
            history.begin(self.cfg)
            history.finish(self.cfg, "ok")
        self.assertEqual(cmd.call_args.kwargs, {"console": False})  # pythonw, so no console window
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["creationflags"], 0x08000208 | 0x4000)
        self.assertNotIn("start_new_session", kwargs)

    def test_git_lookup_opens_no_console(self):
        with mock.patch.object(history.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout="abc123\n")
            self.assertEqual(history._git_commit(), "abc123")
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)

    def test_system_state_skips_the_linux_probes(self):
        with mock.patch.object(history, "_command") as command:
            state = history.system_state()
        command.assert_not_called()
        self.assertIn("host", state)

    def test_data_dir_is_localappdata(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\\Users\\x\\AppData\\Local"}, clear=False):
            env = {k: v for k, v in os.environ.items() if k != "XDG_DATA_HOME"}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(config._data_home(), Path(r"C:\\Users\\x\\AppData\\Local"))


class DictationFlowTest(WithHistoryDir):
    """stop_and_transcribe with the recorder, worker and typing faked."""

    def setUp(self):
        super().setUp()
        self.inline_writer()
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_wav(cli.WAV_FILE, tone(2, 0.2))
        self.cfg["output"] = {"mode": "type_text", "press_enter": False, "trailing_space": True}
        for target in (mock.patch.object(cli.recorder, "stop"),
                       mock.patch.object(cli.recorder, "ended_by_itself", return_value=False),
                       mock.patch.object(cli.notify_mod, "cue"),
                       mock.patch.object(cli, "notify")):
            target.start()
            self.addCleanup(target.stop)

    def test_successful_dictation(self):
        reply = {"text": "Opencode is great.", "raw": "open code is great um", "path": "streamed",
                 "chunks": [{"audio_s": 2.0, "took_s": 0.2, "tail": True}], "took_s": 0.3,
                 "worker": {"age_s": 5, "rss_mb": 1200}}

        def emit(cfg, text):
            config.mark("copied (exit 0)")
            history.output(method="paste", sent=True)

        with mock.patch.object(cli.worker, "transcribe_detail", return_value=reply), \
                mock.patch.object(cli.output, "emit", side_effect=emit):
            cli.stop_and_transcribe(self.cfg)
        (rec,) = self.records()
        self.assertEqual(rec["outcome"], "ok")
        self.assertEqual(rec["raw"], "open code is great um")
        self.assertEqual(rec["text"], "Opencode is great.")
        self.assertEqual(rec["transcription"]["path"], "streamed")
        self.assertEqual(rec["transcription"]["worker"]["rss_mb"], 1200)
        self.assertEqual(rec["audio"]["seconds"], 2.0)
        self.assertEqual(rec["output"], {"method": "paste", "sent": True})
        self.assertIs(rec["ended_by_itself"], False)
        self.assertIn("copied (exit 0)", " ".join(rec["events"]))

    def test_worker_missing_falls_back_and_is_flagged(self):
        with mock.patch.object(cli.worker, "transcribe_detail", return_value=None), \
                mock.patch.object(cli.engines, "transcribe_raw", return_value="hello there"), \
                mock.patch.object(cli.output, "emit"):
            cli.stop_and_transcribe(self.cfg)
        (rec,) = self.records()
        self.assertEqual(rec["transcription"]["path"], "in-process")
        self.assertEqual(rec["text"], "hello there")
        self.assertIn("worker_fallback", rec["flags"])

    def test_no_speech(self):
        reply = {"text": "  ", "raw": "um", "path": "streamed"}
        with mock.patch.object(cli.worker, "transcribe_detail", return_value=reply), \
                mock.patch.object(cli.output, "emit") as emit:
            cli.stop_and_transcribe(self.cfg)
        emit.assert_not_called()
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["raw"]), ("no_speech", "um"))

    def test_a_failed_send_is_still_recorded(self):
        reply = {"text": "hello", "raw": "hello", "path": "streamed"}

        def emit(cfg, text):
            config.mark("typed FAILED")
            history.output(method="type", sent=False)

        with mock.patch.object(cli.worker, "transcribe_detail", return_value=reply), \
                mock.patch.object(cli.output, "emit", side_effect=emit):
            cli.stop_and_transcribe(self.cfg)
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["output"]["sent"], rec["flags"]), ("ok", False, ["failed"]))

    def test_crash_is_recorded_still_raised_and_keeps_the_audio(self):
        cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": True}}
        with mock.patch.object(cli.worker, "transcribe_detail", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.stop_and_transcribe(cfg)
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["error"]), ("error", "RuntimeError: boom"))
        self.assertTrue((Path(self.dir.name) / rec["audio"]["file"]).exists())

    def test_history_off_leaves_the_flow_alone(self):
        cfg = {**self.cfg, "history": {"enabled": False, "dir": self.dir.name}}
        reply = {"text": "hi", "raw": "hi", "path": "streamed"}
        with mock.patch.object(cli.worker, "transcribe_detail", return_value=reply), \
                mock.patch.object(cli.output, "emit") as emit:
            cli.stop_and_transcribe(cfg)
        emit.assert_called_once()
        self.assertEqual(self.records(), [])


class FlowOrder(WithHistoryDir):
    """The text is delivered and announced before history does anything at all."""

    def setUp(self):
        super().setUp()
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_wav(cli.WAV_FILE, tone(2, 0.2))
        self.cfg["output"] = {"mode": "type_text", "press_enter": False, "trailing_space": True}
        self.order: list[str] = []

    def spy(self, target, name, label, result=None):
        def run(*args, **kwargs):
            self.order.append(label)
            return result

        patcher = mock.patch.object(target, name, run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def spy_flow(self, reply):
        self.spy(cli.recorder, "stop", "stop")
        self.spy(cli.notify_mod, "cue", "cue")
        self.spy(cli.recorder, "ended_by_itself", "ended_by_itself", False)
        self.spy(cli.worker, "transcribe_detail", "transcribe", reply)
        self.spy(cli.output, "emit", "emit")
        self.spy(cli, "notify", "notify")
        self.spy(history, "_spawn_writer", "history.spawn")
        for name in Overhead.SLOW_STEPS:
            self.spy(history, name, f"history.{name}", {})

    def test_text_is_delivered_and_announced_before_history_does_anything(self):
        self.spy_flow({"text": "hi there", "raw": "hi there", "path": "streamed"})
        cli.stop_and_transcribe(self.cfg)
        self.assertLess(self.order.index("emit"), self.order.index("history.spawn"))
        last_notify = len(self.order) - 1 - self.order[::-1].index("notify")
        self.assertLess(last_notify, self.order.index("history.spawn"))
        self.assertEqual(self.order[-1], "history.spawn")  # and it is the very last thing
        self.assertEqual([s for s in self.order if s.startswith("history.") and s != "history.spawn"], [])

    def test_cancel_is_announced_before_history_does_anything(self):
        self.spy(cli.recorder, "cancel", "cancel", True)
        self.spy(cli, "notify", "notify")
        self.spy(history, "_spawn_writer", "history.spawn")
        cli.cancel(self.cfg)
        self.assertEqual(self.order, ["cancel", "notify", "history.spawn"])

    def test_history_disabled_runs_the_flow_with_no_history_calls(self):
        cfg = {**self.cfg, "history": {"enabled": False}}
        self.spy_flow({"text": "hi", "raw": "hi", "path": "streamed"})
        cli.stop_and_transcribe(cfg)
        self.assertFalse([step for step in self.order if step.startswith("history.")])
        self.assertNotIn("ended_by_itself", self.order)  # not even the extra recorder check


if __name__ == "__main__":
    unittest.main()
