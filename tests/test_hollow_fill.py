import unittest
from unittest.mock import patch

from shapely.geometry import Polygon, box
from shapely.prepared import prep

import app.nesting as nesting
from app.nesting import PackedSheet, _enclosed_voids, _gravity_spot, nest_parts, validate_layout


def _record(name, outer, holes, quantity):
    return {"id": name, "part_number": name, "source_name": name, "component_name": name,
            "status": "processed", "material": "E250", "thickness_mm": 8, "quantity": quantity,
            "scale_mm_per_unit": 1, "review_flags": [], "review_confirmed": True,
            "geometry": [{"outer": outer, "holes": holes}]}


def _rectangle(x, y, w, h):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h], [x, y]]


class HollowFillTests(unittest.TestCase):
    def test_enclosed_voids_find_cutouts_and_gaps_between_parts(self):
        plate = Polygon(_rectangle(0, 0, 100, 100), [_rectangle(30, 30, 40, 40)])
        voids = _enclosed_voids([plate], 5)
        self.assertEqual(len(voids), 1)
        self.assertAlmostEqual(voids[0].area, 30 * 30, delta=1)
        ring = [box(0, 0, 100, 20), box(0, 80, 100, 100), box(0, 20, 20, 80), box(80, 20, 100, 80)]
        self.assertEqual(len(_enclosed_voids(ring, 5)), 1)
        self.assertEqual(_enclosed_voids([box(0, 0, 100, 100)], 5), [])

    def test_small_parts_go_inside_the_cutout_of_big_plates(self):
        big = _record("BIG", _rectangle(0, 0, 1000, 1000), [_rectangle(200, 200, 600, 600)], 2)
        small = _record("SMALL", _rectangle(0, 0, 100, 100), [], 20)
        layouts, excluded, summary = nest_parts([big, small], {
            "sheet_length_mm": 2600, "sheet_width_mm": 1500, "thickness_mm": 8, "material": None,
            "spacing_mm": 5, "kerf_mm": 0, "sheet_margin_mm": 0, "rotations": [0, 90, 180, 270],
        })
        self.assertFalse(excluded)
        self.assertEqual(summary["placed_count"], 22)
        plates = [Polygon(_rectangle(p["x_mm"] + 200, p["y_mm"] + 200, 600, 600))
                  for layout in layouts for p in layout["parts"] if p["part_number"] == "BIG"]
        smalls = [p for layout in layouts for p in layout["parts"] if p["part_number"] == "SMALL"]
        for part in smalls:
            shape = Polygon(_rectangle(part["x_mm"], part["y_mm"], 100, 100))
            self.assertTrue(any(plate.covers(shape) for plate in plates), part)
        validate_layout(layouts, spacing_mm=5)  # raises if any outline overlaps or breaks clearance


    def test_open_recess_of_a_u_shaped_part_is_a_space_for_small_parts(self):
        channel = Polygon([[0, 0], [300, 0], [300, 150], [288, 150], [288, 60], [250, 25], [50, 25], [12, 60],
                           [12, 150], [0, 150]])
        voids = _enclosed_voids([channel], 5)
        self.assertTrue(any(void.area > 100 * 60 for void in voids))

    def test_parts_in_a_row_above_a_u_shaped_part_move_into_its_recess(self):
        channel = _record("U", [[0, 0], [300, 0], [300, 150], [288, 150], [288, 60], [250, 25], [50, 25],
                                [12, 60], [12, 150], [0, 150], [0, 0]], [], 1)
        triangle = _record("TRI", [[0, 0], [50, 0], [25, 40], [0, 0]], [], 4)
        pentagon = _record("PENT", [[0, 0], [50, 0], [50, 25], [25, 45], [0, 25], [0, 0]], [], 4)
        original = nesting._pack_best

        def row_above(parts, fallback, clearance, length, width, deadline):
            _, used = original(parts, fallback, clearance, length, width, deadline)
            index = {part[0]: i for i, part in enumerate(used)}
            layout = [(index["U"], 0, 0., 0.)]
            for n, name in enumerate(["PENT"] * 4 + ["TRI"] * 4):
                layout.append((index[name], 0, 60. * n, 170.))
            return [layout], used

        config = {"sheet_length_mm": 2600, "sheet_width_mm": 1500, "thickness_mm": 8, "material": None,
                  "spacing_mm": 5, "kerf_mm": 0, "sheet_margin_mm": 0, "rotations": [0, 90, 180, 270]}
        with patch.object(nesting, "_pack_best", row_above):
            layouts, excluded, summary = nest_parts([channel, triangle, pentagon], config)
        self.assertEqual(summary["placed_count"], 9)
        points = [point for part in layouts[0]["parts"] for g in part["geometry"] for point in g["outer"]]
        self.assertLessEqual(max(y for _, y in points), 150 + 1e-6)
        validate_layout(layouts, spacing_mm=5)


    def test_parts_settle_into_the_lower_left_corner_of_a_space(self):
        square = box(0, 0, 40, 40)
        parts = [("S", {}, square, 1, {0: square}, [(0, square, [])])]
        space = box(100, 50, 300, 200)
        sheet = PackedSheet()
        sheet.add((9, 0, 0., 0.), box(100, 0, 300, 45), [])   # floor under the space
        first = _gravity_spot(parts, 0, space, prep(space.buffer(1e-4)).covers, sheet, 5, 1e9)
        self.assertEqual(first[1:], (0, 100., 50.))
        sheet.add(first, box(100, 50, 140, 90), [])
        second = _gravity_spot(parts, 0, space, prep(space.buffer(1e-4)).covers, sheet, 5, 1e9)
        self.assertEqual(second[1:], (0, 145., 50.))   # next to the first part, same row


if __name__ == "__main__":
    unittest.main()
