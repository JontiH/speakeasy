import tempfile
import unittest
from pathlib import Path
from unittest import mock

from speakeasy import recorder


class EndedByItself(unittest.TestCase):
    def check(self, size, pid):
        with tempfile.TemporaryDirectory() as d:
            wav = Path(d) / "record.wav"
            if size is not None:
                wav.write_bytes(b"x" * size)
            with mock.patch.object(recorder, "WAV_FILE", wav), \
                    mock.patch.object(recorder, "recording_pid", return_value=pid):
                return recorder.ended_by_itself()

    def test_file_with_no_ffmpeg_is_unprocessed_audio(self):
        self.assertTrue(self.check(5000, None))

    def test_live_ffmpeg_is_a_normal_recording(self):
        self.assertFalse(self.check(5000, 123))

    def test_no_file(self):
        self.assertFalse(self.check(None, None))

    def test_tiny_file_is_a_failed_start(self):
        self.assertFalse(self.check(100, None))


if __name__ == "__main__":
    unittest.main()


class RecordingPid(unittest.TestCase):
    """The worker reads record.pid to know a recording is live, so it can stream it."""

    def read(self, content, alive=True):
        with tempfile.TemporaryDirectory() as d:
            pid_file = Path(d) / "record.pid"
            pid_file.write_text(content)
            seen = []
            with mock.patch.object(recorder, "PID_FILE", pid_file), \
                    mock.patch.object(recorder, "_active", None), \
                    mock.patch.object(recorder, "_alive", lambda pid, kind="ffmpeg": seen.append(kind) or alive):
                return recorder.recording_pid(), seen

    def test_ffmpeg_pid(self):
        self.assertEqual(self.read("123"), (123, ["ffmpeg"]))

    def test_in_process_capture_names_the_listener(self):
        self.assertEqual(self.read("456 winmm"), (456, ["winmm"]))

    def test_key_tells_recordings_from_one_process_apart(self):
        keys = []
        for content in ("456 winmm 1000", "456 winmm 2000"):
            with tempfile.TemporaryDirectory() as d:
                pid_file = Path(d) / "record.pid"
                pid_file.write_text(content)
                with mock.patch.object(recorder, "PID_FILE", pid_file), \
                        mock.patch.object(recorder, "_active", None), \
                        mock.patch.object(recorder, "_alive", lambda pid, kind="ffmpeg": True):
                    keys.append(recorder.recording_key())
        self.assertEqual(len(set(keys)), 2)

    def test_three_field_pid_file_still_gives_the_pid(self):
        self.assertEqual(self.read("456 winmm 1000"), (456, ["winmm"]))

    def test_dead_process_is_not_recording(self):
        self.assertEqual(self.read("456 winmm", alive=False)[0], None)
