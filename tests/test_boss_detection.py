import tempfile
import unittest
from pathlib import Path

from reportlab.lib.pagesizes import A3, landscape
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from app.extraction import extract_drawing
from app.nesting_exclusions import BOSS_REASON, drawing_exclusion

S = 2.0  # drawing scale: 1 model mm = 2 mm on paper


def _arrow(c, x, y, dx, dy):
    """Filled dimension arrowhead with its tip at (x, y) pointing along (dx, dy)."""
    size = 3 * mm
    px, py = -dy, dx
    p = c.beginPath()
    p.moveTo(x, y)
    p.lineTo(x - dx * size + px * size / 6, y - dy * size + py * size / 6)
    p.lineTo(x - dx * size - px * size / 6, y - dy * size - py * size / 6)
    p.close()
    c.drawPath(p, fill=1, stroke=0)


def _hdim(c, x0, x1, y, ext_y0, label):
    c.line(x0, ext_y0, x0, y)
    c.line(x1, ext_y0, x1, y)
    c.line(x0, y, x1, y)
    _arrow(c, x0, y, -1, 0)
    _arrow(c, x1, y, 1, 0)
    c.drawString((x0 + x1) / 2 - 3, y + 2, label)


def _vdim(c, y0, y1, x, ext_x0, label):
    c.line(ext_x0, y0, x, y0)
    c.line(ext_x0, y1, x, y1)
    c.line(x, y0, x, y1)
    _arrow(c, x, y0, 0, -1)
    _arrow(c, x, y1, 0, 1)
    c.drawString(x - 8, (y0 + y1) / 2, label)


def make_drawing(path, boss, thread_note=True, ring=True, scale_text=None, material=None):
    """Plate 85x30x5 with (boss=True) a 5 mm raised boss, or a plain tapped hole."""
    c = canvas.Canvas(str(path), pagesize=landscape(A3))
    width, height = landscape(A3)
    c.setLineWidth(0.6)
    c.rect(10 * mm, 10 * mm, width - 20 * mm, height - 20 * mm)           # sheet frame
    # title block: irregular grid in the bottom-right corner
    tx, ty = width - 130 * mm, 10 * mm
    c.rect(tx, ty, 120 * mm, 40 * mm)
    c.line(tx, ty + 20 * mm, tx + 120 * mm, ty + 20 * mm)
    c.line(tx + 60 * mm, ty, tx + 60 * mm, ty + 20 * mm)
    c.line(tx + 30 * mm, ty + 20 * mm, tx + 30 * mm, ty + 40 * mm)
    c.setFont("Helvetica", 7)
    c.drawString(tx + 3 * mm, ty + 33 * mm, "DESCRIPTION: PLATE")
    if scale_text:
        c.drawString(tx + 5 * mm, ty + 14 * mm, "SCALE")
        c.drawString(tx + 5 * mm, ty + 10.5 * mm, scale_text)
    if material is not None:
        c.drawString(tx + 65 * mm, ty + 14 * mm, "MATERIAL")
        c.drawString(tx + 65 * mm, ty + 10.5 * mm, material)
    # front view
    fx, fy = 60 * mm, 150 * mm
    c.rect(fx, fy, 85 * S * mm, 30 * S * mm)
    cx, cy = fx + 42.5 * S * mm, fy + 15 * S * mm
    if ring:
        c.circle(cx, cy, (7 if boss else 4) * S * mm)
    c.circle(cx, cy, 4 * S * mm)
    # side view
    sx, sy = 260 * mm, 150 * mm
    c.rect(sx, sy, 5 * S * mm, 30 * S * mm)
    if boss:
        c.rect(sx + 5 * S * mm, sy + 8 * S * mm, 5 * S * mm, 14 * S * mm)
    c.setDash(3, 2)
    right = sx + (10 if boss else 5) * S * mm
    for y in (11, 19):
        c.line(sx, sy + y * S * mm, right, sy + y * S * mm)
    c.setDash()
    # dimensions (extension lines touch the part, the worst case for face detection)
    _hdim(c, fx, fx + 85 * S * mm, fy + 40 * S * mm, fy + 30 * S * mm, "85")
    _vdim(c, fy, fy + 30 * S * mm, fx - 25 * mm, fx, "30")
    _hdim(c, sx, sx + 5 * S * mm, sy + 40 * S * mm, sy + 30 * S * mm, "5")
    if boss:
        _hdim(c, sx + 5 * S * mm, sx + 10 * S * mm, sy - 15 * mm, sy + 8 * S * mm, "5")
    if thread_note:
        c.drawString(fx + 5 * mm, fy - 20 * mm, "THREAD M8X1-6H")
        c.line(fx + 40 * mm, fy - 17 * mm, cx, cy)
    c.save()


class RaisedBossTests(unittest.TestCase):
    def extract(self, **kwargs):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "10.26.0020-REV-0.pdf"
            make_drawing(path, **kwargs)
            return extract_drawing(path, "PDF & DXF/Main Drawing/TCS040-003-400/10.26.0020-REV-0.pdf", "pdf")

    def test_plate_with_raised_threaded_boss_is_excluded(self):
        result = self.extract(boss=True)
        self.assertIn(BOSS_REASON, result["review_flags"])
        self.assertEqual(
            drawing_exclusion("10.26.0020-REV-0.pdf", "", result["review_flags"]), BOSS_REASON)

    def test_flat_plate_with_tapped_hole_still_nests(self):
        result = self.extract(boss=False)
        self.assertNotIn(BOSS_REASON, result["review_flags"])

    def test_stepped_view_with_no_thread_note_and_no_ring_is_not_rejected(self):
        result = self.extract(boss=True, thread_note=False, ring=False)
        self.assertNotIn(BOSS_REASON, result["review_flags"])

    def test_boss_is_found_from_the_ring_when_the_thread_note_is_not_text(self):
        result = self.extract(boss=True, thread_note=False)
        self.assertIn(BOSS_REASON, result["review_flags"])



class RealDrawingTests(unittest.TestCase):
    """Terex weld-plate drawings: text and arrows are filled shapes, so pages are 'dense'."""

    def check(self, name):
        path = Path(__file__).parent / "fixtures" / name
        result = extract_drawing(path, f"PDF & DXF/Main Drawing/TCS040-003-400/{name}", "pdf")
        self.assertIn(BOSS_REASON, result["review_flags"])
        self.assertEqual(drawing_exclusion(name, "", result["review_flags"]), BOSS_REASON)

    def test_10_26_0020(self):
        self.check("10.26.0020-REV-0.pdf")

    def test_10_26_0021(self):
        self.check("10.26.0021-REV-1.pdf")


if __name__ == "__main__":
    unittest.main()
