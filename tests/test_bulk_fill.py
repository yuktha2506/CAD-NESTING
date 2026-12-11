import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.main import BulkFill, NestingConfig, _drawing_json, bulk_fill_drawings, create_nesting
from app.models import Drawing, Job
from app.nesting_exclusions import BOSS_REASON

SQUARE = [{"outer": [[0, 0], [100, 0], [100, 50], [0, 50], [0, 0]], "holes": []}]


class BulkFillTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        engine = create_engine(f"sqlite:///{Path(self.directory.name) / 't.db'}")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine, expire_on_commit=False)()
        self.job_id = str(uuid4())
        self.db.add(Job(id=self.job_id, name="j.zip", status="complete"))
        self.db.commit()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(engine.dispose)
        self.addCleanup(self.db.close)

    def add(self, name, **values):
        defaults = dict(id=str(uuid4()), job_id=self.job_id, source_name=name, extension="pdf", status="review",
                        geometry=SQUARE, units="pdf_pt", review_flags=["PDF coordinates are in points."])
        drawing = Drawing(**{**defaults, **values})
        self.db.add(drawing)
        self.db.commit()
        return drawing

    def fill(self, **kwargs):
        return bulk_fill_drawings(self.job_id, BulkFill(**kwargs), self.db)

    def test_fills_only_blank_fields_and_confirms_complete_drawings(self):
        blank = self.add("plate-a.pdf")
        partial = self.add("plate-b.pdf", material="Stainless", thickness_mm=3.0, quantity=7)
        result = self.fill(material="Mild steel", thickness_mm=5, quantity=1,
                           pdf_scale_mm_per_unit=0.352778, confirm_reviewed=True)
        self.db.refresh(blank), self.db.refresh(partial)
        self.assertEqual((blank.material, blank.thickness_mm, blank.quantity), ("Mild steel", 5.0, 1))
        self.assertAlmostEqual(blank.length_mm, 100 * 0.352778, places=4)
        self.assertTrue(blank.review_confirmed and partial.review_confirmed)
        self.assertEqual((partial.material, partial.thickness_mm, partial.quantity), ("Stainless", 3.0, 7))
        self.assertAlmostEqual(partial.scale_mm_per_unit, 0.352778)
        self.assertEqual(result["confirmed"], 2)

    def test_incomplete_drawings_are_not_confirmed(self):
        drawing = self.add("plate-c.pdf")
        result = self.fill(material="Mild steel", confirm_reviewed=True)
        self.db.refresh(drawing)
        self.assertEqual(drawing.material, "Mild steel")
        self.assertFalse(drawing.review_confirmed)
        self.assertEqual((result["confirmed"], result["still_incomplete"]), (0, 1))

    def test_excluded_and_geometryless_drawings_are_skipped(self):
        boss = self.add("weld.pdf", review_flags=[BOSS_REASON])
        clamp = self.add("85x30 DOUBLE HOSE CLAMP.pdf")
        no_outline = self.add("open.pdf", geometry=None)
        result = self.fill(material="Mild steel", thickness_mm=5, quantity=1, pdf_scale_mm_per_unit=0.35, confirm_reviewed=True)
        for drawing in (boss, clamp, no_outline):
            self.db.refresh(drawing)
            self.assertIsNone(drawing.material)
            self.assertFalse(drawing.review_confirmed)
        self.assertEqual(result["skipped_excluded"], 2)

    def test_requires_something_to_do(self):
        with self.assertRaises(ValueError):
            BulkFill()

    def test_auto_checks_complete_dxf_profiles_after_applying_job_defaults(self):
        unit_note = "DXF drawing units are missing or unsupported; set a verified scale before nesting."
        valid = self.add("plate.dxf", extension="dxf", units=None, thickness_mm=5, quantity=2,
                         review_flags=[unit_note, "Stock thickness read from assembly.pdf."])
        ambiguous = self.add("ambiguous.dxf", extension="dxf", units=None, thickness_mm=5, quantity=2,
                             review_flags=[unit_note, "Open or invalid boundary entities were detected; review the outline."])
        hardware = self.add("M12 HEX NUT GR 8.8.dxf", extension="dxf", units=None, thickness_mm=5, quantity=2)
        result = self.fill(material="Mild steel", dxf_scale_mm_per_unit=1)
        self.assertEqual(result["automatic"], 1)
        self.assertEqual((valid.length_mm, valid.width_mm), (100, 50))
        self.assertFalse(valid.review_confirmed)
        self.assertTrue(_drawing_json(valid)["automatic_review"])
        self.assertTrue(_drawing_json(ambiguous)["requires_review"])
        self.assertIsNone(hardware.scale_mm_per_unit)
        layout = create_nesting(self.job_id, NestingConfig(sheet_length_mm=230, sheet_width_mm=60,
                                 spacing_mm=5, all_groups=True), self.db)
        self.assertEqual(layout["summary"]["placed_count"], 2)
        self.assertEqual({item["drawing_id"] for item in layout["summary"]["excluded"]}, {ambiguous.id, hardware.id})


if __name__ == "__main__":
    unittest.main()
