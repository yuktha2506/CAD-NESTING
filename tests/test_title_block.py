import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import extraction
from app.extraction import extract_drawing
from app.nesting_exclusions import blocking_flags
from app.title_block import POINT_MM
from tests.test_boss_detection import make_drawing

FIXTURES = Path(__file__).parent / "fixtures"


class TitleBlockTests(unittest.TestCase):
    def extract(self, **kwargs):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plate.pdf"
            make_drawing(path, boss=False, thread_note=False, ring=False, **kwargs)
            return extract_drawing(path, "plate.pdf", "pdf")

    def test_scale_and_material_are_read_and_the_scale_is_confirmed(self):
        # The mock draws every millimetre at 2 mm on paper, i.e. scale 2:1.
        result = self.extract(scale_text="2:1", material="S355JR")
        self.assertAlmostEqual(result["scale_mm_per_unit"], POINT_MM / 2, places=6)
        self.assertEqual(result["material"], "S355JR")
        self.assertTrue(any(f.startswith("Info: Scale 2:1") and "confirmed" in f for f in result["review_flags"]))
        self.assertFalse(any("PDF coordinates are in points" in f for f in result["review_flags"]))
        self.assertTrue(result["length_mm"] and result["width_mm"])

    def test_wrong_scale_is_flagged_not_trusted(self):
        result = self.extract(scale_text="1:1", material="S355JR")
        flags = blocking_flags(result["review_flags"])
        self.assertTrue(any("could not be confirmed" in f for f in flags))
        self.assertEqual(result["status"], "review")

    def test_missing_scale_keeps_the_manual_flag(self):
        result = self.extract(material="S355JR")
        self.assertIsNotNone(result["scale_mm_per_unit"])
        self.assertFalse(any(f.startswith("Info: Scale") and "title block" in f for f in result["review_flags"]))

    def test_na_material_uses_the_default_only_when_configured(self):
        self.assertIsNone(self.extract(scale_text="2:1", material="N/A")["material"])
        with patch.object(extraction, "DEFAULT_MATERIAL", "Mild steel"):
            result = self.extract(scale_text="2:1", material="N/A")
        self.assertEqual(result["material"], "Mild steel")
        self.assertTrue(any("default" in f and f.startswith("Info: ") for f in result["review_flags"]))

    def test_real_terex_title_blocks(self):
        for name in ("10.26.0020-REV-0.pdf", "10.26.0021-REV-1.pdf"):
            result = extract_drawing(FIXTURES / name, name, "pdf")
            self.assertAlmostEqual(result["scale_mm_per_unit"], POINT_MM, places=6, msg=name)
            self.assertIsNone(result["material"], name)  # the title block says N/A
            self.assertTrue(any(f.startswith("Info: Scale 1:1") for f in result["review_flags"]), name)


if __name__ == "__main__":
    unittest.main()
