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
