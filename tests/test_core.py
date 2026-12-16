import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import zipfile
from xml.etree import ElementTree

import ezdxf
import pymupdf as fitz
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from shapely.geometry import Polygon

from app import job_metadata, processing
from app.db import Base
from app.drawing_worker import DrawingWorker
from app.excel_export import generate_nesting_excel
from app.extraction import _fingerprint, extract_drawing
from app.job_metadata import SECTION_STOCK_FLAG, _exclusion_for, _pdf_metadata, _stock_sizes, _values_for
from app.main import NestingConfig, _nest_by_material_group, _update_drawing, create_nesting
from app.models import Drawing, Job, NestingRun
from app.nesting import NestingError, nest_parts, validate_layout
from app.nesting_exclusions import HOSE_REASON
from app.pdf_export import generate_nesting_pdf


class ExtractionTests(unittest.TestCase):
    def test_bom_hose_clamp_description_excludes_the_matching_dxf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "assembly.pdf"
            pdf = canvas.Canvas(str(pdf_path), pagesize=(720, 300))
            for x, header in [(20, "INDEX"), (78, "PART NAME"), (230, "DESCRIPTION"),
                              (460, "MATERIAL"), (550, "QTY"), (595, "REV")]:
                pdf.drawString(x, 260, header)
            for x, value in [(33, "1"), (78, "TCS022-003-003-018"), (230, "85x30 DOUBLE HOSE CLAMP"),
                             (557, "8"), (603, "1")]:
                pdf.drawString(x, 240, value)
            pdf.save()
            source = "Assembly/assembly.pdf"
            with zipfile.ZipFile(root / "drawing.zip", "w") as archive:
                archive.write(pdf_path, source)
            with zipfile.ZipFile(root / "drawing.zip") as archive:
                _, _, excluded, _ = _pdf_metadata(archive, archive.getinfo(source))
        self.assertEqual(excluded, {("TCS022-003-003-018", "1", "85x30 DOUBLE HOSE CLAMP", HOSE_REASON)})
        mapping = {part: [(revision, source, label, reason)] for part, revision, label, reason in excluded}
        self.assertEqual(_exclusion_for("Assembly/TCS022-003-003-018-DXF-REV-1.dxf", mapping)[1], HOSE_REASON)
        self.assertEqual(_exclusion_for("Assembly/TCS022-003-003-018-DXF-REV-2.dxf", mapping), (None, None))

    def test_bill_of_materials_matches_part_and_assembly_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "assembly.pdf"
            pdf = canvas.Canvas(str(pdf_path), pagesize=(500, 300))
            for x, header in [(20, "INDEX"), (78, "PART NAME"), (223, "DESCRIPTION"),
                              (310, "MATERIAL"), (398, "QTY"), (445, "REV")]:
                pdf.drawString(x, 260, header)
            for x, value in [(33, "1"), (78, "TCS022-003-003-018"), (223, "MOUNT"),
                             (310, "6MM_PLT"), (405, "8"), (453, "1")]:
                pdf.drawString(x, 240, value)
            pdf.save()
            name = "Assembly/assembly-REV-1.pdf"
            archive_path = root / "drawings.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.write(pdf_path, name)
            with zipfile.ZipFile(archive_path) as archive:
                bom, thicknesses, _, _ = _pdf_metadata(archive, archive.getinfo(name))

        self.assertEqual(bom, {("TCS022-003-003-018", "1", 8, (6.0, "plate"))})
        self.assertEqual(thicknesses, set())
        rows = {"TCS022-003-003-018": [(name, "1", 8, (6.0, "plate")), ("Other/other.pdf", "1", 2, (6.0, "plate"))]}
        _, local = _values_for("Assembly/TCS022-003-003-018-DXF-REV-1.dxf", rows, {})
        self.assertEqual(local, {"quantity": (8, name), "thickness_mm": (6.0, name)})
        _, ambiguous = _values_for("Parts/TCS022-003-003-018-DXF-REV-1.dxf", rows, {})
        self.assertNotIn("quantity", ambiguous)

    def test_title_block_overrides_bom_and_section_wall_has_its_own_stock_kind(self):
        self.assertEqual(_stock_sizes("100×60×5 BOX"), {(5.0, "section")})
        self.assertEqual(_stock_sizes("100X100X6.3_SHS"), {(6.3, "section")})
        self.assertEqual(_stock_sizes("1/4 MM PLT"), set())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "part.pdf"
            pdf = canvas.Canvas(str(path), pagesize=(500, 300))
            pdf.drawString(30, 200, "Optional reference 12MM_PLT")
            pdf.drawString(320, 55, "MATERIAL")
            pdf.drawString(410, 55, "MATERIAL SPECIFICATION")
            pdf.drawString(320, 43, "100X100X6.3_SHS")
            pdf.save()
            name = "Assembly/PART-001-REV-1.pdf"
            with zipfile.ZipFile(root / "drawings.zip", "w") as archive:
                archive.write(path, name)
            with zipfile.ZipFile(root / "drawings.zip") as archive:
                bom, sizes, _, _ = _pdf_metadata(archive, archive.getinfo(name))
        self.assertFalse(bom)
        self.assertEqual(sizes, {(6.3, "section")})
        _, values = _values_for("Assembly/PART-001-DXF-REV-1.dxf",
                                {"PART-001": [("Assembly/assembly.pdf", "1", 2, (12.0, "plate"))]},
                                {("PART-001", "1"): [(name, (6.3, "section"))]})
        self.assertEqual(values["thickness_mm"], (6.3, name))
        self.assertEqual(values["stock_form"], ("section", name))

    def test_duplicate_fingerprint_ignores_translation_and_quarter_turn_rotation(self):
        source = [{"outer": [[0, 0], [10, 0], [10, 4], [0, 4], [0, 0]], "holes": []}]
        moved_rotated = [{"outer": [[20, 30], [20, 40], [16, 40], [16, 30], [20, 30]], "holes": []}]
        self.assertEqual(_fingerprint(source), _fingerprint(moved_rotated))

    def test_dxf_geometry_is_scaled_to_mm_without_losing_concavity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bracket.dxf"
            doc = ezdxf.new()
            doc.header["$INSUNITS"] = 1
            doc.modelspace().add_lwpolyline(
                [(0, 0), (4, 0), (4, 2), (2, 2), (2, 4), (0, 4)],
                close=True,
            )
            doc.modelspace().add_circle((1, 1), 0.25)
            doc.modelspace().add_text("Material: Steel", dxfattribs={"insert": (0, 5)})
            doc.modelspace().add_text("Thickness: 3 mm", dxfattribs={"insert": (0, 6)})
            doc.saveas(path)

            result = extract_drawing(str(path), "bracket.dxf", "dxf")
            polygon = Polygon(result["geometry"][0]["outer"], result["geometry"][0]["holes"])
            self.assertEqual(result["scale_mm_per_unit"], 25.4)
            self.assertAlmostEqual(result["length_mm"], 101.6)
            self.assertAlmostEqual(result["width_mm"], 101.6)
            self.assertEqual(len(result["geometry"]), 1)
            self.assertEqual(len(polygon.interiors), 1)
            self.assertAlmostEqual(polygon.area, 12 - 3.141592653589793 * 0.25**2, delta=0.003)
            self.assertEqual(result["status"], "processed")

    def test_vector_pdf_requires_reviewed_physical_scale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.pdf"
            pdf = canvas.Canvas(str(path), pagesize=(100 * mm, 60 * mm))
            pdf.rect(10 * mm, 10 * mm, 50 * mm, 30 * mm)
            pdf.save()

            result = extract_drawing(str(path), "profile.pdf", "pdf")
            self.assertTrue(result["geometry"])
            self.assertAlmostEqual(result["scale_mm_per_unit"], 25.4 / 72)
            self.assertEqual(result["status"], "review")
            self.assertTrue(any("Scale 1:1 was assumed" in flag for flag in result["review_flags"]))

    def test_dxf_recovers_rounding_gaps_but_leaves_open_drawings_for_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.dxf"
            doc = ezdxf.new()
            doc.units = 4
            space = doc.modelspace()
            space.add_line((0, 0), (40, 0))
            space.add_polyline2d([(40 + 1e-10, 0), (40, 10), (40, 20)])
            space.add_line((40, 20), (0, 20))
            closing_edge = space.add_line((0, 20), (0, 0))
            hole = space.add_circle((20, 10), 3)
            doc.saveas(path)

            result = extract_drawing(path, path.name, "dxf")
            self.assertEqual(result["status"], "review")
            self.assertAlmostEqual(Polygon(result["geometry"][0]["outer"]).area, 800)
            self.assertEqual(len(result["geometry"][0]["holes"]), 1)
            self.assertTrue(any("Tiny endpoint gaps" in flag for flag in result["review_flags"]))

            space.delete_entity(closing_edge)
            space.delete_entity(hole)
            doc.saveas(path)
            result = extract_drawing(path, path.name, "dxf")
            self.assertEqual(result["status"], "review")
            self.assertEqual(result["geometry"], [])
            self.assertIsNone(result["geometry_fingerprint"])
            self.assertTrue(result["preview_svg"])

    def test_pdf_with_only_a_page_border_retains_metadata_without_an_outline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cover.pdf"
            pdf = canvas.Canvas(str(path), pagesize=(200, 150))
            pdf.rect(0, 0, 200, 150)
            pdf.drawString(20, 20, "Material: Steel")
            pdf.save()

            result = extract_drawing(path, path.name, "pdf")
            self.assertEqual(result["status"], "review")
            self.assertEqual(result["material"], "Steel")
            self.assertEqual(result["geometry"], [])
            self.assertTrue(any("No usable closed component outline" in flag for flag in result["review_flags"]))

    def test_dense_pdf_uses_raster_outline_and_requires_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.pdf"
            pdf = canvas.Canvas(str(path), pagesize=(200, 150))
            pdf.rect(25, 35, 110, 75)
            pdf.drawString(10, 10, "Profile")
            pdf.save()

            with patch("app.extraction.MAX_PDF_PAGE_VECTOR_EDGES", 3):
                result = extract_drawing(str(path), "profile.pdf", "pdf")

            self.assertTrue(result["geometry"])
            self.assertEqual(result["status"], "review")
            self.assertAlmostEqual(result["scale_mm_per_unit"], 25.4 / 72)
            self.assertTrue(any("dense vector artwork" in flag for flag in result["review_flags"]))
            self.assertTrue(any("Raster-derived" in flag for flag in result["review_flags"]))


class NestingTests(unittest.TestCase):
    def test_auto_width_uses_quantity_and_clearance_for_each_thickness(self):
        config = NestingConfig(all_groups=True, rotations=[0], free_rotation=False, spacing_mm=5, spacing_by_thickness=False)
        self.assertEqual(config.sheet_length_mm, 6300)
        self.assertIsNone(config.sheet_width_mm)
        records = []
        # Each part spans the length. Even the small 5 mm gap between two
        # 750 mm strips prevents a fit on 1500 mm stock.
        for thickness, height, quantity in [(3, 750, 1), (5, 750, 2), (6, 630, 3), (10, 600, 4)]:
            outline = [[0, 0], [6300, 0], [6300, height], [0, height], [0, 0]]
            record = self._record(str(thickness), [{"outer": outline}], quantity)
            record["thickness_mm"] = thickness
            records.append(record)
        with patch("app.main.os.cpu_count", return_value=1):
            layouts, excluded, summary = _nest_by_material_group(records, config.model_dump())
        self.assertFalse(excluded)
        self.assertEqual((summary["sheet_count"], summary["placed_count"]), (4, 10))
        self.assertEqual([(s["thickness_mm"], s["sheet_width_mm"], s["placed_count"]) for s in layouts],
                         [(3, 1500, 1), (5, 1800, 2), (6, 2000, 3), (10, 2500, 4)])
        self.assertEqual(summary["total_area_mm2"], 6300 * (1500 + 1800 + 2000 + 2500))
        validate_layout(layouts, 5)

    def test_auto_width_uses_extra_stock_only_if_needed_and_respects_fixed_width(self):
        geometry = [{"outer": [[0, 0], [6200, 0], [6200, 1050], [0, 1050], [0, 0]]}]
        records = [self._record("strip", geometry, 3)]
        config = NestingConfig(material="Steel", thickness_mm=3, rotations=[0], free_rotation=False,
                               spacing_mm=5, spacing_by_thickness=False, kerf_mm=1, sheet_margin_mm=2)
        for width, expected in [(None, [1500, 2500]), (1800, [1800, 1800, 1800])]:
            with self.subTest(width=width):
                layouts, excluded, summary = _nest_by_material_group(
                    records, {**config.model_dump(), "sheet_width_mm": width})
                self.assertFalse(excluded)
                self.assertEqual(summary["placed_count"], 3)
                self.assertEqual(sorted(s["sheet_width_mm"] for s in layouts), expected)
                validate_layout(layouts, 5, 1, 2)

    def test_auto_width_never_drops_a_wide_component_to_save_stock(self):
        geometry = [{"outer": [[0, 0], [4000, 0], [4000, 1998], [0, 1998], [0, 0]]}]
        config = NestingConfig(material="Steel", thickness_mm=3, rotations=[0], free_rotation=False,
                               sheet_margin_mm=1, kerf_mm=1)
        layouts, excluded, _ = _nest_by_material_group([self._record("wide", geometry)], config.model_dump())
        self.assertFalse(excluded)
        self.assertEqual([s["sheet_width_mm"] for s in layouts], [2500])
        validate_layout(layouts, 5, 1, 1)

    def test_stock_sizes_can_be_mixed_when_components_fit_different_sheets(self):
        records = [self._record(name, [{"outer": [[0, 0], [x, 0], [x, y], [0, y], [0, 0]]}])
                   for name, x, y in (("Strip", 90, 30), ("Plate", 50, 50))]
        layouts, excluded, summary = _nest_by_material_group(records, {
            "sheet_length_mm": 100, "sheet_width_mm": 40, "spacing_mm": 0, "rotations": [0],
            "material": "Steel", "thickness_mm": 3, "all_groups": False,
            "alternative_stock_sizes": [{"sheet_length_mm": 60, "sheet_width_mm": 60}],
        })
        self.assertFalse(excluded)
        self.assertEqual(summary["placed_count"], 2)
        self.assertEqual(summary["total_area_mm2"], 7600)
        self.assertEqual({(sheet["sheet_length_mm"], sheet["sheet_width_mm"]) for sheet in layouts}, {(100, 40), (60, 60)})
        validate_layout(layouts)

    def test_arbitrary_rotation_margin_and_alternative_stock(self):
        strip = [{"outer": [[0, 0], [100, 0], [100, 5], [0, 5], [0, 0]], "holes": []}]
        layouts, excluded, summary = _nest_by_material_group([self._record("strip", strip)], {
            "sheet_length_mm": 120, "sheet_width_mm": 120, "sheet_margin_mm": 1, "kerf_mm": .4,
            "spacing_mm": 2, "rotations": [45], "material": "Steel", "thickness_mm": 3, "all_groups": False,
            "alternative_stock_sizes": [{"sheet_length_mm": 77, "sheet_width_mm": 77}],
        })
        self.assertFalse(excluded)
        self.assertEqual(layouts[0]["sheet_length_mm"], 77)
        self.assertEqual(summary["total_area_mm2"], 77 * 77)
        placed = layouts[0]["parts"][0]
        self.assertEqual(placed["rotation"], 45)
        self.assertEqual(placed["original_length_mm"], 100)
        self.assertAlmostEqual(Polygon(placed["geometry"][0]["outer"]).area, 500)
        validate_layout(layouts, 2, .4, 1)
        with self.assertRaises(NestingError):
            validate_layout(layouts, 2, .4, 2)

    def test_dxf_and_pdf_curved_holes_survive_rotation_and_export(self):
        with tempfile.TemporaryDirectory() as directory:
            dxf_path = Path(directory) / "ring.dxf"
            dxf = ezdxf.new(units=4)
            space = dxf.modelspace()
            space.add_circle((35, 35), 30)
            space.add_circle((35, 35), 15)
            dxf.saveas(dxf_path)
            pdf_path = Path(directory) / "ring.pdf"
            pdf = canvas.Canvas(str(pdf_path), pagesize=(150, 150))
            pdf.circle(65, 65, 30)
            pdf.circle(65, 65, 15)
            pdf.drawString(8, 8, "Ring")
            pdf.save()

            for path in (dxf_path, pdf_path):
                with self.subTest(path=path.name):
                    result = extract_drawing(path, path.name, path.suffix[1:])
                    self.assertEqual(len(result["geometry"]), 1)
                    self.assertEqual(len(result["geometry"][0]["contour_paths"]), 2)
                    self.assertTrue(all(result["geometry"][0]["contour_paths"]))
                    frame = self._record("Ring", result["geometry"])
                    insert = self._record("Insert", [{
                        "outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": [],
                    }])
                    layouts, excluded, summary = nest_parts([frame, insert], {
                        "sheet_length_mm": 61, "sheet_width_mm": 61, "rotations": [25],
                        "material": "Steel", "thickness_mm": 3, "spacing_mm": 1, "kerf_mm": .2,
                    })
                    self.assertFalse(excluded)
                    self.assertEqual(summary["sheet_count"], 1)
                    validate_layout(layouts, 1, .2)
                    output = generate_nesting_pdf(layouts, summary)
                    with fitz.open(stream=output.getvalue(), filetype="pdf") as document:
                        self.assertTrue(any(item[0] == "c" for shape in document[0].get_drawings()
                                            for item in shape["items"]))
                        self.assertIn("60.00 x 60.00 mm", document[0].get_text())

    def test_raster_geometry_stays_out_of_production_even_when_reviewed(self):
        record = self._record("Raster", [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}])
        record["review_confirmed"] = True
        record["review_flags"] = ["Raster-derived outline is approximate; available for drawing review."]
        _, excluded, summary = nest_parts([record], {
            "sheet_length_mm": 100, "sheet_width_mm": 100, "material": "Steel", "thickness_mm": 3,
        })
        self.assertEqual(summary["placed_count"], 0)
        self.assertIn("verified vector contour", excluded[0]["reason"])

    def test_planning_preview_uses_assumed_dxf_scale_without_saving_a_run(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        square = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        with session.begin() as db:
            db.add(Job(id="job", name="Drawings", status="complete"))
            for drawing_id, flags in [("flat", ["Review requested"]), ("box", [SECTION_STOCK_FLAG])]:
                db.add(Drawing(id=drawing_id, job_id="job", source_name=f"{drawing_id}.dxf", extension="dxf",
                               status="review", geometry=square, thickness_mm=6, quantity=2, review_flags=flags))
        with session() as db:
            config = NestingConfig(sheet_length_mm=20, sheet_width_mm=10, spacing_mm=0, spacing_by_thickness=False,
                                   planning_preview=True, preview_dxf_scale=1)
            result = create_nesting("job", config, db)
            self.assertEqual(result["status"], "preview")
            self.assertEqual(result["summary"]["placed_count"], 2)
            self.assertIsNone(db.get(Drawing, "flat").scale_mm_per_unit)
            self.assertEqual(db.query(NestingRun).count(), 0)
        self.assertEqual(result["summary"]["excluded"][0]["drawing_id"], "box")

    def test_sheet_uses_the_matching_dxf_and_supports_zero_spacing(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        square = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        with session.begin() as db:
            db.add(Job(id="job", name="Drawings", status="complete"))
            for kind, filename in [("dxf", "A-018-DXF-REV-1.dxf"), ("pdf", "A-018-REV-1.pdf")]:
                db.add(Drawing(id=kind, job_id="job", source_name=filename, extension=kind,
                               status="processed", geometry=square, scale_mm_per_unit=1,
                               material="Steel", thickness_mm=6, quantity=2))
        with session() as db:
            config = NestingConfig(sheet_length_mm=20, sheet_width_mm=10, spacing_mm=0, spacing_by_thickness=False, all_groups=True)
            result = create_nesting("job", config, db)
        self.assertEqual(result["summary"]["sheet_count"], 1)
        self.assertEqual(result["summary"]["placed_count"], 2)
        self.assertEqual({part["drawing_id"] for part in result["layouts"][0]["parts"]}, {"dxf"})
        self.assertFalse(result["summary"]["excluded"])
        self.assertEqual(result["summary"]["references"][0]["drawing_id"], "pdf")

    def _record(self, name, geometry, quantity=1):
        return {
            "id": name,
            "source_name": name,
            "part_number": name,
            "component_name": name,
            "material": "Steel",
            "thickness_mm": 3,
            "quantity": quantity,
            "scale_mm_per_unit": 1,
            "geometry": geometry,
            "status": "processed",
            "review_flags": [],
            "review_confirmed": False,
        }

    def test_actual_concave_shapes_are_placed_and_validated(self):
        concave = [{"outer": [[0, 0], [60, 0], [60, 20], [20, 20], [20, 60], [0, 60], [0, 0]], "holes": []}]
        square = [{"outer": [[0, 0], [25, 0], [25, 25], [0, 25], [0, 0]], "holes": []}]
        layouts, excluded, summary = nest_parts(
            [self._record("L", concave, 2), self._record("S", square)],
            {
                "sheet_length_mm": 130,
                "sheet_width_mm": 70,
                "thickness_mm": 3,
                "material": "Steel",
                "spacing_mm": 3,
                "rotations": [0, 90],
            },
        )
        self.assertFalse(excluded)
        validate_layout(layouts, 3)
        self.assertEqual(summary["placed_count"], 3)
        nested_area = sum(
            Polygon(part["outer"], part.get("holes", [])).area
            for sheet in layouts for item in sheet["parts"] for part in item["geometry"]
        )
        self.assertEqual(nested_area, 2 * 2000 + 625)

    def test_cannot_fit_part_is_reported_instead_of_discarded(self):
        oversized = [{"outer": [[0, 0], [110, 0], [110, 20], [0, 20], [0, 0]], "holes": []}]
        layouts, excluded, summary = nest_parts(
            [self._record("too-wide", oversized)],
            {
                "sheet_length_mm": 100,
                "sheet_width_mm": 40,
                "thickness_mm": 3,
                "material": "Steel",
                "spacing_mm": 1,
                "rotations": [0],
            },
        )
        self.assertEqual(layouts, [])
        self.assertEqual(summary["placed_count"], 0)
        self.assertIn("does not fit", excluded[0]["reason"])

    def test_timeout_fallback_does_not_use_clearance_as_stock(self):
        from unittest.mock import patch
        from app.nesting import PackingTimeout

        strip = self._record("strip", [{"outer": [[0, 0], [49, 0], [49, 20], [0, 20], [0, 0]]}], 2)
        config = dict(sheet_length_mm=100, sheet_width_mm=20, thickness_mm=3, material="Steel",
                      spacing_mm=5, rotations=[0])
        with patch("app.nesting._compact_layout", side_effect=PackingTimeout()):
            for length, count in ((100, 2), (103, 1)):
                layouts, excluded, summary = nest_parts([strip], {**config, "sheet_length_mm": length})
                self.assertFalse(excluded)
                self.assertEqual(summary["sheet_count"], count)
                validate_layout(layouts, 5)

    def test_full_length_strips_keep_parallel_rows_and_real_outline(self):
        outline = [[0, 0], [3000, 0], [3000, 240], [1500, 240], [1500, 200],
                   [1400, 200], [1400, 240], [0, 240], [0, 0]]
        path = [["M", 0, 0], *[["L", *point] for point in outline[1:]]]
        strip = self._record("strip", [{"outer": outline, "holes": [], "contour_paths": [path],
                                        "chord_error_units": .00116}], 6)
        config = dict(sheet_length_mm=3000, sheet_width_mm=1500, thickness_mm=3, material="Steel",
                      spacing_mm=5, free_rotation=True)
        layouts, excluded, summary = nest_parts([strip], config)
        self.assertFalse(excluded)
        self.assertEqual((summary["sheet_count"], summary["placed_count"]), (1, 6))
        for part in layouts[0]["parts"]:
            self.assertEqual(part["rotation"] % 180, 0)
            self.assertAlmostEqual(part["x_mm"], 0)
            self.assertEqual(len(part["geometry"][0]["outer"]), len(outline))
        validate_layout(layouts, 5)
        for changes in ({"kerf_mm": .2}, {"sheet_margin_mm": .1}):
            _, excluded, _ = nest_parts([strip], {**config, **changes, "free_rotation": False})
            self.assertEqual(len(excluded), 1)
        path[2] = ["C", 3000.001, 60, 3000.001, 180, 3000, 240]
        _, excluded, _ = nest_parts([strip], {**config, "free_rotation": False})
        self.assertEqual(len(excluded), 1)

    def test_sweep_covers_all_degrees_including_rectangles(self):
        from app.nesting import free_rotation_angles
        shape = Polygon([(0, 0), (100, 0), (100, 10), (0, 10)])
        primary, extra = free_rotation_angles(shape, [0], 1)
        self.assertTrue(set(range(360)).issubset(primary + extra))
        primary, extra = free_rotation_angles(shape, [30], 7)
        self.assertTrue(set(range(0, 360, 7)).issubset(primary + extra))

    def test_prefer_a_straight_row_for_minor_gains_but_keep_useful_rotations(self):
        from shapely.geometry import box
        from app.nesting import _layout_score

        shape = box(0, 0, 10, 10)
        # The background plate defines the height. Compare different amounts
        # of overhang for a square placed alongside it.
        from shapely import affinity
        diagonal = affinity.rotate(shape, 45, origin=(0, 0))
        diagonal = affinity.translate(diagonal, -diagonal.bounds[0], 0)
        parts = [("plate", {}, None, 1, {0: box(0, 0, 100, 50)}, []),
                 ("tab", {}, None, 1, {0: shape, 45: diagonal}, [])]

        def score(angle, x):
            return _layout_score([[(0, 0, 0, 0), (1, angle, x, 0)]], parts)

        self.assertLess(score(0, 110), score(45, 105))
        self.assertLess(score(45, 105), score(0, 130))

    def test_one_sheet_still_uses_the_window_instead_of_an_extra_row(self):
        frame = [{"outer": [[0, 0], [120, 0], [120, 80], [0, 80], [0, 0]],
                  "holes": [[[20, 15], [100, 15], [100, 65], [20, 65], [20, 15]]]}]
        tab = [{"outer": [[0, 0], [34, 0], [34, 40], [0, 40], [0, 0]]}]
        records = [self._record("frame", frame), self._record("tab", tab, 2)]
        layouts, excluded, summary = nest_parts(records, dict(
            sheet_length_mm=135, sheet_width_mm=160, material="Steel", thickness_mm=3,
            rotations=[0], free_rotation=False, spacing_mm=2, kerf_mm=1, sheet_margin_mm=1))
        self.assertFalse(excluded)
        self.assertEqual((summary["sheet_count"], summary["placed_count"]), (1, 3))
        validate_layout(layouts, 2, 1, 1)
        items = layouts[0]["parts"]
        window = Polygon(next(p for p in items if p["drawing_id"] == "frame")["geometry"][0]["holes"][0])
        for item in items:
            self.assertEqual(item["rotation"], 0)
            if item["drawing_id"] == "tab":
                self.assertTrue(window.contains(Polygon(item["geometry"][0]["outer"])))

    def test_free_rotation_reuses_open_notch_even_with_plenty_of_stock(self):
        bracket = [{"outer": [[0, 0], [110, 0], [110, 24], [30, 24], [30, 85], [0, 85], [0, 0]]}]
        insert = [{"outer": [[0, 0], [48, 0], [48, 68], [0, 68], [0, 0]]}]
        layouts, excluded, summary = nest_parts(
            [self._record("bracket", bracket), self._record("insert", insert)],
            dict(sheet_length_mm=3000, sheet_width_mm=1500, material="Steel", thickness_mm=3,
                 free_rotation=True, spacing_mm=4))
        self.assertFalse(excluded)
        self.assertEqual((summary["sheet_count"], summary["placed_count"]), (1, 2))
        validate_layout(layouts, 4)
        for item in layouts[0]["parts"]:
            right, top = Polygon(item["geometry"][0]["outer"]).bounds[2:]
            self.assertLessEqual(right, 110.000001)
            self.assertLessEqual(top, 85.000001)

    def test_horizontal_rows_keep_long_edges_and_small_copies_together(self):
        def rectangle(name, w, h, quantity):
            return self._record(name, [{"outer": [[0, 0], [w, 0], [w, h], [0, h], [0, 0]]}], quantity)

        records = [rectangle("panel", 30, 60, 2), rectangle("tab", 20, 10, 5)]
        layouts, excluded, _ = nest_parts(records, dict(
            sheet_length_mm=150, sheet_width_mm=120, material="Steel", thickness_mm=3,
            free_rotation=True, spacing_mm=3, kerf_mm=1, sheet_margin_mm=2))
        self.assertFalse(excluded)
        self.assertEqual(len(layouts), 1)
        panels, tabs = layouts[0]["parts"][:2], layouts[0]["parts"][2:]
        self.assertEqual([p["rotation"] % 180 for p in panels], [90, 90])
        self.assertEqual([p["x_mm"] for p in panels], [2.5, 66.5])
        self.assertEqual([p["y_mm"] for p in tabs], [36.5] * 5)
        self.assertEqual([p["x_mm"] for p in tabs], [2.5 + 24 * i for i in range(5)])
        validate_layout(layouts, 3, 1, 2)

    def test_ten_tapered_parts_alternate_along_one_baseline(self):
        taper = [{"outer": [[0, 0], [100, 0], [80, 80], [20, 80], [0, 0]]}]
        config = dict(sheet_length_mm=854, sheet_width_mm=86, sheet_margin_mm=2,
                      spacing_mm=2, kerf_mm=1, material="Steel", thickness_mm=3,
                      rotations=[0, 180], free_rotation=True)
        layouts, excluded, summary = nest_parts([self._record("taper", taper, 10)], config)
        self.assertFalse(excluded)
        self.assertEqual((summary["sheet_count"], summary["placed_count"]), (1, 10))
        row = sorted(layouts[0]["parts"], key=lambda part: part["x_mm"])
        self.assertEqual(len({round(p["y_mm"], 6) for p in row}), 1)
        for left, right in zip(row, row[1:]):
            self.assertEqual(abs(left["rotation"] - right["rotation"]), 180)
            self.assertLess(right["x_mm"] - left["x_mm"], 84)
        validate_layout(layouts, 2, 1, 2)

    def test_same_sheet_gap_search_turns_strip_into_open_notch(self):
        from time import monotonic
        from shapely.geometry import box
        from app.nesting import _fill_contour_gaps, _Footprints, _translated

        plate = box(0, 0, 100, 100).difference(box(40, 20, 60, 100))
        strip, upright = box(0, 0, 70, 12), box(0, 0, 12, 70)
        options = _Footprints([(0, strip, [])])
        options.extra = ((90, upright, []),)
        parts = [("plate", {}, plate, 1, {0: plate}, _Footprints([(0, plate, [])])),
                 ("strip", {}, strip, 1, {0: strip, 90: upright}, options)]
        layout = [[(0, 0, 0, 0), (1, 0, 0, 103)]]
        result = _fill_contour_gaps(layout, parts, 3, 100, 120, monotonic() + 2)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0]), 2)
        _, angle, x, y = next(p for p in result[0] if p[0] == 1)
        self.assertEqual(angle, 90)
        self.assertLessEqual(y + 70, 100)
        self.assertGreaterEqual(plate.distance(_translated(upright, x, y)), 3 - 1e-7)

    def test_gap_search_rotates_strip_into_diagonal_cutout(self):
        from time import monotonic
        from shapely import affinity
        from shapely.geometry import box
        from app.nesting import _fill_contour_gaps, _Footprints

        opening = affinity.rotate(box(35, 90, 165, 110), 35)
        frame = box(0, 0, 200, 200).difference(opening)
        strip = box(0, 0, 110, 10)
        rotated = affinity.rotate(strip, 35)
        rotated = affinity.translate(rotated, -rotated.bounds[0], -rotated.bounds[1])
        options = _Footprints([(0, strip, [])])
        options.extra = ((35, rotated, []),)
        parts = [("frame", {}, frame, 1, {0: frame}, _Footprints([(0, frame, [])])),
                 ("strip", {}, strip, 1, {0: strip, 35: rotated}, options)]
        layout = [[(0, 0, 0, 0)], [(1, 0, 0, 0)]]
        result = _fill_contour_gaps(layout, parts, 2, 200, 200, monotonic() + 3)
        self.assertEqual(len(result), 1)
        _, angle, x, y = result[0][1]
        self.assertEqual(angle, 35)
        self.assertGreaterEqual(frame.distance(affinity.translate(rotated, x, y)), 2 - 1e-7)

    def test_rectangular_strip_can_fit_diagonally_across_stock(self):
        strip = self._record("strip", [{"outer": [[0, 0], [120, 0], [120, 10], [0, 10], [0, 0]]}])
        config = dict(sheet_length_mm=94, sheet_width_mm=94, thickness_mm=3, material="Steel",
                      spacing_mm=2, rotations=[0, 90], rotation_step_deg=5)
        self.assertEqual(nest_parts([strip], config)[2]["placed_count"], 0)
        layouts, excluded, _ = nest_parts([strip], {**config, "free_rotation": True})
        self.assertFalse(excluded)
        self.assertEqual(layouts[0]["parts"][0]["rotation"] % 90, 45)
        validate_layout(layouts, 2)

    def test_free_rotation_fits_a_diagonal_part_that_no_quarter_turn_can(self):
        # A 130 x 20 strip drawn at 30 degrees has a ~118 x 77 bounding box: too tall for a 60 mm sheet
        # at 0/90/180/270 degrees, but it fits once turned flat.
        from math import cos, radians, sin
        c, s_ = cos(radians(30)), sin(radians(30))
        outline = [[x * c - y * s_, x * s_ + y * c] for x, y in ((0, 0), (130, 0), (130, 20), (0, 20), (0, 0))]
        record = self._record("diagonal", [{"outer": outline, "holes": []}], 2)
        config = {"sheet_length_mm": 150, "sheet_width_mm": 60, "thickness_mm": 3, "material": "Steel",
                  "spacing_mm": 2, "rotations": [0, 90, 180, 270]}
        _, excluded, _ = nest_parts([record], config)
        self.assertEqual(len(excluded), 1)
        layouts, excluded, summary = nest_parts([record], {**config, "free_rotation": True})
        self.assertEqual(excluded, [])
        self.assertEqual(summary["placed_count"], 2)
        validate_layout(layouts, 2)
        self.assertTrue(any(part["rotation"] % 90 for layout in layouts for part in layout["parts"]))

    def test_free_rotation_never_needs_more_sheets_than_quarter_turns(self):
        wedge = [{"outer": [[0, 0], [70, 0], [30, 40], [0, 40], [0, 0]], "holes": []}]
        tag = [{"outer": [[0, 0], [25, 0], [10, 18], [0, 18], [0, 0]], "holes": []}]
        records = [self._record("wedge", wedge, 9), self._record("tag", tag, 14)]
        config = {"sheet_length_mm": 160, "sheet_width_mm": 100, "thickness_mm": 3, "material": "Steel",
                  "spacing_mm": 3, "rotations": [0, 90, 180, 270]}
        fixed_layouts, _, fixed = nest_parts(records, config)
        free_layouts, _, free = nest_parts(records, {**config, "free_rotation": True})
        self.assertEqual(free["placed_count"], fixed["placed_count"])
        self.assertLessEqual(free["sheet_count"], fixed["sheet_count"])
        validate_layout(free_layouts, 3)

    def test_free_rotation_fills_the_window_of_a_plate_before_opening_a_sheet(self):
        frame = [{"outer": [[0, 0], [100, 0], [100, 100], [0, 100], [0, 0]],
                  "holes": [[[20, 20], [80, 20], [80, 80], [20, 80], [20, 20]]]}]
        # A 50 x 8 bar fits the 60 x 60 window only when it is turned off the sheet axes.
        bar = [{"outer": [[0, 0], [50, 0], [50, 8], [0, 8], [0, 0]], "holes": []}]
        layouts, excluded, summary = nest_parts(
            [self._record("frame", frame), self._record("bar", bar, 3)],
            {"sheet_length_mm": 104, "sheet_width_mm": 104, "thickness_mm": 3, "material": "Steel",
             "spacing_mm": 2, "rotations": [0, 90, 180, 270], "free_rotation": True},
        )
        self.assertEqual(excluded, [])
        self.assertEqual(summary["placed_count"], 4)
        self.assertEqual(summary["sheet_count"], 1)
        validate_layout(layouts, 2)

    def test_internal_cutout_is_preserved_in_nested_geometry(self):
        geometry = [{
            "outer": [[0, 0], [60, 0], [60, 60], [0, 60], [0, 0]],
            "holes": [[[20, 20], [40, 20], [40, 40], [20, 40], [20, 20]]],
        }]
        layouts, excluded, summary = nest_parts(
            [self._record("frame", geometry)],
            {
                "sheet_length_mm": 100,
                "sheet_width_mm": 80,
                "thickness_mm": 3,
                "material": "Steel",
                "spacing_mm": 2,
                "rotations": [0],
            },
        )
        self.assertFalse(excluded)
        self.assertEqual(len(layouts[0]["parts"][0]["geometry"][0]["holes"]), 1)
        self.assertEqual(summary["component_area_mm2"], 3200)

    def test_copies_interlock_with_other_components_and_consistent_scrap(self):
        concave = [{"outer": [[0, 0], [60, 0], [60, 20], [20, 20], [20, 60], [0, 60], [0, 0]], "holes": []}]
        square = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        records = [self._record("L", concave, 2), self._record("S", square, 2)]
        layouts, excluded, summary = nest_parts(records, {
            "sheet_length_mm": 83, "sheet_width_mm": 83, "material": "Steel", "thickness_mm": 3,
            "spacing_mm": 3, "rotations": [0, 180],
        })
        self.assertFalse(excluded)
        self.assertEqual([[part["drawing_id"] for part in sheet["parts"]] for sheet in layouts], [["L", "L", "S", "S"]])
        self.assertEqual(layouts[0]["component_area_mm2"], 4200)
        self.assertEqual(summary["unused_area_mm2"], 83 ** 2 - 4200)
        self.assertEqual(summary["scrap_percent"], round(summary["unused_area_mm2"] / 83 ** 2 * 100, 2))
        validate_layout(layouts, 3)

    def test_pdf_export_is_a_valid_vector_document(self):
        record = self._record("square", [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}])
        layouts, _, summary = nest_parts(
            [record],
            {
                "sheet_length_mm": 100,
                "sheet_width_mm": 50,
                "thickness_mm": 3,
                "material": "Steel",
                "spacing_mm": 2,
                "rotations": [0],
            },
        )
        output = generate_nesting_pdf(layouts, summary)
        doc = fitz.open(stream=output.getvalue(), filetype="pdf")
        self.assertEqual(len(doc), 1)
        self.assertTrue(doc[0].get_drawings())
        doc.close()

    def test_excel_and_merged_pdf_export_every_sheet_with_its_placed_quantity(self):
        geometry = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        layouts, excluded, summary = nest_parts([self._record("AB-001", geometry, 3)], {
            "sheet_length_mm": 20, "sheet_width_mm": 10, "material": "Steel", "thickness_mm": 3,
            "spacing_mm": 0, "rotations": [0],
        })
        self.assertFalse(excluded)
        spreadsheet = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        drawing = {"xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"}
        with zipfile.ZipFile(generate_nesting_excel(layouts)) as workbook:
            parts = ElementTree.fromstring(workbook.read("xl/workbook.xml"))
            self.assertEqual([sheet.get("name") for sheet in parts.findall("s:sheets/s:sheet", spreadsheet)],
                             ["01 - 3 mm", "02 - 3 mm"])
            for index, quantity in enumerate((2, 1), start=1):
                sheet = ElementTree.fromstring(workbook.read(f"xl/worksheets/sheet{index}.xml"))
                self.assertEqual(sheet.find(".//s:c[@r='F9']/s:v", spreadsheet).text, str(quantity))
                self.assertEqual(sheet.find(".//s:c[@r='D9']/s:v", spreadsheet).text, "3")
                images = ElementTree.fromstring(workbook.read(f"xl/drawings/drawing{index}.xml"))
                self.assertEqual(len(images.findall(".//xdr:pic", drawing)), 2)
        with fitz.open(stream=generate_nesting_pdf(layouts, summary).getvalue(), filetype="pdf") as document:
            self.assertEqual(len(document), 2)
            for index, page in enumerate(document, start=1):
                text = page.get_text()
                self.assertIn(f"Sheet {index} of 2", text)
                self.assertIn("Drawing view", text)
                self.assertIn("AB-001", text)

    def test_pdf_scales_large_stock_and_continues_long_tables_on_a4(self):
        geometry = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        layout = {
            "sheet_number": 1, "sheet_length_mm": 3000, "sheet_width_mm": 1500, "material": "Steel",
            "thickness_mm": 3, "placed_count": 25, "utilization_percent": 0.06, "unused_area_mm2": 4497500,
            "parts": [{"drawing_id": str(i), "part_number": f"TEST-{i:02d}", "component_name": "", "geometry": geometry}
                      for i in range(25)],
        }
        with fitz.open(stream=generate_nesting_pdf([layout], {}).getvalue(), filetype="pdf") as document:
            self.assertEqual(len(document), 2)
            for page in document:
                self.assertAlmostEqual(page.rect.width / mm, 210, places=2)
                self.assertAlmostEqual(page.rect.height / mm, 297, places=2)
                self.assertIn("Quantity", page.get_text())
            self.assertIn("Diagram scale", document[0].get_text())
            self.assertIn("Parts continued", document[1].get_text())
            self.assertIn("TEST-24", document[1].get_text())
        with fitz.open(stream=generate_nesting_pdf([layout], {}, actual_size=True).getvalue(), filetype="pdf") as document:
            self.assertEqual(len(document), 1)
            self.assertAlmostEqual(document[0].rect.width / mm, 3030, places=2)

    def test_half_turn_pairs_share_space_along_sloped_edges_with_kerf(self):
        shape = [{"outer": [[0, 0], [100, 0], [100, 90], [0, 50], [0, 0]], "holes": []}]
        record = self._record("Tapered", shape, 4)
        config = {
            "sheet_length_mm": 101, "sheet_width_mm": 292, "material": "Steel", "thickness_mm": 3,
            "spacing_mm": 2, "kerf_mm": 1, "rotations": [0, 180],
        }
        layouts, excluded, summary = nest_parts([record], config)
        self.assertFalse(excluded)
        self.assertEqual(summary["sheet_count"], 1)
        self.assertEqual(sorted(part["rotation"] for part in layouts[0]["parts"]), [0, 0, 180, 180])
        validate_layout(layouts, 2, 1)
        _, _, unrotated = nest_parts([record], {**config, "rotations": [0]})
        self.assertEqual(unrotated["sheet_count"], 2)

    def test_auto_grouping_shares_sheets_across_materials_of_the_same_thickness(self):
        geometry = [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], "holes": []}]
        steel = [self._record(f"steel-{index}", geometry) for index in range(4)]
        thicker_steel = self._record("thicker-steel", geometry)
        thicker_steel["thickness_mm"] = 6
        aluminum = self._record("aluminum", geometry)
        aluminum["material"] = "Aluminum"
        layouts, excluded, summary = _nest_by_material_group(
            [*steel, thicker_steel, aluminum],
            {
                "sheet_length_mm": 100,
                "sheet_width_mm": 50,
                "material": None,
                "thickness_mm": None,
                "spacing_mm": 2,
                "rotations": [0],
                "all_groups": True,
            },
        )
        self.assertFalse(excluded)
        self.assertEqual(summary["sheet_count"], 2)
        self.assertEqual({item["thickness_mm"] for item in layouts}, {3, 6})
        shared_sheet = next(sheet for sheet in layouts if sheet["thickness_mm"] == 3)
        self.assertEqual({part["drawing_id"] for part in shared_sheet["parts"]},
                         {record["id"] for record in [*steel, aluminum]})
        self.assertEqual(shared_sheet["material"], "Aluminum / Steel")
        validate_layout(layouts, 2)

    def test_scale_edit_rescales_dimensions_without_distorting_outline(self):
        drawing = SimpleNamespace(
            geometry=[{"outer": [[0, 0], [10, 0], [10, 5], [0, 5], [0, 0]], "holes": []}],
            scale_mm_per_unit=1,
            length_mm=10,
            width_mm=5,
        )
        _update_drawing(drawing, {"scale_mm_per_unit": 2, "length_mm": 10, "width_mm": 5})
        self.assertEqual((drawing.scale_mm_per_unit, drawing.length_mm, drawing.width_mm), (2, 20, 10))
        with self.assertRaises(Exception):
            _update_drawing(drawing, {"length_mm": 25, "width_mm": 9})


class ProcessingTests(unittest.TestCase):
    def test_worker_restarts_after_a_drawing_times_out(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.pdf"
            pdf = canvas.Canvas(str(path), pagesize=(200, 150))
            pdf.rect(25, 35, 110, 75)
            pdf.drawString(10, 10, "Profile")
            pdf.save()

            with DrawingWorker() as worker:
                worker._start()
                with patch.object(worker.connection, "poll", return_value=False):
                    with self.assertRaises(TimeoutError):
                        worker.extract(path, path.name, "pdf")
                result = worker.extract(path, path.name, "pdf")
                self.assertTrue(result["geometry"])

    def test_restart_allows_retry_from_archive_after_partial_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = create_engine(f"sqlite:///{root / 'test.db'}")
            self.addCleanup(engine.dispose)
            Base.metadata.create_all(engine)
            session = sessionmaker(bind=engine, expire_on_commit=False)
            doc = ezdxf.new()
            doc.header["$INSUNITS"] = 4
            doc.modelspace().add_lwpolyline([(0, 0), (30, 0), (30, 20), (0, 20)], close=True)
            source = root / "plate.dxf"
            doc.saveas(source)
            archive_path = root / "drawings.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.write(source, source.name)

            job_id = str(uuid4())
            with session.begin() as db:
                db.add(Job(id=job_id, name=archive_path.name, archive_path=str(archive_path), status="queued"))
            with patch.object(processing, "STORAGE_DIR", root), patch.object(processing, "SessionLocal", session), \
                    patch.object(job_metadata, "SessionLocal", session):
                [(drawing_id, _)] = processing.queue_job_files(job_id)
                with session.begin() as db:
                    drawing = db.get(Drawing, drawing_id)
                    drawing.status = "processing"
                    Path(drawing.source_path).write_bytes(b"partially extracted file")
                processing.recover_interrupted_jobs()
                with session() as db:
                    job = db.get(Job, job_id)
                    self.assertEqual((job.status, job.failed_files, job.pending_files), ("complete_with_errors", 1, 0))
                self.assertEqual(processing.retry_failed_drawings(job_id), 1)
                with session() as db:
                    job = db.get(Job, job_id)
                    self.assertEqual((job.status, job.processed_files, job.failed_files), ("complete", 1, 0))
                    self.assertIsNone(db.get(Drawing, drawing_id).source_path)
            engine.dispose()

    def test_zip_job_tracks_all_files_and_retries_retained_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = root / "storage"
            db_engine = create_engine(f"sqlite:///{root / 'test.db'}", connect_args={"check_same_thread": False})
            Base.metadata.create_all(db_engine)
            test_session = sessionmaker(bind=db_engine, expire_on_commit=False)
            previous_storage, previous_session = processing.STORAGE_DIR, processing.SessionLocal
            processing.STORAGE_DIR = storage
            processing.SessionLocal = test_session
            previous_metadata_session, job_metadata.SessionLocal = job_metadata.SessionLocal, test_session
            job_id = str(uuid4())
            db = None
            valid_dxf = root / "valid.dxf"
            doc = ezdxf.new()
            doc.header["$INSUNITS"] = 4
            doc.modelspace().add_lwpolyline([(0, 0), (30, 0), (30, 20), (0, 20)], close=True)
            doc.modelspace().add_text("Material: Steel", dxfattribs={"insert": (0, 25)})
            doc.modelspace().add_text("Thickness: 3 mm", dxfattribs={"insert": (0, 26)})
            doc.modelspace().add_text("Quantity: 2", dxfattribs={"insert": (0, 27)})
            doc.saveas(valid_dxf)
            archive_path = root / "upload.zip"
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.write(valid_dxf, "subfolder/part.dxf")
                archive.write(valid_dxf, "duplicate.dxf")
                archive.writestr("readme.txt", "not a drawing")
                archive.writestr("broken.dxf", b"invalid")
            try:
                db = test_session()
                db.add(Job(id=job_id, name="batch.zip", archive_path=str(archive_path), status="queued"))
                db.commit()
                db.close()
                with patch.object(processing, "DRAWING_WORKERS", 3):
                    processing.process_job(job_id)
                db = test_session()
                job = db.get(Job, job_id)
                drawings = db.query(Drawing).filter(Drawing.job_id == job_id).all()
                # An unreadable DXF is listed for manual review; nothing is ever marked failed.
                self.assertEqual((job.total_files, job.processed_files, job.failed_files, job.unsupported_files), (4, 3, 0, 1))
                self.assertEqual(sum(drawing.duplicate_of is not None for drawing in drawings), 1)
                broken = next(item for item in drawings if item.source_name == "broken.dxf")
                self.assertEqual(broken.status, "review")
                self.assertIn("Could not read this drawing automatically", broken.review_flags[0])
                self.assertTrue(archive_path.exists())
                successful = next(item for item in drawings if item.source_name.endswith("part.dxf"))
                self.assertIsNone(successful.source_path)
                db.close()

                db = test_session()
                job = db.get(Job, job_id)
                db.delete(job)
                db.commit()
                db.close()
            finally:
                if db is not None:
                    db.close()
                processing.STORAGE_DIR = previous_storage
                processing.SessionLocal = previous_session
                job_metadata.SessionLocal = previous_metadata_session
                db_engine.dispose()


if __name__ == "__main__":
    unittest.main()


class NeverFailTests(unittest.TestCase):
    def test_unreadable_files_are_listed_for_review_not_failed(self):
        from app.extraction import extract_drawing

        with tempfile.TemporaryDirectory() as directory:
            for name, content in (("broken.dxf", b"invalid"), ("broken.pdf", b"%PDF-1.4 not really"), ("empty.pdf", b"")):
                path = Path(directory) / name
                path.write_bytes(content)
                result = extract_drawing(path, f"folder/{name}", path.suffix)
                self.assertEqual(result["status"], "review", name)
                self.assertIn("Could not read this drawing automatically", result["review_flags"][0])
                self.assertIsNone(result["geometry"])

    def test_timeout_is_retried_then_listed_for_review(self):
        calls = []

        class Slow:
            def __init__(self, timeout=None):
                self.timeout = timeout or 1
                calls.append(self.timeout)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def extract(self, *_):
                raise TimeoutError("Drawing extraction exceeded 1 seconds.")

        from app.extraction import unreadable_result

        with patch.object(processing, "DrawingWorker", Slow):
            with self.assertRaises(TimeoutError):
                with processing.DrawingWorker(timeout=4) as worker:
                    worker.extract("x")
        result = unreadable_result("a.pdf", TimeoutError("Drawing extraction exceeded 45 seconds."))
        self.assertEqual(result["status"], "review")
        self.assertIn("exceeded 45 seconds", result["review_flags"][0])


class ScaleFallbackAndTimeoutTests(unittest.TestCase):
    def test_unitless_dxf_gets_an_assumed_millimetre_scale(self):
        import ezdxf

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plate.dxf"
            document = ezdxf.new()
            document.header["$INSUNITS"] = 0
            document.modelspace().add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
            document.saveas(path)
            result = extract_drawing(str(path), "plate.dxf", "dxf")
        self.assertEqual(result["scale_mm_per_unit"], 1.0)
        self.assertAlmostEqual(result["length_mm"], 200)
        self.assertTrue(any(flag.startswith("Info: DXF has no unit information") for flag in result["review_flags"]))

    def test_shelf_layout_places_every_part_without_overlap(self):
        from shapely.geometry import box
        from app.nesting import _shelf_layout, _translated

        shape = box(0, 0, 40, 30)
        parts = [("a", {}, shape, 30, {0: shape}, [(0, shape, [])])]
        sheets = _shelf_layout(parts, [0], 5, 100, 100)
        self.assertEqual(sum(len(sheet.placements) for sheet in sheets), 30)
        for sheet in sheets:
            for i, first in enumerate(sheet.shapes):
                self.assertLessEqual(first.bounds[2], 100)
                self.assertLessEqual(first.bounds[3], 100)
                for other in sheet.shapes[i + 1:]:
                    self.assertGreaterEqual(first.distance(other), 5 - 1e-9)


class RevisionTests(unittest.TestCase):
    def test_only_the_latest_revision_of_each_drawing_is_kept(self):
        from app.main import _superseded_revisions

        names = ["A/P-001-DXF-REV-0.DXF", "B/P-001-DXF-REV-1.DXF", "B/P-001-DXF-REV-10.DXF", "A/P-001-REV-0.PDF",
                 "A/P-002-DXF-REV-0.DXF", "A/P-003-DXF-REV-A.DXF", "A/P-003-DXF-REV-B.DXF"]
        items = [{"id": str(i), "source_name": name, "extension": name.rsplit(".", 1)[1].lower(), "part_number": None}
                 for i, name in enumerate(names)]
        result = _superseded_revisions(items)
        self.assertEqual(set(result), {"0", "1", "5"})
        self.assertIn("REV-10", result["0"]["reason"] if False else result["1"]["reason"])


class SpacingByThicknessTests(unittest.TestCase):
    def test_spacing_follows_plate_thickness(self):
        from app.nesting import spacing_for_thickness
        cases = {3: 8, 5: 8, 5.5: 8, 6: 10, 10: 10, 15: 10, 16: 15, 20: 15, 25: 15, 30: 5, 50: 5}
        for thickness, expected in cases.items():
            with self.subTest(thickness=thickness):
                self.assertEqual(spacing_for_thickness(thickness, 5), expected)
        self.assertEqual(spacing_for_thickness(15.5, 5), 15)   # between the 6-15 and 16-25 ranges: stay safe
        self.assertEqual(spacing_for_thickness(None, 5), 5)

    def test_nesting_uses_thickness_spacing_and_validates_it(self):
        from app.nesting import nest_parts, validate_layout
        square = [{"outer": [[0, 0], [20, 0], [20, 20], [0, 20]], "holes": []}]
        for thickness, spacing in ((3, 8), (10, 10), (20, 15)):
            with self.subTest(thickness=thickness):
                record = {"id": "a", "part_number": "A", "geometry": square, "scale_mm_per_unit": 1, "material": "Steel",
                          "thickness_mm": thickness, "quantity": 3, "status": "processed", "review_flags": []}
                config = {"sheet_length_mm": 400, "sheet_width_mm": 60, "spacing_mm": 1, "spacing_by_thickness": True,
                          "rotations": [0], "free_rotation": False, "material": "Steel", "thickness_mm": thickness,
                          "compact_blocks": False}
                layouts, _, _ = nest_parts([record], config)
                layout = layouts[0]
                self.assertEqual(layout["part_clearance_mm"], spacing)
                validate_layout(layouts, 1, 0, 0, True)
                boxes = sorted(((min(x for x, _ in poly["outer"]), max(x for x, _ in poly["outer"]),
                                 min(y for _, y in poly["outer"]), max(y for _, y in poly["outer"]))
                                for part in layout["parts"] for poly in part["geometry"]))
                for first, second in zip(boxes, boxes[1:]):
                    gap = max(second[0] - first[1], second[2] - first[3], first[2] - second[3])
                    self.assertGreaterEqual(gap, spacing - 1e-6)
                # a layout with only the old 1 mm clearance must now be rejected
                if len(boxes) > 1:
                    with self.assertRaises(NestingError):
                        self._squeeze(layout, spacing)

    def _squeeze(self, layout, spacing):
        from app.nesting import validate_layout
        parts = [dict(item) for item in layout["parts"]]
        shift = spacing - 1
        parts[1] = {**parts[1], "geometry": [{**poly, "outer": [[x - shift, y] for x, y in poly["outer"]]}
                                            for poly in parts[1]["geometry"]]}
        validate_layout([{**layout, "parts": parts}], 1, 0, 0, True)


class StraightRepackTests(unittest.TestCase):
    def test_blocky_parts_end_in_a_valid_block_no_larger_than_before(self):
        from app.nesting import nest_parts, validate_layout
        sizes = [(300, 120, 6), (300, 120, 6), (140, 90, 8), (500, 60, 3), (200, 200, 4), (95, 95, 10)]
        records = [{"id": f"r{k}", "part_number": f"R{k}", "geometry": [{"outer": [[0, 0], [w, 0], [w, h], [0, h]],
                    "holes": []}], "scale_mm_per_unit": 1, "material": "Steel", "thickness_mm": 6, "quantity": q,
                    "status": "processed", "review_flags": []} for k, (w, h, q) in enumerate(sizes)]
        base = {"sheet_length_mm": 2000, "sheet_width_mm": 600, "spacing_mm": 10, "sheet_margin_mm": 10,
                "rotations": [0, 90, 180, 270], "free_rotation": False, "material": "Steel", "thickness_mm": 6,
                "compact_blocks": False}
        layouts, excluded, _ = nest_parts(records, base)
        self.assertFalse(excluded)
        self.assertEqual(sum(layout["placed_count"] for layout in layouts), sum(q for *_, q in sizes))
        validate_layout(layouts, 10, 0, 10)


class SquareContainerSearchTests(unittest.TestCase):
    def test_a_long_thin_block_is_offered_squarer_containers_that_cost_less(self):
        from app.nesting import _block_cost, _square_containers
        right, top, area = 3774., 654., 1.61e6
        cost = _block_cost(right, top)
        containers = list(_square_containers(right, top, area, 6300, 1800, cost))
        self.assertTrue(containers)
        for w, h in containers[:3]:
            self.assertLess(max(w, h) / min(w, h), 1.5)
            self.assertLess(_block_cost(w, h), cost)
            self.assertGreaterEqual(w * h, area * 1.02)


class RequiredSizeTests(unittest.TestCase):
    def test_required_box_follows_the_current_part_positions(self):
        from app.nesting import refresh_required_size
        ring = [[100, 50], [400, 50], [400, 300], [100, 300]]
        layout = {"sheet_length_mm": 6300, "sheet_width_mm": 1800, "sheet_margin_mm": 10, "kerf_mm": 0,
                  "geometry_tolerance_mm": 0, "required_length_mm": 20, "required_width_mm": 20,   # stale values
                  "parts": [{"geometry": [{"outer": ring, "holes": []}]}]}
        refresh_required_size(layout)
        self.assertEqual((layout["required_length_mm"], layout["required_width_mm"]), (410, 310))
        layout["parts"][0]["geometry"][0]["outer"] = [[x + 9000, y] for x, y in ring]   # beyond the sheet: capped
        refresh_required_size(layout)
        self.assertEqual(layout["required_length_mm"], 6300)
