"""Tidy-up pass for finished nests.

The search stage is free to leave small gaps and staggered edges.  This pass slides every part toward the
sheet's bottom-left corner (left, then down, repeated) and checks each move against the exact outlines, so the
result is flush, compact and has one clean frontier.  Moves never change a part's rotation and are rejected
unless the part stays inside the sheet and keeps the required clearance from every other part.
"""
from math import hypot
from time import monotonic

import numpy as _np
import shapely as _shapely
from shapely.geometry import box

STEP = 12.0        # coarse scan step in mm
TOLERANCE = 0.25   # bisection precision in mm
MAX_ROUNDS = 6


def _translate(shape, x, y):
    offset = _np.array((x, y), dtype=float)
    return _shapely.transform(shape, lambda coords: coords + offset)


def _clear(shape, bounds, others, clearance):
    min_x, min_y, max_x, max_y = bounds
    for other, (ox0, oy0, ox1, oy1) in others:
        dx = max(ox0 - max_x, min_x - ox1, 0.0)
        dy = max(oy0 - max_y, min_y - oy1, 0.0)
        if hypot(dx, dy) >= clearance - 1e-7:
            continue
        if clearance <= 1e-7:
            if shape.relate_pattern(other, "T********"):
                return False
        elif shape.dwithin(other, clearance - 1e-7):
            return False
    return True


def _slide(base, start, axis, others, clearance, length, width, deadline):
    """Smallest coordinate along ``axis`` (0 = x, 1 = y) at which the part is valid, scanning from 0 upward.

    Returns the new coordinate; the part is only ever moved to a position that is valid.
    """
    x, y = start
    current = x if axis == 0 else y
    if current <= TOLERANCE:
        return current
    # Only parts whose box meets the area the part sweeps through can ever block it.
    bx0, by0, bx1, by1 = base.bounds
    reach = clearance + 1e-6
    if axis == 0:
        sweep = (bx0 - reach, y + by0 - reach, current + bx1 + reach, y + by1 + reach)
    else:
        sweep = (x + bx0 - reach, by0 - reach, x + bx1 + reach, current + by1 + reach)
    others = [o for o in others if not (o[1][0] > sweep[2] or o[1][2] < sweep[0]
                                        or o[1][1] > sweep[3] or o[1][3] < sweep[1])]

    def test(value):
        px, py = (value, y) if axis == 0 else (x, value)
        shape = _translate(base, px, py)
        b = shape.bounds
        if b[0] < -1e-7 or b[1] < -1e-7 or b[2] > length + 1e-7 or b[3] > width + 1e-7:
            return False
        return _clear(shape, b, others, clearance)

    # Scan upward for the first free position, then bisect against the last blocked one.
    value = 0.0
    blocked = None
    while value < current - TOLERANCE:
        if monotonic() >= deadline:
            return current
        if test(value):
            if blocked is None:
                return value
            low, high = blocked, value
            while high - low > TOLERANCE:
                mid = (low + high) / 2
                if test(mid):
                    high = mid
                else:
                    low = mid
            return high
        blocked = value
        value += STEP
    return current


def tidy_sheet(placements, parts, clearance, length, width, deadline):
    """Return the placements of one sheet after pushing every part toward the bottom-left corner."""
    items = [list(p) for p in placements]
    shapes = []
    for i, angle, x, y in items:
        shapes.append(_translate(parts[i][4][angle], x, y))
    for _ in range(MAX_ROUNDS):
        moved = 0.0
        order = sorted(range(len(items)), key=lambda k: (shapes[k].bounds[0] + shapes[k].bounds[1] * .6))
        for axis in (0, 1, 0):
            for k in order:
                if monotonic() >= deadline:
                    return [tuple(p) for p in items]
                i, angle, x, y = items[k]
                base = parts[i][4][angle]
                others = [(shapes[j], shapes[j].bounds) for j in range(len(items)) if j != k]
                new = _slide(base, (x, y), axis, others, clearance, length, width, deadline)
                gain = (x if axis == 0 else y) - new
                if gain > 1e-6:
                    items[k][2 + axis] = new
                    shapes[k] = _translate(base, items[k][2], items[k][3])
                    moved += gain
        if moved < 1.0:
            break
    return [tuple(p) for p in items]


def tidy_layout(sheets, parts, clearance, length, width, deadline):
    """Tidy every sheet; a sheet that would end up invalid or larger is left as the engine produced it."""
    result = []
    count = max(1, len(sheets))
    for number, sheet in enumerate(sheets):
        left = deadline - monotonic()
        if left <= .2 or len(sheet) < 2:
            result.append(list(sheet))
            continue
        tidy = tidy_sheet(sheet, parts, clearance, length, width, monotonic() + left / (count - number))
        result.append(tidy)
    return result


# --------------------------------------------------------------------------------------------------------------
# Neat-layout selection
#
# A partly filled sheet is re-laid in orderly, axis-aligned rows, gaps are filled from the contours, and the
# result is pushed flush to the corner.  The neat layout replaces the dense one only if it holds exactly the same
# parts, passes the exact outline/clearance check, has no tilted parts that the dense layout lacked, and uses at
# most ``tolerance`` more stock area (the occupied bounding rectangle) than the dense layout.
# --------------------------------------------------------------------------------------------------------------
TIDY_MIN_PARTS = 4
TIDY_DENSE_SHARE = .80      # sheets this full already look solid; only flush them
TIDY_BLOCK_LENGTHS = (1.0, .8, .65)


def _straight_parts(singles, nesting):
    result = []
    for part in singles:
        options = nesting._Footprints(f for f in part[5] if not nesting._off_axis(f[0]))
        result.append((*part[:5], options or nesting._Footprints(part[5][:1])))
    return result


def _cost(placements, parts, nesting):
    right, top = nesting._extent(placements, parts)
    return right * top


def _tilt(placements, nesting):
    return sum(1 for _, angle, _, _ in placements if nesting._off_axis(angle))


def tidy_one_sheet(placements, parts, clearance, length, width, deadline, tolerance):
    from app import nesting

    indices = [p[0] for p in placements]
    singles = [(*parts[i][:3], 1, *parts[i][4:]) for i in indices]
    dense = [(k, a, x, y) for k, (_, a, x, y) in enumerate(placements)]
    base_cost = _cost(placements, parts, nesting)
    best_cost, best = base_cost * (1 + tolerance), None
    straight = _straight_parts(singles, nesting)
    base_tilt = _tilt(placements, nesting)
    band = None
    band_deadline = monotonic() + (deadline - monotonic()) * .7
    try:
        band = strip_band_candidate(placements, parts, clearance, length, width, band_deadline)
    except Exception:  # noqa: BLE001 - optional candidate
        band = None
    band_cost = None
    if (band is not None and _tilt(band, nesting) <= base_tilt
            and nesting._sheet_is_valid(band, parts, clearance, length, width)):
        band_cost = _cost(band, parts, nesting)
        if band_cost < best_cost:
            best_cost = band_cost
        else:
            band_cost = None
    for share in (() if band_cost is not None else TIDY_BLOCK_LENGTHS):
        if monotonic() >= deadline:
            break
        try:
            layout = nesting._horizontal_layout(straight, clearance, length * share, width,
                                                min(deadline, monotonic() + 3))
        except nesting.PackingTimeout:
            continue
        if len(layout) != 1:
            continue
        try:
            filled = nesting._fill_contour_gaps(layout, straight, clearance, length, width,
                                                min(deadline, monotonic() + 8))
        except (nesting.PackingTimeout, ImportError):
            filled = layout
        if len(filled) != 1 or len(filled[0]) != len(singles):
            continue
        flush = tidy_sheet(filled[0], straight, clearance, length, width, min(deadline, monotonic() + 6))
        cost = _cost(flush, straight, nesting)
        if (cost < best_cost and _tilt(flush, nesting) <= base_tilt
                and nesting._sheet_is_valid(flush, straight, clearance, length, width)):
            best_cost, best = cost, flush
    if best is not None:
        return [(indices[k], a, x, y) for k, a, x, y in best]
    if band_cost is not None:
        return band
    flush = tidy_sheet(placements, parts, clearance, length, width, min(deadline, monotonic() + 6))
    if (_cost(flush, parts, nesting) <= base_cost + 1
            and nesting._sheet_is_valid(flush, parts, clearance, length, width)):
        return flush
    return list(placements)


def improve_sheets(sheets, parts, clearance, length, width, deadline, tolerance=.08):
    """Neaten every sheet within the time that remains. The input is returned unchanged on any failure."""
    from app import nesting

    result = [list(sheet) for sheet in sheets]
    pending = [k for k, sheet in enumerate(result) if len(sheet) >= 2]
    for number, k in enumerate(pending):
        left = deadline - monotonic()
        if left < .5:
            break
        area = sum(parts[i][2].area for i, *_ in result[k])
        loose = len(result[k]) >= TIDY_MIN_PARTS and area < TIDY_DENSE_SHARE * length * width
        budget = monotonic() + left / (len(pending) - number)
        try:
            if loose:
                result[k] = tidy_one_sheet(result[k], parts, clearance, length, width, budget, tolerance)
            else:
                flush = tidy_sheet(result[k], parts, clearance, length, width, budget)
                if nesting._sheet_is_valid(flush, parts, clearance, length, width):
                    result[k] = flush
        except Exception:  # noqa: BLE001 - tidying is optional and must never lose a layout
            continue
    return result


# --------------------------------------------------------------------------------------------------------------
# Strip-band layout
#
# Long thin bars are stood upright side by side in one band against the right edge of the block, tall bars
# first and all flush to the top.  Everything else is packed into the block to their left.  The block height is
# searched so the finished block (length x width) is as small as possible.
# --------------------------------------------------------------------------------------------------------------
STRIP_ASPECT = 4.0         # long side / short side at which a bar counts as a strip
STRIP_FILL = .6            # and it must fill at least this share of its bounding box (a bar, not a frame)


def _strip_footprint(part, nesting):
    """Upright orientation (angle, shape) of a part if it is a bar, else None."""
    best = None
    for angle, shape, _ in part[5]:
        if nesting._off_axis(angle):
            continue
        w, h = shape.bounds[2:]
        if h >= w and (best is None or w < best[1].bounds[2]):
            best = angle, shape
    if best is None:
        return None
    w, h = best[1].bounds[2:]
    if w <= 0 or h / w < STRIP_ASPECT or part[2].area < STRIP_FILL * w * h:
        return None
    return best


def strip_band_candidate(placements, parts, clearance, length, width, deadline):
    """A strip-band arrangement of one sheet's parts, or None when it has too few bars or nothing better."""
    from app import nesting

    indices = [p[0] for p in placements]
    singles = [(*parts[i][:3], 1, *parts[i][4:]) for i in indices]
    bars = {}
    for k, part in enumerate(singles):
        found = _strip_footprint(part, nesting)
        if found:
            bars[k] = found
    if len(bars) < 2 or len(bars) == len(singles):
        return None
    rest = [k for k in range(len(singles)) if k not in bars]
    rest_parts = [singles[k] for k in rest]
    order = sorted(bars, key=lambda k: -bars[k][1].bounds[3])
    band_width = sum(bars[k][1].bounds[2] for k in order) + clearance * (len(order) - 1)
    tallest = max(bars[k][1].bounds[3] for k in order)
    if tallest > width + 1e-7 or band_width + clearance >= length:
        return None
    area = sum(p[2].area for p in rest_parts)
    best = None
    for share in (1.0, .85, .72, .62):
        height = max(tallest, width * share)
        if height > width + 1e-7 or monotonic() >= deadline:
            continue
        room = length - band_width - clearance
        lo, hi, found = area / height, room, None
        probe = hi
        for _ in range(7):
            if monotonic() >= deadline:
                break
            until = min(deadline, monotonic() + max(.4, (deadline - monotonic()) / 4))
            layout = None
            for sheets in nesting._single_sheet_layouts(rest_parts, clearance, probe, height, until):
                if len(sheets) != 1:
                    continue
                if layout is None or nesting._extent(sheets[0], rest_parts)[0] < nesting._extent(layout, rest_parts)[0]:
                    layout = sheets[0]
            if layout is not None:
                found = layout
                used = nesting._extent(layout, rest_parts)[0]
                hi = used
                probe = max(lo, used * .93)
                if probe >= used - 1:
                    break
            else:
                lo = probe
                probe = (lo + hi) / 2
                if hi - lo < .02 * hi:
                    break
        if found is None:
            continue
        right, top = nesting._extent(found, rest_parts)
        x0 = right + clearance
        merged = [(indices[rest[i]], a, x, y) for i, a, x, y in found]
        block_top = max(top, tallest)
        x = x0
        for k in order:
            angle, shape = bars[k]
            merged.append((indices[k], angle, x, block_top - shape.bounds[3]))
            x += shape.bounds[2] + clearance
        cost = (x0 + band_width) * block_top
        if best is None or cost < best[0]:
            best = cost, merged
    if best is None:
        return None
    return best[1]
