"""Recording mode: joining files, names, speakers, caching, the transcript's shape.

All names and words here are made up.
"""

import json
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import docx
from PySide6.QtWidgets import QApplication

import lecture_to_docx
import lecture_transcript_gui_qt as gui
import transcript_only as rec
import whisperx_bridge
from names_list import fit_names, load_names, parse_names
from whisperx_bridge import carry_word_confidence


def write_tone(path: Path, seconds: float, rate: int = 16000) -> None:
    samples = (np.sin(np.arange(int(seconds * rate)) * 0.05) * 3000).astype(np.int16)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())


def words(start, end, text, low=()):
    items = text.split()
    step = (end - start) / len(items)
    return [
        {"start": start + i * step, "end": start + (i + 1) * step, "word": " " + w,
         "probability": 0.2 if w.strip(".,") in low else 0.95}
        for i, w in enumerate(items)
    ]


SEGMENTS = [
    {"start": 1.0, "end": 4.0, "text": "Um, so what date suits you?",
     "words": words(1.0, 4.0, "Um, so what date suits you?")},
    {"start": 4.5, "end": 9.0, "text": "We sail to Vellmoor at dawn.",
     "words": words(4.5, 9.0, "We sail to Vellmoor at dawn.", low={"Vellmoor"})},
    {"start": 140.0, "end": 143.0, "text": "Right, where were we?", "words": words(140.0, 143.0, "Right, where were we?")},
]


class NamesListTests(unittest.TestCase):
    def test_markdown_list_keeps_just_the_names(self):
        text = "# Cast\n\nSome notes here.\n\n## Crew\n\n- Ada Vale (also Ada) – the navigator\n- **Brannoc** — a cook\n* Corin Ash\nnot a bullet\n- Ada Vale\n"
        self.assertEqual(["Ada Vale", "Brannoc", "Corin Ash"], parse_names(text, markdown=True))

    def test_plain_text_list(self):
        self.assertEqual(["Ada Vale", "Brannoc"], parse_names("Ada Vale\n# comment\n\nBrannoc  # cook\n", markdown=False))

    def test_files_are_read_by_type(self):
        with tempfile.TemporaryDirectory() as folder:
            md = Path(folder) / "names.md"
            md.write_text("- Ada Vale – navigator\n", encoding="utf-8")
            txt = Path(folder) / "names.txt"
            txt.write_text("- Ada Vale – navigator\n", encoding="utf-8")
            self.assertEqual(["Ada Vale"], load_names(md))
            self.assertEqual(["- Ada Vale – navigator"], load_names(txt))

    def test_only_whole_names_that_fit_are_used(self):
        names = [f"Name{i}" for i in range(50)]
        used = fit_names(names, lambda text: len(text.split()), budget=10)
        self.assertEqual(names[:10], used)


class TranscriptShapeTests(unittest.TestCase):
    def info(self, **extra):
        values = dict(
            title="Session 12", sources=["a.m4a", "b.m4a"], duration=200.0,
            joins=[{"start": 0.0, "name": "a.m4a"}, {"start": 120.0, "name": "b.m4a"}],
            model_name="large-v3", speaker_note="2 speakers detected", date_recorded="14 March 2026",
        )
        values.update(extra)
        return rec.TranscriptInfo(**values)

    def test_markdown_matches_the_target_shape(self):
        segments = [dict(SEGMENTS[0], speaker="SPEAKER_01"), dict(SEGMENTS[1], speaker="SPEAKER_00"), dict(SEGMENTS[2], speaker="SPEAKER_01")]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Session 12.md"
            summary = rec.write_transcript_markdown(path, self.info(), segments)
            text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Session 12\n"))
        self.assertIn("Recording: a.m4a, b.m4a (joined in this order) · 00:03:20 · Recorded 14 March 2026", text)
        self.assertIn("## Gaps and joins", text)
        self.assertIn("- 00:02:00 second file starts (b.m4a)", text)
        self.assertIn("- 00:00:09 to 00:02:20 nothing transcribed (2 min 11 s)", text)
        self.assertIn("[00:00:01] **Speaker 1:** so what date suits you?", text)
        self.assertIn("[00:00:04] **Speaker 2:** We sail to ⟦Vellmoor?⟧ at dawn.", text)
        self.assertTrue(text.rstrip().endswith("END OF TRANSCRIPT"))
        self.assertEqual(2, summary["speakers"])
        self.assertEqual(1, summary["uncertain"])

    def test_names_in_the_list_are_not_marked(self):
        info = self.info(known_terms={"vellmoor"})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "t.md"
            rec.write_transcript_markdown(path, info, SEGMENTS)
            self.assertNotIn("⟦", path.read_text(encoding="utf-8").split("## Transcript", 1)[1])

    def test_missing_date_is_said_not_guessed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "t.md"
            rec.write_transcript_markdown(path, self.info(date_recorded=""), SEGMENTS)
            self.assertIn("Date recorded not given", path.read_text(encoding="utf-8"))

    def test_word_copy_has_the_same_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "t.docx"
            rec.write_transcript_docx(path, self.info(), [dict(s, speaker="SPEAKER_00") for s in SEGMENTS])
            text = "\n".join(p.text for p in docx.Document(str(path)).paragraphs)
        self.assertIn("Gaps and joins", text)
        self.assertIn("Speaker 1: so what date suits you? We sail to ⟦Vellmoor?⟧ at dawn.", text)
        self.assertTrue(text.rstrip().endswith("END OF TRANSCRIPT"))


class ConfidenceCarryTests(unittest.TestCase):
    def test_doubtful_words_survive_whisperx_realignment(self):
        aligned = [{"start": 4.4, "end": 9.1, "text": "We sail to Vellmoor at dawn.", "words": [
            {"word": w, "start": 4.5 + i, "end": 5.0 + i, "score": 0.99}
            for i, w in enumerate("We sail to Vellmoor at dawn.".split())
        ]}]
        carried = carry_word_confidence(SEGMENTS, aligned)
        text = rec.transcript_paragraphs(carried)[0]["text"]
        self.assertEqual("We sail to ⟦Vellmoor?⟧ at dawn.", text)


class JoinTests(unittest.TestCase):
    def test_files_join_in_order_and_times_carry_on(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            first, second = folder / "b-second.wav", folder / "a-first.wav"
            write_tone(first, 2.0)
            write_tone(second, 3.0)
            audio, duration, joins = rec.extract_audio([first, second], folder / "out.wav")
            with wave.open(str(audio)) as joined:
                frames = joined.getnframes()
        self.assertAlmostEqual(5.0, duration, delta=0.05)
        self.assertAlmostEqual(5.0 * 16000, frames, delta=800)
        self.assertEqual(["b-second.wav", "a-first.wav"], [join["name"] for join in joins])
        self.assertAlmostEqual(2.0, joins[1]["start"], delta=0.05)


class PipelineCacheTests(unittest.TestCase):
    """The pipeline's step caching, with Whisper and WhisperX replaced by fakes."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.audio = self.folder / "call.wav"
        write_tone(self.audio, 3.0)
        self.calls = {"transcribe": 0, "align": 0, "speakers": []}
        self.speaker_result = "labelled"

    def fake_transcribe(self, *args, **kwargs):
        self.calls["transcribe"] += 1
        self.assertFalse(kwargs.get("allow_cpu_fallback", True))
        return [dict(s) for s in SEGMENTS], "cuda"

    def fake_step(self, mode, audio, segments, work_dir, python, progress=None, **kwargs):
        if mode == "align":
            self.calls["align"] += 1
            return [dict(s) for s in segments]
        self.calls["speakers"].append(kwargs.get("speakers"))
        if self.speaker_result == "fail":
            raise whisperx_bridge.WhisperXStepError("speaker model could not open")
        if self.speaker_result == "none":
            return [dict(s) for s in segments]
        return [dict(s, speaker=f"SPEAKER_0{i % 2}") for i, s in enumerate(segments)]

    def job(self, **extra):
        values = dict(
            sources=[self.audio], title="Call: part 1?", output_dir=self.folder / "out",
            work_dir=self.folder / "work", model_name="large-v3", model_cache=self.folder / "models",
            whisperx_python=Path(sys.executable), hf_token="token", bundle_zip=False,
        )
        values.update(extra)
        return rec.RecordingJob(**values)

    def run_job(self, job):
        with mock.patch.object(lecture_to_docx, "prepare_whisper_model", return_value=self.folder), \
                mock.patch.object(lecture_to_docx, "transcribe", side_effect=self.fake_transcribe), \
                mock.patch.object(whisperx_bridge, "run_whisperx_step", side_effect=self.fake_step):
            return rec.run_recording(job, lambda *a: None, lambda: False, log=lambda m: None)

    def test_new_number_of_people_redoes_speakers_not_transcription(self):
        first = self.run_job(self.job(speakers={}))
        second = self.run_job(self.job(speakers={"min_speakers": 5, "max_speakers": 7}))
        third = self.run_job(self.job(speakers={"min_speakers": 5, "max_speakers": 7}))
        self.assertTrue(first.speakers_ok and second.speakers_ok and third.speakers_ok)
        self.assertEqual(1, self.calls["transcribe"])
        self.assertEqual(1, self.calls["align"])
        self.assertEqual([{}, {"min_speakers": 5, "max_speakers": 7}], self.calls["speakers"])

    def test_a_run_without_speakers_is_not_reused_as_one_with_them(self):
        self.speaker_result = "fail"
        failed = self.run_job(self.job())
        self.assertFalse(failed.speakers_ok)
        text = failed.files[0].read_text(encoding="utf-8")
        self.assertIn("speakers not labelled", text)
        self.assertTrue(text.rstrip().endswith("END OF TRANSCRIPT"))
        self.speaker_result = "none"
        self.assertFalse(self.run_job(self.job()).speakers_ok)
        self.speaker_result = "labelled"
        retried = self.run_job(self.job())
        self.assertTrue(retried.speakers_ok)
        self.assertEqual(3, len(self.calls["speakers"]))
        self.assertEqual(1, self.calls["transcribe"])

    def test_outputs_are_named_after_the_title_and_bundled_with_extras(self):
        prompt = self.folder / "prompt.md"
        prompt.write_text("Prompt text {{leave me}}", encoding="utf-8")
        result = self.run_job(self.job(bundle_zip=True, write_docx=True, also_include=[prompt]))
        import zipfile

        self.assertEqual("Call part 1.zip", result.files[0].name)
        with zipfile.ZipFile(result.files[0]) as archive:
            self.assertEqual(["Call part 1.md", "Call part 1.docx", "prompt.md"], archive.namelist())
            self.assertEqual(b"Prompt text {{leave me}}", archive.read("prompt.md"))
        self.assertTrue(prompt.exists())


class GpuTests(unittest.TestCase):
    def test_graphics_failure_asks_instead_of_using_the_processor(self):
        class BrokenModel:
            def __init__(self, *args, device="cuda", **kwargs):
                if device == "cuda":
                    raise RuntimeError("CUDA out of memory")
                raise AssertionError("must not fall back to the processor")

        fake = type(sys)("faster_whisper")
        fake.WhisperModel = BrokenModel
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.object(lecture_to_docx, "prepare_whisper_model", return_value=Path(".")):
            with self.assertRaises(lecture_to_docx.GpuUnavailableError):
                lecture_to_docx.transcribe(Path("x.wav"), Path(tempfile.mkdtemp()), "large-v3",
                                           allow_cpu_fallback=False)


class WhisperXRunnerTests(unittest.TestCase):
    FAKE = r'''
import json, sys, time
from pathlib import Path
request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for p in (10, 50, 90):
    print(f"LW_PROGRESS {p}", flush=True)
    time.sleep(float(request["speakers"].get("delay", 0)))
Path(sys.argv[2]).write_text(json.dumps([{"start": 0, "end": 1, "text": "hi", "speaker": "SPEAKER_00"}]))
'''

    def run_step(self, **kwargs):
        with mock.patch.object(whisperx_bridge, "prepare_whisperx_environment", lambda *a: None):
            return whisperx_bridge.run_whisperx_step(
                "speakers", Path("a.wav"), [], Path(tempfile.mkdtemp()), Path(sys.executable),
                helper_source=self.FAKE, **kwargs,
            )

    def test_progress_is_reported(self):
        seen = []
        result = self.run_step(progress_callback=lambda *a: seen.append(a[3]), speakers={"delay": 0})
        self.assertEqual("SPEAKER_00", result[0]["speaker"])
        self.assertTrue(any("50%" in message for message in seen))

    def test_cancel_stops_the_step(self):
        with self.assertRaises(whisperx_bridge.WhisperXCancelled):
            self.run_step(cancel_requested=lambda: True, speakers={"delay": 5})

    def test_time_limit_stops_the_step(self):
        with self.assertRaises(whisperx_bridge.WhisperXStepError):
            self.run_step(timeout_seconds=0.5, speakers={"delay": 5})


class RealHelperScriptTests(unittest.TestCase):
    """The real step script, run against stand-in torch and whisperx modules."""

    FAKE_WHISPERX = r'''
import json, os
def load_audio(path):
    return [0.0] * 16000
def load_align_model(language_code, device):
    return "model", {}
def align(segments, model, metadata, audio, device, return_char_alignments=False):
    return {"segments": [dict(s, words=[{"word": w, "start": s["start"], "end": s["end"], "score": 0.9}
                                         for w in s["text"].split()]) for s in segments]}
def assign_word_speakers(turns, result):
    return {"segments": [dict(s, speaker="SPEAKER_00") for s in result["segments"]]}
'''
    FAKE_DIARIZE = r'''
import json, os
class DiarizationPipeline:
    def __init__(self, token=None, device=None, model_name=None):
        assert token == "secret"
    def __call__(self, audio, num_speakers=None, min_speakers=None, max_speakers=None, progress_callback=None):
        with open(os.environ["LW_TEST_RECORD"], "w") as handle:
            json.dump({"min": min_speakers, "max": max_speakers, "num": num_speakers}, handle)
        progress_callback(50.0)
        return "turns"
'''

    def test_align_and_speaker_steps(self):
        fake = Path(tempfile.mkdtemp())
        (fake / "torch.py").write_text("class cuda:\n    @staticmethod\n    def is_available():\n        return False\n")
        (fake / "whisperx").mkdir()
        (fake / "whisperx" / "__init__.py").write_text(self.FAKE_WHISPERX)
        (fake / "whisperx" / "diarize.py").write_text(self.FAKE_DIARIZE)
        record = fake / "record.json"
        segments = [{"start": 0.0, "end": 1.0, "text": "hello there", "words": []}]
        seen = []
        environment = {"PYTHONPATH": str(fake), "LW_TEST_RECORD": str(record)}
        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(whisperx_bridge, "prepare_whisperx_environment", lambda *a: None):
            work = Path(tempfile.mkdtemp())
            aligned = whisperx_bridge.run_whisperx_step(
                "align", Path("a.wav"), segments, work, Path(sys.executable), hf_token="secret")
            labelled = whisperx_bridge.run_whisperx_step(
                "speakers", Path("a.wav"), aligned, work, Path(sys.executable),
                progress_callback=lambda *a: seen.append(a[3]), hf_token="secret",
                speakers={"min_speakers": 4, "max_speakers": 6})
        self.assertEqual(["hello", "there"], [w["word"] for w in aligned[0]["words"]])
        self.assertEqual("SPEAKER_00", labelled[0]["speaker"])
        self.assertEqual({"min": 4, "max": 6, "num": None}, json.loads(record.read_text()))
        self.assertTrue(any("50%" in message for message in seen))


class SplitTurnTests(unittest.TestCase):
    def test_long_silence_and_speaker_change_split_a_segment(self):
        segment = {"start": 0.0, "end": 140.0, "text": "x", "words": [
            {"word": "Hello", "start": 0.0, "end": 0.5, "speaker": "SPEAKER_00"},
            {"word": "there.", "start": 0.6, "end": 1.0, "speaker": "SPEAKER_00"},
            {"word": "Yes.", "start": 1.2, "end": 1.6, "speaker": "SPEAKER_01"},
            {"word": "Later.", "start": 139.0, "end": 140.0, "speaker": "SPEAKER_01"},
        ]}
        pieces = rec.split_turns([segment])
        self.assertEqual(["Hello there.", "Yes.", "Later."], [p["text"] for p in pieces])
        self.assertEqual(["SPEAKER_00", "SPEAKER_01", "SPEAKER_01"], [p["speaker"] for p in pieces])
        self.assertEqual([(1.6, 139.0)], rec.find_gaps([segment], 140.0))


class SwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        gui.MainWindow().set_work_type("lecture")

    def test_switch_shows_and_hides_the_right_things(self):
        window = gui.MainWindow()
        window.set_work_type("recording")
        self.assertTrue(window.deck_card.isHidden())
        self.assertTrue(all(card.isHidden() for card in window.lecture_cards))
        self.assertFalse(window.rec_card.isHidden())
        self.assertEqual("Create transcript", window.start_button.text())
        window.set_work_type("lecture")
        self.assertTrue(all(not card.isHidden() for card in window.lecture_cards))
        self.assertTrue(window.rec_card.isHidden())
        self.assertEqual("Create lecture pack", window.start_button.text())

    def test_type_is_remembered(self):
        gui.MainWindow().set_work_type("recording")
        self.assertEqual("recording", gui.MainWindow().work_type)

    def test_audio_file_switches_to_recording_and_says_so(self):
        folder = Path(tempfile.mkdtemp())
        audio = folder / "call.m4a"
        audio.write_bytes(b"x")
        window = gui.MainWindow()
        window.set_work_type("lecture")
        window.set_video(str(audio))
        self.assertEqual("recording", window.work_type)
        self.assertEqual([audio.resolve()], window.recording_list.paths())
        self.assertIn("switched to Recording", window.status.text())

    def test_files_start_sorted_by_name_and_can_be_reordered(self):
        folder = Path(tempfile.mkdtemp())
        for name in ("part2.m4a", "part1.m4a"):
            (folder / name).write_bytes(b"x")
        window = gui.MainWindow()
        window.add_recording_files([str(folder / "part2.m4a"), str(folder / "part1.m4a")])
        self.assertEqual(["part1.m4a", "part2.m4a"], [p.name for p in window.recording_list.paths()])
        window.recording_list.setCurrentRow(0)
        window.move_recording_file(1)
        self.assertEqual(["part2.m4a", "part1.m4a"], [p.name for p in window.recording_list.paths()])
        (folder / "part0.m4a").write_bytes(b"x")
        window.add_recording_files([str(folder / "part0.m4a")])
        self.assertEqual(["part2.m4a", "part1.m4a", "part0.m4a"], [p.name for p in window.recording_list.paths()])

    def test_files_added_one_at_a_time_stay_in_name_order(self):
        folder = Path(tempfile.mkdtemp())
        window = gui.MainWindow()
        for name in ("b.m4a", "a.m4a", "c.m4a"):
            (folder / name).write_bytes(b"x")
            window.add_recording_files([str(folder / name)])
        self.assertEqual(["a.m4a", "b.m4a", "c.m4a"], [p.name for p in window.recording_list.paths()])
        self.assertEqual("1.  a.m4a", window.recording_list.item(0).text())

    def test_names_count_shown_matches_what_is_used(self):
        folder = Path(tempfile.mkdtemp())
        names_file = folder / "names.md"
        names_file.write_text("\n".join(f"- Name{i} Surname{i} – note" for i in range(80)), encoding="utf-8")
        window = gui.MainWindow()
        window.set_recording_names(str(names_file))
        names, used, _exact = window.names_fit()
        self.assertEqual(80, len(names))
        self.assertIn(f"The first {len(used)} of 80 names fit", window.rec_names_status.text())
        from names_list import whisper_token_counter

        counter, _ = whisper_token_counter(window.recording_model_dir())
        self.assertEqual(used, fit_names(names, counter, 96))
        window.set_recording_names("")

    def test_people_box_gives_diariser_options(self):
        window = gui.MainWindow()
        window.people_unsure_check.setChecked(False)
        window.people_min_spin.setValue(5)
        window.people_max_spin.setValue(7)
        self.assertEqual({"min_speakers": 5, "max_speakers": 7}, window.speaker_options())
        window.people_max_spin.setValue(5)
        self.assertEqual({"num_speakers": 5}, window.speaker_options())
        window.people_unsure_check.setChecked(True)
        self.assertEqual({}, window.speaker_options())


if __name__ == "__main__":
    unittest.main()
