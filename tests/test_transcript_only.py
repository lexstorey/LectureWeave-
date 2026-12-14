import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import docx
from PySide6.QtWidgets import QApplication

import lecture_transcript_gui_qt as gui
from transcript_only import is_audio_file, speaker_names, write_transcript_docx, write_transcript_markdown

SEGMENTS = [
    {"start": 0.0, "end": 4.0, "text": "Um, so what date suits you?", "speaker": "SPEAKER_01"},
    {"start": 4.5, "end": 9.0, "text": "We were thinking the fourteenth of March.", "speaker": "SPEAKER_00"},
    {"start": 9.5, "end": 14.0, "text": "Lovely, the venue is free that day.", "speaker": "SPEAKER_01"},
]


class TranscriptOnlyTests(unittest.TestCase):
    def test_speakers_are_numbered_in_order_of_first_speech(self):
        self.assertEqual({"SPEAKER_01": "Speaker 1", "SPEAKER_00": "Speaker 2"}, speaker_names(SEGMENTS))

    def test_markdown_has_speaker_turns_and_no_fillers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "call.md"
            summary = write_transcript_markdown(path, "Planner call", "call.mp4", 14.0, SEGMENTS, "large-v3", "2 speakers detected")
            text = path.read_text(encoding="utf-8")
        self.assertIn("[00:00:00] **Speaker 1:** so what date suits you?", text)
        self.assertIn("[00:00:04] **Speaker 2:** We were thinking the fourteenth of March.", text)
        self.assertIn("[00:00:09] **Speaker 1:** Lovely", text)
        self.assertEqual(2, summary["speakers"])

    def test_word_copy_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "call.docx"
            write_transcript_docx(path, "Planner call", "call.mp4", 14.0, SEGMENTS, "2 speakers detected")
            text = "\n".join(p.text for p in docx.Document(str(path)).paragraphs)
        self.assertIn("Speaker 2: We were thinking the fourteenth of March.", text)

    def test_audio_files_are_recognised(self):
        self.assertTrue(is_audio_file(Path("call.M4A")))
        self.assertFalse(is_audio_file(Path("lecture.mp4")))


class ModeSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_transcript_mode_changes_the_window_and_is_not_remembered(self):
        window = gui.MainWindow()
        window.transcript_only_check.setChecked(True)
        self.assertFalse(window.mode_banner.isHidden())
        self.assertTrue(window.deck_card.isHidden())
        self.assertEqual("Create transcript", window.start_button.text())
        window.transcript_only_check.setChecked(False)
        self.assertEqual("Create lecture pack", window.start_button.text())
        window.transcript_only_check.setChecked(True)
        self.assertFalse(gui.MainWindow().transcript_only_check.isChecked())


if __name__ == "__main__":
    unittest.main()
