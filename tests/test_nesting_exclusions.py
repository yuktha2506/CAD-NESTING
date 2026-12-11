import unittest

from app.nesting_exclusions import HARDWARE_REASON, HOSE_REASON, drawing_exclusion

HOSE_CLAMPS = [
    "85x30 DOUBLE HOSE CLAMP",
    "55x30 DOUBLE HOSE CLAMP",
    "110x30 DOUBLE HOSE CLAMP",
    "42x30 SINGLE HOSE CLAMP",
]
HOSES = [
    "RUBBER GAS HOSE BLUE",
    "RUBBER GAS HOSE RED",
    "12 MM PU HOSE MAKE JANATICK",
]
FASTENERS = [
    "M10-1.50 X 25 BLACK HEX HEAD CAP SCREW GR 8.8 DIN933",
    "M10-1.50 X 35 ZINC HEX HEAD SET SCREW GR 8.8 DIN933",
    "M12-1.75 X 25 ZINC HEX HEAD SET SCREW GR 8.8 DIN933",
    "M12-1.75 X 30 ZINC HEX HEAD SET SCREW GR 8.8 DIN933",
    "M12-1.75 X 35 ZINC HEX HEAD SET SCREW GR 8.8 DIN933",
    "M12-1.75 X 55 ZINC HEX HEAD SET SCREW GR 8.8 DIN933",
    "M12-1.75 X 45 BLACK HEX HEAD BOLT GR 8.8 DIN931",
    "M12-1.75X45 ZINC SOCKET HEAD COUNTERSUNK SET SCREW GR 10.9",
    "M12 HEX NUT GR: 8.8",
    "M20 HEX NUT ISO 4032 FZV 8.8",
    "M12x60 MM HEX BOLT F/T (ISO4014 8.8 FZB)",
]


class PurchasedPartExclusionTests(unittest.TestCase):
    def check(self, names, reason):
        for name in names:
            with self.subTest(name=name):
                # As the component name from the title block / BOM.
                self.assertEqual(drawing_exclusion("x.dxf", name, []), reason)
                # As a file name (a file name cannot contain "/").
                safe = name.replace("/", "-")
                for ext in ("dxf", "pdf"):
                    self.assertEqual(drawing_exclusion(f"{safe}.{ext}", "", []), reason)

    def test_hose_clamps(self):
        self.check(HOSE_CLAMPS, HOSE_REASON)

    def test_hoses(self):
        self.check(HOSES, HOSE_REASON)

    def test_fasteners(self):
        self.check(FASTENERS, HARDWARE_REASON)

    def test_sheet_parts_are_still_nested(self):
        for name in ("HOSE CLAMP BRACKET", "BASE PLATE 10MM", "SIDE PANEL", "HOSE GUARD"):
            with self.subTest(name=name):
                self.assertIsNone(drawing_exclusion(f"{name}.dxf", name, []))


if __name__ == "__main__":
    unittest.main()
