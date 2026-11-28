import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from content_enrichment import DeckPage
from scroll_tracking import best_page, split_scrolling_spans

PAGES = [
    DeckPage(1, "Field Commissioner Railways negligence collision crossing plaintiff railway warning lights motorist"),
    DeckPage(2, "Separability arbitration clause separate agreement invalidity termination tribunal jurisdiction Fiona Trust Privalov"),
    DeckPage(3, "Kompetenz tribunal ruling jurisdiction objection validity supervisory court thirty days preliminary"),
]


class BestPageTests(unittest.TestCase):
    def test_frame_words_pick_the_right_page(self):
        text = "An arbitration clause is a separate agreement; invalidity of the contract and termination"
        self.assertIs(PAGES[1], best_page(text, [(p, set(p.text.casefold().split())) for p in PAGES]))

    def test_too_few_or_ambiguous_words_give_no_page(self):
        words = [(p, set(p.text.casefold().split())) for p in PAGES]
        self.assertIsNone(best_page("tribunal jurisdiction", words))
        self.assertIsNone(best_page("Lecturer camera view, nothing readable here", words))


class StillSlideTests(unittest.TestCase):
    def test_long_still_slide_is_left_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / "still.mp4"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"), 5, (320, 180))
            frame = np.full((180, 320, 3), 240, np.uint8)
            cv2.putText(frame, "Separability", (20, 90), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 0, 0), 2)
            for _ in range(5 * 40):
                writer.write(frame)
            writer.release()
            slides = [{"index": 1, "canonical_index": 1, "start": 0.0, "end": 40.0,
                       "alignment_start": 0.0, "image": "", "deck_slide_number": 2}]
            result, split = split_scrolling_spans(video, slides, PAGES, Path(folder) / "frames")
        self.assertEqual(0, split)
        self.assertEqual(slides, result)


if __name__ == "__main__":
    unittest.main()
