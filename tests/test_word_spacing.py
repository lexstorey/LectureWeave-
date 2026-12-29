import tempfile
import unittest
from pathlib import Path

from claude_pack import build_paragraphs
from lecture_to_docx import split_at_slide_boundaries
from transcript_only import write_transcript_markdown

WHISPER_WORDS = [{"start": 0, "end": 1, "word": " So,"}, {"start": 1, "end": 2, "word": " what"},
                 {"start": 2, "end": 3, "word": " do"}, {"start": 3, "end": 4, "word": " we"},
                 {"start": 4, "end": 5, "word": " move?"}]
WHISPERX_WORDS = [{"start": 0, "end": 1, "word": "So,", "score": 0.9}, {"start": 1, "end": 2, "word": "what", "score": 0.9},
                  {"start": 2, "end": 3, "word": "do", "score": 0.9}, {"start": 3, "end": 4, "word": "we", "score": 0.9},
                  {"start": 4, "end": 5, "word": "move?", "score": 0.9}]


class WordSpacingTests(unittest.TestCase):
    def test_whisper_and_whisperx_words_both_get_single_spaces(self):
        for words in (WHISPER_WORDS, WHISPERX_WORDS):
            paragraphs = build_paragraphs([{"start": 0, "end": 5, "text": "x", "words": words}], set())
            self.assertEqual("So, what do we move?", paragraphs[0]["text"])

    def test_split_segments_keep_spaces_for_whisperx_words(self):
        segment = {"start": 0.0, "end": 10.0, "text": "x", "words": WHISPERX_WORDS + [
            {"start": 6, "end": 7, "word": "Next", "score": 0.9}, {"start": 7, "end": 10, "word": "one.", "score": 0.9}]}
        pieces = split_at_slide_boundaries(segment, [5.5])
        self.assertEqual(["So, what do we move?", "Next one."], [piece["text"] for piece in pieces])

    def test_transcript_with_speakers_has_spaces(self):
        from transcript_only import TranscriptInfo

        segment = {"start": 0, "end": 5, "text": "x", "words": WHISPERX_WORDS, "speaker": "SPEAKER_00"}
        info = TranscriptInfo("Call", ["call.mp4"], 5.0, [{"start": 0.0, "name": "call.mp4"}], "large-v3", "1 speakers detected")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "t.md"
            write_transcript_markdown(path, info, [segment])
            self.assertIn("**Speaker 1:** So, what do we move?", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
