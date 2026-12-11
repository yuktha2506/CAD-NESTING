import unittest

from app.dxf_reference import reference_dimensions, reference_material, scale_for_profile


class DxfReferenceTests(unittest.TestCase):
    def test_grade_comes_from_specification_cell(self):
        words = [
            (100, 400, 140, 408, "MATERIAL"), (175, 400, 215, 408, "MATERIAL"),
            (218, 400, 274, 408, "SPECIFICATION"),
            (101, 409, 128, 417, "6MM_PLT"), (180, 409, 190, 417, "IS"),
            (193, 409, 215, 417, "2062"), (219, 409, 243, 417, "E250"),
            (246, 409, 258, 417, "BR"),
        ]
        self.assertEqual(reference_material(words, 550), "IS 2062 E250 BR")
        self.assertIsNone(reference_material(words[:1] + words[3:4], 550))

    def test_two_dimension_lines_verify_scale_but_unrelated_numbers_do_not(self):
        profile = [{"outer": [[0, 0], [100, 0], [100, 30], [0, 30], [0, 0]], "holes": []}]
        words = [(55, 44, 65, 52, "100"), (14, 69, 20, 78, "30"), (260, 82, 290, 98, "3000")]
        arrows = [
            ((10, 55), (-1, 0), 2), ((110, 55), (1, 0), 2),
            ((24, 60), (0, -1), 2), ((24, 90), (0, 1), 2),
        ]
        printed = reference_dimensions(words, arrows, 300, 1)
        self.assertEqual(printed, ({100.0}, {30.0}))
        self.assertEqual(scale_for_profile(profile, printed), (1.0, 100.0, 30.0))
        self.assertIsNone(scale_for_profile(profile, ({100.0}, set())))
        self.assertIsNone(scale_for_profile([*profile, *profile], printed))

    def test_one_overall_dimension_can_pair_with_a_measured_outer_edge(self):
        shape = [{"outer": [[0, 0], [100, 0], [100, 20], [60, 20], [60, 30], [0, 30], [0, 0]], "holes": []}]
        self.assertEqual(scale_for_profile(shape, ({100}, {20})), (1.0, 100.0, 30.0))
        self.assertIsNone(scale_for_profile(shape, ({60}, {20})))
