import json
import stat
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

from speakeasy import cli, config, history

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


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cfg = {"engine": "parakeet", "parakeet": {"model": "m", "quantization": "int8", "stream": True},
                    "output": {"mode": "type_text", "press_enter": True},
                    "history": {"enabled": True, "dir": self.dir.name}}
        self.addCleanup(config.capture_marks, None)

    def lines(self) -> list[dict]:
        return read_records(self.dir.name)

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
        history.note(text="Open code", raw="open code um", transcription={"path": "streamed"})
        history.output(window={"title": "OC | x"}, method="paste", sent=True)
        history.stamp("emitted")
        history.finish(self.cfg, "ok")
        (rec,) = self.lines()
        self.assertEqual((rec["outcome"], rec["text"], rec["raw"]), ("ok", "Open code", "open code um"))
        self.assertEqual(rec["output"]["method"], "paste")
        self.assertEqual(rec["flags"], ["ydotool_timeout"])
        self.assertTrue(any("ydotool timed out" in e for e in rec["events"]))
        self.assertEqual(rec["settings"]["model"], "m")
        self.assertIsNotNone(rec["timing"]["wait_s"])
        self.assertIn("host", rec["system"])

    def test_window_titles_do_not_raise_flags(self):
        history.begin(self.cfg)
        config.mark("focused window: {'title': 'OC | Fix FAILED deploys'}")
        history.finish(self.cfg, "ok")
        (rec,) = self.lines()
        self.assertEqual(rec["flags"], [])

    def test_marks_after_finish_are_not_captured(self):
        history.begin(self.cfg)
        history.finish(self.cfg, "ok")
        config.mark("later")
        (rec,) = self.lines()
        self.assertFalse(any("later" in e for e in rec["events"]))

    def test_appends_to_one_file_per_month(self):
        for _ in range(3):
            history.begin(self.cfg)
            history.finish(self.cfg, "ok")
        self.assertEqual(len(list(Path(self.dir.name).glob("*.jsonl"))), 1)
        self.assertEqual(len(self.lines()), 3)

    @unittest.skipIf(config.WINDOWS, "POSIX permissions")
    def test_files_are_private(self):
        history.begin(self.cfg)
        history.finish(self.cfg, "ok")
        (path,) = Path(self.dir.name).glob("*.jsonl")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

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
        first, second = self.lines()
        self.assertNotIn("file", first["audio"])
        self.assertTrue((Path(self.dir.name) / second["audio"]["file"]).exists())


class DictationFlowTest(unittest.TestCase):
    """stop_and_transcribe with the recorder, worker and typing faked."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_wav(cli.WAV_FILE, tone(2, 0.2))
        self.cfg = {"engine": "parakeet", "parakeet": {"model": "m"},
                    "output": {"mode": "type_text", "press_enter": False, "trailing_space": True},
                    "history": {"enabled": True, "dir": self.dir.name}}
        for target in (mock.patch.object(cli.recorder, "stop"),
                       mock.patch.object(cli.recorder, "ended_by_itself", return_value=False),
                       mock.patch.object(cli.notify_mod, "cue"),
                       mock.patch.object(cli, "notify")):
            target.start()
            self.addCleanup(target.stop)
        self.addCleanup(config.capture_marks, None)

    def records(self) -> list[dict]:
        return read_records(self.dir.name)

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

    def test_crash_is_recorded_and_still_raised(self):
        with mock.patch.object(cli.worker, "transcribe_detail", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.stop_and_transcribe(self.cfg)
        (rec,) = self.records()
        self.assertEqual(rec["outcome"], "error")
        self.assertEqual(rec["error"], "RuntimeError: boom")

    def test_crash_keeps_the_audio(self):
        cfg = {**self.cfg, "history": {**self.cfg["history"], "audio": True}}
        with mock.patch.object(cli.worker, "transcribe_detail", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.stop_and_transcribe(cfg)
        (rec,) = self.records()
        self.assertTrue((Path(self.dir.name) / rec["audio"]["file"]).exists())

    def test_history_off_leaves_the_flow_alone(self):
        cfg = {**self.cfg, "history": {"enabled": False, "dir": self.dir.name}}
        reply = {"text": "hi", "raw": "hi", "path": "streamed"}
        with mock.patch.object(cli.worker, "transcribe_detail", return_value=reply), \
                mock.patch.object(cli.output, "emit") as emit:
            cli.stop_and_transcribe(cfg)
        emit.assert_called_once()
        self.assertEqual(self.records(), [])


if __name__ == "__main__":
    unittest.main()
