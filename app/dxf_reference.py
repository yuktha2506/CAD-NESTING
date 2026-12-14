import math
import re

from app.boss_detection import arrow_tips
from app.title_block import NUMBER, scale_from_title_block, title_material


GRADE = re.compile(r"\b(?:S\d{3}[A-Z0-9]*|E\d{3}[A-Z0-9]*|YST\s*\d{3}|A36|"
                   r"(?:SS|AISI)\s*\d{3}[A-Z]*|MILD STEEL|STAINLESS STEEL|ALUMINIUM|ALUMINUM)\b", re.I)
MAX_ALIGNED_ARROWS = 400
DXF_SCALES = (0.001, 0.01, 0.1, 1.0, 10.0, 25.4, 100.0, 304.8, 1000.0)


def reference_material(words, height):
    for spec in words:
        if spec[4].upper().strip(":") != "SPECIFICATION" or spec[1] < height * .65:
            continue
        headers = [word for word in words if word[4].upper() == "MATERIAL"
                   and abs(word[1] - spec[1]) < 3 and -1 <= spec[0] - word[2] < 9]
        if headers:
            left = headers[0][0] - 3
            rows = {}
            for word in words:
                if left <= word[0] <= spec[2] + 90 and spec[3] - 2 <= word[1] <= spec[3] + 12:
                    rows.setdefault(round(word[1]), []).append(word)
            for row in rows.values():
                value = " ".join(word[4] for word in sorted(row, key=lambda w: w[0]) if word[4] not in {"E", "F", "$"})
                if GRADE.search(value):
                    return value[:255]
    value = title_material(words, height)
    return value if value and GRADE.search(value) else None


def reference_dimensions(words, arrows, page_height, mm_per_point):
    dimensions = [set(), set()]
    for axis, value, measured_scale in _dimension_measurements(words, arrows, page_height):
        if math.isclose(measured_scale, mm_per_point, rel_tol=.015):
            dimensions[axis].add(value)
    return tuple(dimensions)


def _dimension_measurements(words, arrows, page_height):
    numeric = []
    for word in words:
        if NUMBER.fullmatch(word[4]) and page_height * .04 < word[1] < page_height * .8:
            value = float(word[4].replace(",", "."))
            if value >= 5:
                numeric.append((word[:4], value))
    for axis in (0, 1):
        across = 1 - axis
        aligned = sorted(((tip, direction) for tip, direction, _ in arrows if abs(direction[axis]) > .98),
                         key=lambda item: item[0][across])

        if len(aligned) > MAX_ALIGNED_ARROWS:
            continue  # dense artwork, not dimension lines; pairing it would take far too long

        def candidate_pairs():
            # Only arrows on the same dimension line (same cross coordinate) can pair up.
            for index, first in enumerate(aligned):
                for last in aligned[index + 1:]:
                    if last[0][across] - first[0][across] > 1.2:
                        break
                    yield first, last

        for (first, first_direction), (last, last_direction) in candidate_pairs():
            if first_direction[axis] * last_direction[axis] > 0 or abs(first[across] - last[across]) > 1.2:
                continue
            low, high = sorted((first[axis], last[axis]))
            span = high - low
            if span < 2:
                continue
            lane = (first[across] + last[across]) / 2
            for bounds, value in numeric:
                if (low - 22 <= (bounds[axis] + bounds[axis + 2]) / 2 <= high + 22
                        and bounds[across] - 17 <= lane <= bounds[across + 2] + 17):
                    yield axis, value, value / span


def page_reference(page, words, measure=True):
    width, height = page.rect.width, page.rect.height
    material = reference_material(words, height)
    scale = scale_from_title_block(words, width, height) if measure else None
    if not scale:
        return material, (set(), set())
    return material, reference_dimensions(words, arrow_tips(page.get_drawings(), width), height, scale[0])


def reference_page_data(page, words):
    """Dimension measurements and title-block scale of a PDF page (the costly part, so callers can cache it)."""
    numeric = sum(1 for word in words if NUMBER.fullmatch(word[4]))
    measurements = [] if numeric < 2 else list(_dimension_measurements(
        words, arrow_tips(page.get_drawings(), page.rect.width), page.rect.height))
    return measurements, scale_from_title_block(words, page.rect.width, page.rect.height)


def scale_from_reference_page(page, words, geometry, data=None):
    if len(geometry or []) != 1:
        return None
    measurements, title = data or reference_page_data(page, words)
    if title:
        dimensions = tuple({value for index, value, scale in measurements
                            if index == axis and math.isclose(scale, title[0], rel_tol=.015)}
                           for axis in (0, 1))
        verified = scale_for_profile(geometry, dimensions)
        if verified:
            return verified
    # Detail views can use a different paper scale. Require perpendicular dimensions
    # with the same measured paper scale and a unique match to the DXF profile.
    matches = set()
    vertical = [(value, scale) for axis, value, scale in measurements if axis == 1]
    for axis, value, scale in measurements:
        if axis != 0:
            continue
        dimensions = {other for other, paper_scale in vertical if math.isclose(scale, paper_scale, rel_tol=.015)}
        verified = scale_for_profile(geometry, ({value}, dimensions))
        if verified:
            matches.add(verified)
    return matches.pop() if len(matches) == 1 else None


def scale_for_profile(geometry, dimensions):
    if len(geometry or []) != 1:
        return None
    points = geometry[0].get("outer") or []
    if not points:
        return None
    axes = list(zip(*points))
    spans = [max(axis) - min(axis) for axis in axes[:2]]
    if len(spans) != 2 or not all(span > 0 for span in spans):
        return None
    edges = [{spans[0]}, {spans[1]}]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dy <= .0001 and dx > 0:
            edges[0].add(dx)
        if dx <= .0001 and dy > 0:
            edges[1].add(dy)

    def matches_dimension(span, values, scale):
        return any(math.isclose(span * scale, value, rel_tol=.0025, abs_tol=.12) for value in values)

    matches = set()
    for scale in DXF_SCALES:
        for x, y in ((0, 1), (1, 0)):
            overall_x = matches_dimension(spans[x], dimensions[0], scale)
            overall_y = matches_dimension(spans[y], dimensions[1], scale)
            edge_x = scale == 1 and any(matches_dimension(edge, dimensions[0], scale) for edge in edges[x])
            edge_y = scale == 1 and any(matches_dimension(edge, dimensions[1], scale) for edge in edges[y])
            if (overall_x and (overall_y or edge_y)) or (overall_y and edge_x):
                matches.add(scale)
    if len(matches) != 1:
        return None
    scale = matches.pop()
    return scale, spans[0] * scale, spans[1] * scale
