import tempfile
import unittest
from pathlib import Path

from pptx import Presentation
from pptx.util import Inches

from content_enrichment import extract_slide_deck


class PowerPointDeckTests(unittest.TestCase):
    def test_reads_slide_text_from_a_pptx(self):
        with tempfile.TemporaryDirectory() as folder:
            deck = Path(folder) / "Week 5 – Arbitration.pptx"
            presentation = Presentation()
            for title, body in (("New York Convention", "Enforcement of foreign awards"),
                                ("Kompetenz-kompetenz", "Tribunal rules on its own jurisdiction")):
                slide = presentation.slides.add_slide(presentation.slide_layouts[1])
                slide.shapes.title.text = title
                slide.placeholders[1].text = body
            presentation.save(deck)
            pages = extract_slide_deck(deck, Path(folder) / "out")
        self.assertEqual([1, 2], [page.number for page in pages])
        self.assertIn("New York Convention", pages[0].text)
        self.assertIn("Tribunal rules on its own jurisdiction", pages[1].text)


if __name__ == "__main__":
    unittest.main()
