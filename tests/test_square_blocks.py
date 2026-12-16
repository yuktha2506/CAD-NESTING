import unittest
from time import monotonic
from unittest.mock import patch

from app import nesting
from app.nesting import _block_cost, _layout_extent, _square_containers, nest_parts, refine_square_blocks, validate_layout
from tests.test_nesting_tighten import CONFIG, plate


def spread_out(layout, step):
    """Make a loose layout: slide every part sideways so they no longer form a block."""
    moved = []
    for index, part in enumerate(layout["parts"]):
        dx = index * step
        geometry = [{"outer": [[x + dx, y] for x, y in poly["outer"]],
                     "holes": [[[x + dx, y] for x, y in ring] for ring in poly["holes"]]} for poly in part["geometry"]]
        moved.append({**part, "x_mm": part["x_mm"] + dx, "geometry": geometry})
    return {**layout, "parts": moved}


class SquareBlockTests(unittest.TestCase):
    def setUp(self):
        records = [plate("A", 300, 120, 8), plate("B", 200, 200, 4), plate("C", 150, 90, 6)]
        layouts, excluded, summary = nest_parts(records, dict(CONFIG, compact_blocks=False,
                                                              _deadline=monotonic() + 20))
        self.assertEqual(excluded, [])
        self.records = records
        self.loose = spread_out(layouts[0], 40)
        self.result = ([self.loose], [], summary)

    def refine(self):
        # The test parts are small, so a short attempt is enough for the engine.
        with patch.object(nesting, "SQUARE_MIN_ATTEMPT", 2):
            return refine_square_blocks(self.result, self.records, dict(CONFIG, compact_blocks=True), 25)

    def test_containers_are_smaller_than_the_block_and_close_to_square(self):
        right, top, area = 2400., 300., 600_000.
        boxes = list(_square_containers(right, top, area, 3000, 1500))
        self.assertTrue(boxes)
        for w, h in boxes:
            self.assertLess(w * h, right * top)
            self.assertGreaterEqual(w * h, area * 1.02)
            self.assertLessEqual(w, 3000)
            self.assertLessEqual(h, 1500)
        self.assertTrue(any(.7 <= w / h <= 1.4 for w, h in boxes))

    def test_loose_sheet_becomes_a_smaller_valid_block(self):
        before = _layout_extent(self.loose["parts"])
        refined, excluded, _ = self.refine()
        sheet = refined[0]
        after = _layout_extent(sheet["parts"])
        self.assertEqual(excluded, [])
        validate_layout(refined, 5, 0, 0)
        self.assertLess(_block_cost(*after), _block_cost(*before) * .8)
        self.assertLess(after[0] * after[1], before[0] * before[1] * .8)

    def test_every_part_and_instance_id_is_kept(self):
        refined, _, _ = self.refine()
        old, new = self.loose["parts"], refined[0]["parts"]
        self.assertEqual(sorted(p["instance_id"] for p in old), sorted(p["instance_id"] for p in new))
        self.assertEqual(sorted(p["drawing_id"] for p in old), sorted(p["drawing_id"] for p in new))
        self.assertEqual(refined[0]["placed_count"], self.loose["placed_count"])
        self.assertEqual({p["quantity"] for p in old if p["drawing_id"] == "A"},
                         {p["quantity"] for p in new if p["drawing_id"] == "A"})

    def test_dense_blocks_and_tiny_sets_are_left_alone(self):
        dense, _, summary = nest_parts([plate("A", 1000, 500, 3)], dict(CONFIG, compact_blocks=False,
                                                                       _deadline=monotonic() + 10))
        with patch.object(nesting, "SQUARE_MIN_ATTEMPT", 1):
            result = refine_square_blocks((dense, [], summary), [plate("A", 1000, 500, 3)], CONFIG, 5)
        self.assertIs(result[0][0], dense[0])
        pair = {**self.loose, "parts": self.loose["parts"][:2]}
        with patch.object(nesting, "SQUARE_MIN_ATTEMPT", 1):
            result = refine_square_blocks(([pair], [], summary), self.records, CONFIG, 5)
        self.assertIs(result[0][0], pair)

    def test_failed_refinement_never_changes_the_layout(self):
        with patch.object(nesting, "nest_parts", side_effect=nesting.NestingError("boom")), \
                patch.object(nesting, "SQUARE_MIN_ATTEMPT", 1):
            result = refine_square_blocks(self.result, self.records, CONFIG, 5)
        self.assertIs(result[0][0], self.loose)


if __name__ == "__main__":
    unittest.main()
