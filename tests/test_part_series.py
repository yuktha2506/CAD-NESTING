import unittest

from app.job_metadata import ASSEMBLY_REFERENCE_FLAG
from app.part_series import detect_main_part_number, in_series, series_exclusions


def item(drawing_id, name, part=None, flags=None):
    return {"id": drawing_id, "source_name": name, "part_number": part, "review_flags": flags or []}


JOB = [
    item("asm", "TC080-008-001-REV-2/TC080-008-001-REV-2.PDF", "TC080-008-001", [ASSEMBLY_REFERENCE_FLAG]),
    item("p1", "TC080-008-001-REV-2/TC080-008-001-001-DXF-REV-2.DXF", "TC080-008-001-001"),
    item("p2", "TC080-008-001-REV-2/TC080-008-001-002-DXF-REV-0.DXF", "TC080-008-001-002"),
    item("std", "TC080-008-001-REV-2/49-03-100-DXF-REV-0.DXF", "49-03-100"),
    item("dotted", "TC080-008-001-REV-2/10.26.0063-REV-0.pdf", "10.26.0063"),
    item("lookalike", "TC080-008-001-REV-2/TC080-008-0010-REV-0.pdf", "TC080-008-0010"),
]


BOM = "Quantity per assembly read from TC080-008-001-REV-2.PDF."

BOM_JOB = [
    item("asm", "TC080-008-001-REV-2/TC080-008-001-REV-2.PDF", "TC080-008-001", [ASSEMBLY_REFERENCE_FLAG]),
    item("p1", "TC080-008-001-REV-2/TC080-008-001-001-DXF-REV-2.DXF", "TC080-008-001-001", [BOM]),
    item("p2", "TC080-008-001-REV-2/TC080-008-001-002-DXF-REV-0.DXF", "TC080-008-001-002", [BOM]),
    item("odd", "TC080-008-001-REV-2/49-03-100-DXF-REV-0.DXF", "49-03-100", [BOM]),
    item("stray", "TC080-008-001-REV-2/77-77-700-DXF-REV-0.DXF", "77-77-700"),
]


class PartSeriesTests(unittest.TestCase):
    def test_series_membership_needs_a_separator_after_the_main_number(self):
        self.assertTrue(in_series("TC080-008-001-003", "TC080-008-001"))
        self.assertTrue(in_series("tc080-008-001", "TC080-008-001"))
        self.assertTrue(in_series("10.26.0021.5", "10.26.0021"))
        self.assertFalse(in_series("TC080-008-0010", "TC080-008-001"))
        self.assertFalse(in_series("49-03-100", "TC080-008-001"))
        self.assertFalse(in_series("", "TC080-008-001"))

    def test_main_part_number_comes_from_the_assembly_drawing(self):
        self.assertEqual(detect_main_part_number(JOB), "TC080-008-001")

    def test_main_part_number_falls_back_to_the_folder_name(self):
        plain = [dict(row, review_flags=[]) for row in JOB if row["id"] != "asm"]
        self.assertEqual(detect_main_part_number(plain), "TC080-008-001")

    def test_parts_listed_in_the_main_drawing_are_nested_whatever_their_number(self):
        main, excluded = series_exclusions(BOM_JOB)
        self.assertEqual(main, "TC080-008-001")
        self.assertEqual(set(excluded), {"stray"})
        self.assertIn("bill of materials", excluded["stray"])

    def test_series_decides_when_no_bill_of_materials_was_read(self):
        main, excluded = series_exclusions(JOB)
        self.assertEqual(main, "TC080-008-001")
        self.assertEqual(set(excluded), {"std", "dotted", "lookalike"})
        self.assertIn("TC080-008-001", excluded["std"])

    def test_an_explicit_main_part_number_selects_its_series(self):
        main, excluded = series_exclusions(BOM_JOB, "TC080-008-001")
        self.assertEqual(set(excluded), {"odd", "stray"})

    def test_part_number_falls_back_to_the_file_name(self):
        rows = [item("a", "Job/ABC-100-REV-0.pdf"), item("b", "Job/ABC-100-001-DXF-REV-0.dxf"),
                item("c", "Job/XYZ-9-REV-0.pdf")]
        self.assertEqual(series_exclusions(rows, "ABC-100")[1].keys(), {"c"})

    def test_explicit_main_part_number_overrides_detection(self):
        main, excluded = series_exclusions(JOB, " tc080-008-001-001 ")
        self.assertEqual(main, "TC080-008-001-001")
        self.assertNotIn("p1", excluded)
        self.assertIn("p2", excluded)

    def test_nothing_is_excluded_when_no_series_can_be_found(self):
        rows = [item("a", "x/ONE-REV-0.pdf", "AAA-1"), item("b", "x/two-REV-0.pdf", "BBB-2")]
        self.assertEqual(series_exclusions(rows), (None, {}))


class NestingEndpointTests(unittest.TestCase):
    def _run(self, **options):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.db import Base
        from app.main import NestingConfig, create_nesting
        from app.models import Drawing, Job

        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        square = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        with session.begin() as db:
            db.add(Job(id="job", name="Drawings", status="complete"))
            db.add(Drawing(id="asm", job_id="job", source_name="TC1-REV-0/TC1-REV-0.pdf", part_number="TC1",
                           extension="pdf", status="processed", review_flags=[ASSEMBLY_REFERENCE_FLAG]))
            for drawing_id, name, part in [("in", "TC1-001-DXF-REV-0.dxf", "TC1-001"),
                                           ("out", "49-03-100-DXF-REV-0.dxf", "49-03-100")]:
                db.add(Drawing(id=drawing_id, job_id="job", source_name=f"TC1-REV-0/{name}", part_number=part,
                               extension="dxf", status="processed", geometry=square, scale_mm_per_unit=1,
                               material="Steel", thickness_mm=6, quantity=1))
        with session() as db:
            config = NestingConfig(sheet_length_mm=40, sheet_width_mm=20, spacing_mm=0, all_groups=True, **options)
            return create_nesting("job", config, db)

    def test_only_series_parts_are_nested_by_default(self):
        result = self._run()
        placed = {part["drawing_id"] for layout in result["layouts"] for part in layout["parts"]}
        self.assertEqual(placed, {"in"})
        self.assertEqual(result["summary"]["main_part_number"], "TC1")
        self.assertEqual([item["drawing_id"] for item in result["summary"]["excluded"]], ["out"])

    def test_series_filter_can_be_turned_off(self):
        result = self._run(series_only=False)
        placed = {part["drawing_id"] for layout in result["layouts"] for part in layout["parts"]}
        self.assertEqual(placed, {"in", "out"})


class PdfTotalsTests(unittest.TestCase):
    def test_job_totals_line_reports_the_four_results(self):
        from app.pdf_export import _job_totals
        line = _job_totals({"sheet_count": 3, "placed_count": 136, "utilization_percent": 68.88, "scrap_percent": 31.12})
        for expected in ("3 sheets", "136 components", "68.88% material utilization", "31.12% wastage"):
            self.assertIn(expected, line)
        self.assertEqual(_job_totals({}), "")
