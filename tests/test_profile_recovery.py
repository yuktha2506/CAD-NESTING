import unittest
from unittest.mock import patch

import pymupdf
from shapely.geometry import LineString, Polygon, box
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.extraction import _merge_shared_face, _recover_open_shell, _polygons_to_geometry
from app.job_metadata import _verified_profile_page
from app.main import NestingConfig, create_nesting
from app.models import Drawing, Job
from app.title_block import POINT_MM


class ProfileRecoveryTests(unittest.TestCase):
    def test_shared_seam_retains_tab_but_separate_piece_stays_separate(self):
        main = Polygon([(0, 0), (1000, 0), (1000, 100), (2, 100), (2, 90), (0, 90)])
        tab = box(0, 90, 2, 100)
        merged = _merge_shared_face([main, tab])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].area, 100000)
        self.assertEqual(len(_merge_shared_face([main, box(-10, 90, -8, 100)])), 2)

    def test_small_gap_recovers_outline_with_internal_holes_only_for_review(self):
        hole = box(100, 100, 150, 150)
        def candidate(gap):
            outline = LineString([(0, 0), (2000, 0), (2000, 400), (0, 400), (0, gap)])
            return _recover_open_shell([outline, hole.exterior], [hole])
        shape, gap = candidate(.17)
        self.assertEqual(len(shape.interiors), 1)
        self.assertAlmostEqual(gap, .17)
        self.assertIsNone(candidate(1))

    def test_vector_page_requires_matching_geometry_and_both_dimensions(self):
        with pymupdf.open() as pdf:
            pdf.new_page()
            page = pdf.new_page(width=400, height=400)
            page.draw_rect(pymupdf.Rect(20, 20, 220, 120))
            geometry = _polygons_to_geometry([Polygon([(20, 380), (20, 280), (220, 280), (220, 380)])])
            measurements = [(0, 200 * POINT_MM, .7), (1, 100 * POINT_MM, .7)]
            with patch("app.job_metadata.reference_page_data", return_value=(measurements, None)):
                self.assertIsNotNone(_verified_profile_page(pdf, geometry))
                measurements.pop()
                self.assertIsNone(_verified_profile_page(pdf, geometry))
                measurements.append((1, 100 * POINT_MM, .7))
                page.draw_rect(pymupdf.Rect(250, 250, 270, 270))
                self.assertIsNone(_verified_profile_page(pdf, geometry))

    def _nest_plates(self, materials):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        rows = [dict(source="A-100.pdf", part=part, quantity=1, thickness_mm=8) for part in materials]
        with sessionmaker(bind=engine)() as db, patch("app.main.load_bom", return_value=rows):
            db.add(Job(id="j", name="Plates", archive_path="upload.zip", status="complete"))
            for part, material in materials.items():
                db.add(Drawing(id=part, job_id="j", source_name=part + "-DXF-REV-0.dxf",
                               extension="dxf", status="processed", scale_mm_per_unit=1,
                               material=material, thickness_mm=8,
                               geometry=_polygons_to_geometry([box(0, 0, 10, 10)])))
            db.commit()
            config = NestingConfig(sheet_length_mm=50, sheet_width_mm=50, all_groups=True, free_rotation=False)
            with patch("app.main.os.cpu_count", return_value=1):
                result = create_nesting("j", config, db)
            self.assertIsNone(db.get(Drawing, "P-002").material)
            return result

    def test_missing_grade_is_e250_and_shares_sheet_with_same_thickness(self):
        result = self._nest_plates({"P-001": "E250", "P-002": None, "P-003": "IS 2062"})
        self.assertEqual(result["summary"]["placed_count"], 3)
        self.assertEqual(len(result["layouts"]), 1)
        self.assertIn("E250", result["layouts"][0]["material"])

    def test_hardox_hardon_and_stainless_get_their_own_sheets(self):
        result = self._nest_plates({"P-001": "E250", "P-002": None, "P-003": "Hardox 450",
                                    "P-004": "HARDON 400", "P-005": "Stainless Steel 304"})
        self.assertEqual(result["summary"]["placed_count"], 5)
        self.assertEqual(len(result["layouts"]), 4)
        by_sheet = sorted(sorted(part["drawing_id"] for part in layout["parts"]) for layout in result["layouts"])
        self.assertEqual(by_sheet, [["P-001", "P-002"], ["P-003"], ["P-004"], ["P-005"]])
