import unittest
from time import monotonic

from app import nesting
from app.nesting import nest_parts, validate_layout


def plate(drawing_id, length, width, quantity):
    outer = [[0, 0], [length, 0], [length, width], [0, width], [0, 0]]
    return {"id": drawing_id, "source_name": f"{drawing_id}.dxf", "part_number": drawing_id, "material": "Steel",
            "thickness_mm": 6, "quantity": quantity, "scale_mm_per_unit": 1.0, "geometry": [{"outer": outer, "holes": []}],
            "length_mm": length, "width_mm": width}


CONFIG = dict(sheet_length_mm=3000, sheet_width_mm=1500, spacing_mm=5, kerf_mm=0, sheet_margin_mm=0,
              rotations=[0, 90, 180, 270], free_rotation=False, material=None, thickness_mm=6)


class TightenTests(unittest.TestCase):
    def nest(self, records):
        return nest_parts(records, dict(CONFIG, _deadline=monotonic() + 30))

    def test_loose_sheet_is_squeezed_into_a_compact_block(self):
        layouts, excluded, summary = self.nest([plate("A", 1000, 200, 6), plate("B", 400, 300, 4)])
        self.assertEqual(excluded, [])
        self.assertEqual(summary["placed_count"], 10)
        validate_layout(layouts, 5, 0, 0)
        right = max(c[0] for p in layouts[0]["parts"] for poly in p["geometry"] for c in poly["outer"])
        top = max(c[1] for p in layouts[0]["parts"] for poly in p["geometry"] for c in poly["outer"])
        area = summary["component_area_mm2"]
        self.assertGreater(area / (right * top), .8)

    def test_squeeze_never_returns_an_invalid_or_larger_sheet(self):
        records = [plate("A", 700, 300, 5), plate("B", 450, 450, 4), plate("C", 300, 120, 7)]
        layouts, _, summary = self.nest(records)
        validate_layout(layouts, 5, 0, 0)
        self.assertEqual(summary["placed_count"], 16)
        self.assertEqual(summary["sheet_count"], 1)

    def test_squeeze_does_not_move_parts_outside_the_original_sheet(self):
        records = [plate("A", 1400, 700, 2), plate("B", 600, 500, 3)]
        layouts, _, _ = self.nest(records)
        for layout in layouts:
            for part in layout["parts"]:
                for poly in part["geometry"]:
                    for x, y in poly["outer"]:
                        self.assertTrue(-1e-6 <= x <= 3000 + 1e-6 and -1e-6 <= y <= 1500 + 1e-6)

    def test_full_sheets_are_not_squeezed(self):
        parts = [(0, 0, 0, 0)]
        self.assertFalse(nesting._is_loose(parts[:1], [], 1))


if __name__ == "__main__":
    unittest.main()
