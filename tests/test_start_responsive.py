import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import lecture_transcript_gui_qt as gui


def slow_check(_path):
    time.sleep(5)
    return True


class StartResponsivenessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def start(self, verified):
        folder = Path(tempfile.mkdtemp())
        video = folder / "call.mp4"
        video.write_bytes(b"x")
        python = folder / "python.exe"
        python.write_bytes(b"x")
        window = gui.MainWindow()
        window.set_work_type("lecture")
        window.set_video(str(video))
        window.whisperx_edit.setText(str(python))
        window.whisperx_check.setChecked(True)
        if verified:
            window.whisperx_verified = python.resolve()
        started = {}
        with mock.patch.object(gui, "whisperx_environment_ready", side_effect=slow_check) as check, \
                mock.patch.object(gui.MainWindow, "preflight_transcription_model", return_value="tiny"), \
                mock.patch.object(gui, "load_huggingface_token", return_value=None), \
                mock.patch.object(gui.ProcessingThread, "start", lambda self: started.setdefault("worker", self)):
            begin = time.monotonic()
            window.start_processing()
            elapsed = time.monotonic() - begin
        return elapsed, check.call_count, started.get("worker")

    def test_recording_click_never_runs_the_slow_check(self):
        folder = Path(tempfile.mkdtemp())
        audio = folder / "call.m4a"
        audio.write_bytes(b"x")
        python = folder / "python.exe"
        python.write_bytes(b"x")
        window = gui.MainWindow()
        window.add_recording_files([str(audio)])
        window.set_work_type("recording")
        window.whisperx_edit.setText(str(python))
        started = {}
        try:
            with mock.patch.object(gui, "whisperx_environment_ready", side_effect=slow_check) as check, \
                    mock.patch.object(gui.MainWindow, "preflight_transcription_model", return_value="tiny"), \
                    mock.patch.object(gui, "load_huggingface_token", return_value=None), \
                    mock.patch.object(gui.RecordingThread, "start", lambda self: started.setdefault("worker", self)):
                begin = time.monotonic()
                window.start_processing()
                elapsed = time.monotonic() - begin
        finally:
            window.set_work_type("lecture")
        self.assertLess(elapsed, 2)
        self.assertEqual(0, check.call_count)
        self.assertEqual([audio.resolve()], started["worker"].job.sources)
        self.assertEqual(python.resolve(), started["worker"].job.whisperx_python)

    def test_lecture_click_reuses_the_background_check(self):
        elapsed, checks, worker = self.start(verified=True)
        self.assertLess(elapsed, 2)
        self.assertEqual(0, checks)
        self.assertIsNotNone(worker)


if __name__ == "__main__":
    unittest.main()
