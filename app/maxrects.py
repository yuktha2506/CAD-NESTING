"""Straight-column/row repacking of a finished sheet (MaxRects on part bounding rectangles).

Production nests put identical parts side by side in straight columns and long bars next to each other,
leaving one clean rectangular block and a single large offcut. The contour packer is stronger for irregular
parts, but on blocky parts it can leave a ragged edge. This module repacks one sheet's parts by their
bounding rectangles with several orderings and placement rules and returns the layout with the smallest
enclosing block. The caller keeps it only if it passes the exact outline/clearance check and is smaller.
"""
from time import monotonic

MIN_GAIN = .01   # keep a repack only if the enclosing block is at least 1% smaller

# (sort key, reverse) over (long side, short side, area) of each rectangle
_ORDERS = (
    lambda r: (r[1] * r[2], r[1]),
    lambda r: (max(r[1], r[2]), r[1] * r[2]),
    lambda r: (min(r[1], r[2]), max(r[1], r[2])),
    lambda r: (r[2], r[1]),
    lambda r: (r[1], r[2]),
    lambda r: (r[1] + r[2], r[1] * r[2]),
)
_RULES = ("left", "left_area", "short_side", "area_fit")


class _Bin:
    def __init__(self, width, height):
        self.free = [(0., 0., width, height)]

    def _score(self, rule, fx, fy, fw, fh, w, h):
        if rule == "left":
            return fx + w, fy
        if rule == "left_area":
            return fx + w, fw * fh - w * h
        if rule == "short_side":
            return min(fw - w, fh - h), max(fw - w, fh - h)
        return fw * fh - w * h, min(fw - w, fh - h)

    def place(self, w, h, rule):
        best = None
        for fx, fy, fw, fh in self.free:
            if w <= fw + 1e-9 and h <= fh + 1e-9:
                score = self._score(rule, fx, fy, fw, fh, w, h)
                if best is None or score < best[0]:
                    best = score, fx, fy
        if best is None:
            return None
        _, x, y = best
        remaining = []
        for fx, fy, fw, fh in self.free:
            if x >= fx + fw - 1e-9 or x + w <= fx + 1e-9 or y >= fy + fh - 1e-9 or y + h <= fy + 1e-9:
                remaining.append((fx, fy, fw, fh))
                continue
            if x > fx + 1e-9:
                remaining.append((fx, fy, x - fx, fh))
            if x + w < fx + fw - 1e-9:
                remaining.append((x + w, fy, fx + fw - x - w, fh))
            if y > fy + 1e-9:
                remaining.append((fx, fy, fw, y - fy))
            if y + h < fy + fh - 1e-9:
                remaining.append((fx, y + h, fw, fy + fh - y - h))
        self.free = [r for k, r in enumerate(remaining) if not any(
            k != j and o[0] <= r[0] + 1e-9 and o[1] <= r[1] + 1e-9 and o[0] + o[2] >= r[0] + r[2] - 1e-9
            and o[1] + o[3] >= r[1] + r[3] - 1e-9 and (o != r or j < k) for j, o in enumerate(remaining))]
        return x, y


def _orientations(part, off_axis):
    """Distinct axis-aligned (angle, width, height) footprints of one part."""
    seen, result = set(), []
    for angle, profile in part[4].items():
        if off_axis(angle):
            continue
        w, h = profile.bounds[2:]
        key = (round(w, 3), round(h, 3))
        if key not in seen:
            seen.add(key)
            result.append((angle, w, h))
    return result


def repack(placements, parts, clearance, length, width, deadline, off_axis):
    """Yield (right, top, placements) for each successful repack of ``placements`` inside length x width."""
    options = {i: _orientations(parts[i], off_axis) for i, *_ in placements}
    if any(not o for o in options.values()):
        return
    items = [i for i, *_ in placements]
    for transpose in (False, True):
        bin_w, bin_h = (width, length) if transpose else (length, width)
        for order in _ORDERS:
            for rule in _RULES:
                if monotonic() >= deadline:
                    return
                rects = []
                for n, i in enumerate(items):
                    # Prefer the footprint whose long side runs along the packing direction of the strip.
                    angle, w, h = max(options[i], key=lambda o: (o[2] > o[1]) != transpose and 1 or 0)
                    rects.append((n, w, h))
                # Orient each rectangle so its short side runs along the growing axis: columns of equal width.
                rects.sort(key=order, reverse=True)
                packer = _Bin(bin_w + clearance, bin_h + clearance)
                placed, ok = [], True
                for n, w, h in rects:
                    i = items[n]
                    best = None
                    for angle, fw, fh in options[i]:
                        a, b = (fh, fw) if transpose else (fw, fh)
                        trial = _Bin(0, 0)
                        trial.free = list(packer.free)
                        spot = trial.place(a + clearance, b + clearance, rule)
                        if spot is not None:
                            score = (spot[0] + a, spot[1])
                            if best is None or score < best[0]:
                                best = score, angle, fw, fh, a, b
                    if best is None:
                        ok = False
                        break
                    _, angle, fw, fh, a, b = best
                    x, y = packer.place(a + clearance, b + clearance, rule)
                    placed.append((i, angle, y, x) if transpose else (i, angle, x, y))
                if ok:
                    right = max(x + parts[i][4][angle].bounds[2] for i, angle, x, y in placed)
                    top = max(y + parts[i][4][angle].bounds[3] for i, angle, x, y in placed)
                    yield right, top, placed
