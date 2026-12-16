import re
from itertools import product
from random import Random
from math import atan2, ceil, cos, degrees, hypot, isfinite, prod, radians, sin
from time import monotonic

import numpy as _np
import shapely as _shapely
from shapely import affinity
from shapely.errors import GEOSException
from shapely.geometry import Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union
from shapely.strtree import STRtree

from app.config import MAX_NESTING_INSTANCES, NESTING_TIMEOUT_SECONDS, TIDY_AREA_TOLERANCE, TIDY_SECONDS
from app.contours import placed_contour_paths
from app.nesting_exclusions import blocking_flags

CONSOLIDATION_SECONDS = 10


class NestingError(ValueError):
    pass


class PackingTimeout(NestingError):
    pass


def normalize_rotations(angles):
    if not angles or len(angles) > 36 or any(not isfinite(angle) for angle in angles):
        raise NestingError("Enter between 1 and 36 finite rotation angles.")
    return sorted({round(angle % 360, 9) % 360 for angle in angles})


FREE_ROTATION_PAIR_ANGLES = 16


def _angle_key(angle):
    return round(angle % 360, 9) % 360


def _add_with_half_turn(angles, angle):
    """Store an angle together with its half turn so mating pairs of the same part remain possible."""
    angles.setdefault(_angle_key(angle), None)
    angles.setdefault(_angle_key(angle + 180), None)


def free_rotation_angles(shape, user_angles, step_deg=5.0):
    """Rotation candidates covering the full 360 degrees for one part.

    Returns ``(primary, extra)``. ``primary`` holds the angles the user asked for plus the angles that lay
    the part's minimum bounding rectangle and its longest straight edges flat against a sheet edge; the
    packer tries these first. ``extra`` holds the remaining edge-aligned angles and a uniform sweep of
    ``step_deg``. The rectangular packing search compares both sets at each placement.
    """
    primary = {}
    for angle in user_angles:
        _add_with_half_turn(primary, angle)
    candidates = []
    hull = shape.convex_hull
    for outline in [shape] + ([hull] if hull.geom_type == "Polygon" else []):
        for size, start, end, *_ in _straight_edges(outline):
            candidates.append((size, degrees(atan2(end[1] - start[1], end[0] - start[0]))))
    try:
        rectangle = shape.minimum_rotated_rectangle
        if rectangle.geom_type == "Polygon":
            ring = list(rectangle.exterior.coords)
            candidates.append((float("inf"), degrees(atan2(ring[1][1] - ring[0][1], ring[1][0] - ring[0][0]))))
    except GEOSException:
        pass
    extra = {}
    for rank, (_, edge_angle) in enumerate(sorted(candidates, key=lambda item: -item[0])):
        target = primary if rank < 3 else extra
        for turn in (0, 90, 180, 270):
            _add_with_half_turn(target, -edge_angle + turn)
    if not isfinite(step_deg) or not 1 <= step_deg <= 90:
        raise NestingError("Rotation step must be between 1 and 90 degrees.")
    for index in range(ceil(360 / step_deg)):
        _add_with_half_turn(extra, index * step_deg)
    extra = [angle for angle in extra if angle not in primary]
    return list(primary), extra


# Part-to-part spacing by plate thickness: (maximum thickness in mm, spacing in mm), checked in order.
# Thicknesses above the last limit keep the clearance entered by the user.
SPACING_BY_THICKNESS = (
    (5.999, 8.0),    # under 6 mm
    (15.0, 10.0),    # 6 mm to 15 mm
    (25.0, 15.0),    # 16 mm to 25 mm (anything between 15 and 16 mm is treated as 16 mm)
)


def spacing_for_thickness(thickness_mm, default_mm=5):
    """Nesting spacing required for a plate of this thickness; ``default_mm`` outside the defined ranges."""
    try:
        thickness = float(thickness_mm)
    except (TypeError, ValueError):
        return default_mm
    if not isfinite(thickness) or thickness <= 0:
        return default_mm
    for limit, spacing in SPACING_BY_THICKNESS:
        if thickness <= limit + 1e-9:
            return spacing
    return default_mm


def effective_spacing(config):
    """Spacing for one nesting group: by thickness when enabled, otherwise the configured clearance."""
    default = config.get("spacing_mm", 5)
    if config.get("spacing_by_thickness", False):
        return spacing_for_thickness(config.get("thickness_mm"), default)
    return default


def manufacturing_offsets(spacing_mm=0, kerf_mm=0, margin_mm=0):
    if any(not isfinite(value) or value < 0 for value in (spacing_mm, kerf_mm, margin_mm)):
        raise NestingError("Clearance, kerf and sheet margin must be non-negative finite values.")
    return spacing_mm + kerf_mm, margin_mm + kerf_mm / 2


def refresh_required_size(layout):
    """Set the required stock size from the parts' current outlines (edge margin included, capped at the sheet)."""
    points = [point for part in layout["parts"] for polygon in part["geometry"] for point in polygon["outer"]]
    if not points:
        layout["required_length_mm"] = layout["required_width_mm"] = 0
        return layout
    margin = layout.get("sheet_margin_mm", 0) + layout.get("kerf_mm", 0) / 2 + layout.get("geometry_tolerance_mm", 0)
    layout["required_length_mm"] = min(layout["sheet_length_mm"], ceil(max(x for x, _ in points) + margin))
    layout["required_width_mm"] = min(layout["sheet_width_mm"], ceil(max(y for _, y in points) + margin))
    return layout


def _shape_from_record(record):
    geometry = record.get("geometry") or []
    polygons = []
    for item in geometry:
        outer = item.get("outer", [])
        if len(outer) < 4:
            raise NestingError(f"{record.get('part_number') or record.get('source_name')}: invalid outer boundary.")
        polygons.append(Polygon(outer, item.get("holes", [])))
    if not polygons:
        raise NestingError(f"{record.get('part_number') or record.get('source_name')}: no closed outline.")
    shape = unary_union(polygons)
    if shape.is_empty or not shape.is_valid:
        raise NestingError(f"{record.get('part_number') or record.get('source_name')}: invalid geometry.")
    scale = record.get("scale_mm_per_unit")
    if scale is None or not isfinite(scale) or scale <= 0:
        raise NestingError(f"{record.get('part_number') or record.get('source_name')}: verified scale is required.")
    shape = affinity.scale(shape, xfact=scale, yfact=scale, origin=(0, 0))
    return shape


def _translated(shape, x, y):
    # shapely.transform is about twice as fast as affinity.translate and gives identical coordinates.
    offset = _np.array((x, y), dtype=float)
    return _shapely.transform(shape, lambda coords: coords + offset)


def _separated(shape, other, clearance, bounds=None, other_bounds=None):
    min_x, min_y, max_x, max_y = bounds or shape.bounds
    x, y, right, top = other_bounds or other.bounds
    dx, dy = max(x - max_x, min_x - right, 0), max(y - max_y, min_y - top, 0)
    if clearance <= 1e-7:
        return dx > 0 or dy > 0 or not shape.relate_pattern(other, "T********")
    if hypot(dx, dy) >= clearance - 1e-7:
        return True
    return not shape.dwithin(other, clearance - 1e-7)


class PackedSheet:
    def __init__(self):
        self.shapes = []
        self.bounds = []
        self.placements = []
        self.contact_points = []
        self.tree = None
        self.indexed_count = 0
        self.used_length = self.used_width = 0.0
        self.area = 0.0

    def add(self, placement, shape, contacts):
        self.placements.append(placement)
        self.shapes.append(shape)
        shape_bounds = shape.bounds
        self.bounds.append(shape_bounds)
        right, top = shape_bounds[2:]
        self.used_length = max(self.used_length, right)
        self.used_width = max(self.used_width, top)
        self.area += shape.area
        x, y = placement[2:]
        self.contact_points.append([(px + x, py + y) for px, py in contacts])
        count = len(self.shapes)
        if count == 16 or (count >= 32 and count - self.indexed_count >= max(32, count // 8)):
            self.tree = STRtree(self.shapes)
            self.indexed_count = count


def _remove_last(sheet):
    """Undo the most recent ``PackedSheet.add``."""
    sheet.placements.pop()
    shape = sheet.shapes.pop()
    sheet.bounds.pop()
    sheet.contact_points.pop()
    sheet.area -= shape.area
    sheet.used_length = max((box_[2] for box_ in sheet.bounds), default=0.0)
    sheet.used_width = max((box_[3] for box_ in sheet.bounds), default=0.0)
    if sheet.indexed_count > len(sheet.shapes):
        sheet.tree = STRtree(sheet.shapes) if len(sheet.shapes) >= 16 else None
        sheet.indexed_count = len(sheet.shapes) if sheet.tree is not None else 0


def _fits(shape, sheet, clearance):
    bounds = shape.bounds
    min_x, min_y, max_x, max_y = bounds
    shapes, boxes = sheet.shapes, sheet.bounds
    if sheet.tree is not None:
        query = box(min_x - clearance, min_y - clearance, max_x + clearance, max_y + clearance)
        if any(not _separated(shape, shapes[i], clearance, bounds, boxes[i])
               for i in map(int, sheet.tree.query(query))):
            return False
    return all(_separated(shape, shapes[i], clearance, bounds, boxes[i])
               for i in range(sheet.indexed_count, len(shapes)))


def _contact_points(shape):
    simplified = shape.simplify(.05, preserve_topology=True)
    polygons = [simplified] if simplified.geom_type == "Polygon" else list(simplified.geoms)
    points = []
    for polygon in polygons:
        ring = list(polygon.exterior.coords)[:-1]
        points.extend(ring[::max(1, ceil(len(ring) / 12))])
    return points[::max(1, ceil(len(points) / 16))]


def _candidate_positions(shape, sheet, clearance, thorough, search_limit):
    _, _, shape_max_x, shape_max_y = shape.bounds
    positions = {(0.0, 0.0), (sheet.used_length + clearance, 0.0), (0.0, sheet.used_width + clearance)}
    first = 0 if thorough else max(0, len(sheet.shapes) - (6 if search_limit else 16))
    for index in range(first, len(sheet.shapes)):
        placed = sheet.shapes[index]
        placed_min_x, placed_min_y, placed_max_x, placed_max_y = placed.bounds
        positions.update(product(
            (0.0, placed_max_x + clearance, placed_min_x, placed_min_x - shape_max_x - clearance,
             placed_max_x - shape_max_x),
            (0.0, placed_max_y + clearance, placed_min_y, placed_min_y - shape_max_y - clearance,
             placed_max_y - shape_max_y),
        ))
        polygons = [placed] if placed.geom_type == "Polygon" else placed.geoms
        for polygon in polygons:
            for hole in polygon.interiors:
                left, bottom, right, top = hole.bounds
                if right - left >= shape_max_x and top - bottom >= shape_max_y:
                    positions.add(((left + right - shape_max_x) / 2, (bottom + top - shape_max_y) / 2))
                    positions.add((left + clearance, bottom + clearance))
    return {(max(0.0, x), max(0.0, y)) for x, y in positions}


def _contour_contact_positions(sheet, contacts, thorough, clearance):
    if not contacts:
        return set()
    positions = set()
    neighbors = sheet.contact_points if thorough else sheet.contact_points[-2:]
    offsets = ((1, 1), (-1, 1), (1, -1), (-1, -1), (0, 1), (1, 0))
    for placed_points in neighbors:
        for (px, py), (sx, sy) in product(placed_points, contacts):
            x, y = px - sx, py - sy
            positions.update((max(0.0, x + dx * clearance), max(0.0, y + dy * clearance)) for dx, dy in offsets)
    return positions


def _position_on_sheet(shape, sheet, clearance, sheet_length, sheet_width, vertical, contacts, thorough, deadline,
                       search_limit):
    _, _, right, top = shape.bounds
    anchors = _candidate_positions(shape, sheet, clearance, thorough, search_limit)

    def search(positions, limit):
        viable = sorted(((x, y) for x, y in positions if x + right <= sheet_length + 1e-7
                         and y + top <= sheet_width + 1e-7), key=lambda p: p if vertical else (p[1], p[0]))
        if limit and len(viable) > limit:
            # Sample the full frontier as well as the first, lowest positions.
            head = limit // 2
            step = ceil((len(viable) - head) / (limit - head))
            viable = viable[:head] + viable[head::step]
        for index, (x, y) in enumerate(viable):
            if index % 64 == 0 and monotonic() >= deadline:
                raise PackingTimeout("Nesting reached the execution limit before finding a complete layout.")
            positioned = _translated(shape, x, y)
            if _fits(positioned, sheet, clearance):
                return positioned, x, y
        return None

    if thorough:
        return search(anchors | _contour_contact_positions(sheet, contacts, True, clearance), None)
    return search(anchors, search_limit) or search(
        _contour_contact_positions(sheet, contacts, False, clearance) - anchors,
        search_limit // 2 if search_limit else None,
    )


class _Footprints(list):
    """Footprints tried first, plus ``extra`` footprints that are tried only when these do not fit."""
    extra = ()


def _compact_layout(parts, order, clearance, length, width, vertical, thorough, deadline, search_limit=None):
    sheets = []
    blocked = {}
    dimension = 2 if vertical else 3
    for part_index in order:
        _, _, base_shape, quantity, _, footprints = parts[part_index]
        tiers = [sorted(footprints, key=lambda item: (item[1].bounds[dimension], item[0]))]
        if getattr(footprints, "extra", ()):
            tiers.append(sorted(footprints.extra, key=lambda item: (item[1].bounds[dimension], item[0])))
        failed = blocked.setdefault(base_shape.wkb, {}) if search_limit else {}
        filled_for_part = set()
        for _ in range(quantity):
            if monotonic() >= deadline:
                raise PackingTimeout("Nesting reached the execution limit before finding a complete layout.")
            recent_sheets = sheets if thorough else sheets[-(2 if search_limit else 8):]
            placed = None
            for tier, tier_footprints in enumerate(tiers):
                for sheet in recent_sheets:
                    key = (sheet, tier)
                    if (key in filled_for_part or failed.get(key) == len(sheet.shapes)
                            or sheet.area + base_shape.area > length * width + 1e-6):
                        continue
                    choices = []
                    for angle, footprint, contacts in tier_footprints:
                        position = _position_on_sheet(footprint, sheet, clearance, length, width, vertical, contacts,
                                                      thorough and not tier, deadline, 16 if tier else search_limit)
                        if position is None:
                            continue
                        shape, x, y = position
                        right, top = shape.bounds[2:]
                        score = (x, y, right, top) if vertical else (y, x, top, right)
                        choices.append((score, angle, shape, x, y, contacts))
                        if not thorough:
                            break
                    if choices:
                        _, angle, shape, x, y, contacts = min(choices, key=lambda choice: (choice[0], choice[1]))
                        placed = sheet, angle, shape, x, y, contacts
                        break
                    filled_for_part.add(key)
                    failed[key] = len(sheet.shapes)
                if placed:
                    break
            if placed:
                sheet, angle, shape, x, y, contacts = placed
            else:
                angle, shape, contacts = footprints[0]
                sheet = PackedSheet()
                sheets.append(sheet)
                x = y = 0.0
            sheet.add((part_index, angle, x, y), shape, contacts)
    return sheets


def _straight_edges(shape):
    polygons = [shape] if shape.geom_type == "Polygon" else shape.geoms
    edges = []
    for polygon in polygons:
        ring = list(orient(polygon.simplify(.05, preserve_topology=True), sign=1).exterior.coords)
        for start, end in zip(ring, ring[1:]):
            dx, dy = end[0] - start[0], end[1] - start[1]
            size = hypot(dx, dy)
            if size > .1:
                edges.append((size, start, end, dx / size, dy / size))
    return sorted(edges, key=lambda edge: -edge[0])[:12]


def _mating_offsets(first_edges, second_edges, clearance):
    offsets = set()
    for (_, start, end, tx, ty), (_, other_start, other_end, ux, uy) in product(first_edges, second_edges):
        if tx * ux + ty * uy > -.999999:
            continue
        # Opposite facing edges can meet along their shared tangent. Move
        # outward along the normal to preserve the full machining clearance.
        for a, b in ((start, other_end), (end, other_start)):
            x = a[0] - b[0] + ty * clearance
            y = a[1] - b[1] - tx * clearance
            offsets.add((x, y))
            if abs(tx) > .01:
                offsets.add((0.0, y - x / tx * ty))
            if abs(ty) > .01:
                offsets.add((x - y / ty * tx, 0.0))
        offsets.add(((start[0] + end[0] - other_start[0] - other_end[0]) / 2 + ty * clearance,
                     (start[1] + end[1] - other_start[1] - other_end[1]) / 2 - tx * clearance))
    return offsets


def _pair_footprints(footprints, clearance, length, width, deadline):
    # Only consider half turns explicitly allowed for this drawing.
    by_angle = {angle: shape for angle, shape, contacts in footprints if contacts}
    edges = {angle: _straight_edges(shape) for angle, shape in by_angle.items()}
    patterns = []
    for angle, first in by_angle.items():
        turned = round((angle + 180) % 360, 9)
        if turned not in by_angle or turned < angle:
            continue
        second = by_angle[turned]
        first_right, first_top = first.bounds[2:]
        second_right, second_top = second.bounds[2:]
        options = []
        for x, y in sorted(_mating_offsets(edges[angle], edges[turned], clearance + 4e-7)):
            if monotonic() >= deadline:
                raise PackingTimeout("Pair placement reached its execution limit.")
            left, bottom = min(0.0, x), min(0.0, y)
            span_x = max(first_right, x + second_right) - left
            span_y = max(first_top, y + second_top) - bottom
            area = span_x * span_y
            if (span_x > length + 1e-7 or span_y > width + 1e-7
                    or area >= .995 * (first_right * first_top + second_right * second_top)):
                continue
            shifted = _translated(second, x, y)
            if _separated(first, shifted, clearance):
                options.append((area, span_x, span_y, left, bottom, x, y, shifted))
        if not options:
            continue
        winners = [min(options, key=lambda row: row[:3]),
                   min(options, key=lambda row: (row[1], row[0])),
                   min(options, key=lambda row: (row[2], row[0]))]
        for _, _, _, left, bottom, x, y, shifted in {option[:7]: option for option in winners}.values():
            shape = _translated(first.union(shifted), -left, -bottom)
            patterns.append((shape, [(angle, -left, -bottom), (turned, x - left, y - bottom)]))
    return patterns


def _paired_layout(parts, patterns_by_part, clearance, length, width, deadline, search_limit, vertical):
    batches = []
    expansion = []
    for index, part in enumerate(parts):
        name, record, base_shape, quantity, profiles, footprints = part
        patterns = patterns_by_part.get(index)
        if patterns:
            options = [(i, shape, _contact_points(shape)) for i, (shape, _) in enumerate(patterns)]
            batches.append((name, record, options[0][1], quantity // 2, profiles, options))
            expansion.append((index, [members for _, members in patterns]))
            quantity %= 2
        if quantity:
            batches.append((name, record, base_shape, quantity, profiles, footprints))
            expansion.append((index, None))
    if not any(patterns for _, patterns in expansion):
        return None
    sheets = _compact_layout(batches, range(len(batches)), clearance, length, width, vertical, False, deadline, search_limit)
    for sheet in sheets:
        placements = []
        for batch, angle, x, y in sheet.placements:
            index, patterns = expansion[batch]
            members = patterns[angle] if patterns else [(angle, 0, 0)]
            placements.extend((index, rotation, x + dx, y + dy) for rotation, dx, dy in members)
        sheet.placements = placements
    return sheets


def _interlock_adjacent(sheets, parts, patterns_by_part, clearance, deadline):
    for sheet in sheets:
        placements = sheet.placements
        shapes = [_translated(parts[index][4][angle], x, y) for index, angle, x, y in placements]
        lines = {}
        for i, (index, angle, x, y) in enumerate(placements):
            if patterns_by_part.get(index):
                lines.setdefault((index, angle, 0, round(x, 6)), []).append((y, i))
                lines.setdefault((index, angle, 1, round(y, 6)), []).append((x, i))
        moved = set()
        for (index, angle, _, _), line in lines.items():
            line.sort()
            for (_, i), (_, j) in zip(line, line[1:]):
                if monotonic() >= deadline:
                    return
                if i in moved or j in moved:
                    continue
                a, b = shapes[i].bounds, shapes[j].bounds
                left, bottom = min(a[0], b[0]), min(a[1], b[1])
                width, height = max(a[2], b[2]) - left, max(a[3], b[3]) - bottom
                if width * height > 2.3 * parts[index][4][angle].envelope.area:
                    continue
                for shape, members in patterns_by_part[index]:
                    right, top = shape.bounds[2:]
                    if (angle not in {rotation for rotation, _, _ in members} or right > width + 1e-7
                            or top > height + 1e-7 or right * top >= .995 * width * height):
                        continue
                    shifted = _translated(shape, left, bottom)
                    if any(not _separated(shifted, other, clearance) for k, other in enumerate(shapes)
                           if k not in (i, j)):
                        continue
                    for position, (rotation, dx, dy) in zip((i, j), members):
                        x, y = left + dx, bottom + dy
                        placements[position] = (index, rotation, x, y)
                        shapes[position] = _translated(parts[index][4][rotation], x, y)
                    moved.update((i, j))
                    break


def _consolidate(sheets, parts, clearance, length, width, deadline):
    """Move parts from the emptiest sheets into free space on other sheets, dropping sheets that empty out.

    Greedy placement only looks at the last few sheets for big jobs, so earlier sheets keep unused gaps.
    """
    capacity = length * width
    # Paired layouts store one combined shape per pair; rebuild every sheet with one shape per part.
    rebuilt = []
    for sheet in sheets:
        fresh = PackedSheet()
        for part_index, angle, x, y in sheet.placements:
            contacts = next((c for a, _, c in [*parts[part_index][5], *getattr(parts[part_index][5], 'extra', ())]
                            if a == angle), [])
            fresh.add((part_index, angle, x, y), _translated(parts[part_index][4][angle], x, y), contacts)
        rebuilt.append(fresh)
    sheets[:] = rebuilt
    changed = True
    while changed and monotonic() < deadline:
        changed = False
        for donor in sorted(sheets, key=lambda sheet: sheet.area)[:6]:
            if len(sheets) < 2 or monotonic() >= deadline:
                break
            targets = [sheet for sheet in sheets if sheet is not donor]
            free = sum(capacity - sheet.area for sheet in targets)
            if donor.area > free:
                continue
            moves = []   # (target, donor placement index)
            order = sorted(range(len(donor.placements)), key=lambda i: -donor.shapes[i].area)
            ok = True
            for index in order:
                part_index = donor.placements[index][0]
                base_shape = parts[part_index][2]
                options = sorted([*parts[part_index][5], *getattr(parts[part_index][5], 'extra', ())],
                                 key=lambda item: item[1].bounds[2])
                placed = False
                for target in sorted(targets, key=lambda sheet: -sheet.area):
                    if target.area + base_shape.area > capacity + 1e-6:
                        continue
                    for angle, footprint, contacts in options:
                        try:
                            position = _position_on_sheet(footprint, target, clearance, length, width, False,
                                                          contacts, False, deadline, 24)
                        except PackingTimeout:
                            position = None
                            deadline = monotonic()
                        if position is not None:
                            shape, x, y = position
                            target.add((part_index, angle, x, y), shape, contacts)
                            moves.append(target)
                            placed = True
                            break
                    if placed or monotonic() >= deadline:
                        break
                if not placed:
                    ok = False
                    break
            if ok:
                sheets.remove(donor)
                changed = True
                break
            for target in reversed(moves):
                _remove_last(target)
    return sheets


def _guillotine_layout(parts, order, clearance, length, width):
    """Bounding-box layout using free rectangles across all sheets. It always completes quickly."""
    items = []
    for part_index in order:
        _, _, _, quantity, _, footprints = parts[part_index]
        items.extend([part_index] * quantity)
    items.sort(key=lambda i: -min(f[1].bounds[2] * f[1].bounds[3] for f in parts[i][5]))
    sheets, free_lists = [], []
    for part_index in items:
        footprints = parts[part_index][5]
        best = None
        for sheet_number, free in enumerate(free_lists):
            for rect_number, (fx, fy, fw, fh) in enumerate(free):
                for angle, shape, contacts in footprints:
                    right, top = shape.bounds[2:]
                    w, h = right + clearance, top + clearance
                    if w <= fw + 1e-7 and h <= fh + 1e-7:
                        score = (min(fw - w, fh - h), max(fw - w, fh - h))
                        if best is None or score < best[0]:
                            best = (score, sheet_number, rect_number, angle, shape, contacts)
            if best is not None:
                break
        if best is None:
            angle, shape, contacts = min(footprints, key=lambda f: f[1].bounds[2] * f[1].bounds[3])
            sheets.append(PackedSheet())
            # Only the outer edges may absorb the trailing clearance of a part.
            free_lists.append([(0.0, 0.0, length + clearance, width + clearance)])
            best = (None, len(sheets) - 1, 0, angle, shape, contacts)
        _, sheet_number, rect_number, angle, shape, contacts = best
        fx, fy, fw, fh = free_lists[sheet_number].pop(rect_number)
        right, top = shape.bounds[2:]
        w, h = right + clearance, top + clearance
        sheets[sheet_number].add((part_index, angle, fx, fy), _translated(shape, fx, fy), contacts)
        # Split the remaining L-shape along the shorter leftover side.
        if fw - w > fh - h:
            pieces = [(fx + w, fy, fw - w, fh), (fx, fy + h, w, fh - h)]
        else:
            pieces = [(fx + w, fy, fw - w, h), (fx, fy + h, fw, fh - h)]
        free_lists[sheet_number].extend(piece for piece in pieces if piece[2] > 1e-7 and piece[3] > 1e-7)
    return sheets


def _shelf_layout(parts, order, clearance, length, width):
    """Row-by-row layout on bounding boxes. It always completes, so a result is never lost to a timeout."""
    sheets = []
    sheet = None
    x = y = row_height = 0.0
    for part_index in order:
        _, _, _, quantity, _, footprints = parts[part_index]
        angle, shape, contacts = min(footprints, key=lambda item: (item[1].bounds[3], item[1].bounds[2]))
        right, top = shape.bounds[2:]
        for _ in range(quantity):
            if sheet is not None and x + right > length + 1e-7:
                x, y, row_height = 0.0, y + row_height + clearance, 0.0
            if sheet is None or y + top > width + 1e-7:
                sheet = PackedSheet()
                sheets.append(sheet)
                x = y = row_height = 0.0
            sheet.add((part_index, angle, x, y), _translated(shape, x, y), contacts)
            x += right + clearance
            row_height = max(row_height, top)
    return sheets


def _first_layout(parts, order, clearance, length, width, deadline, search_limit):
    """A complete layout, falling back to cheaper searches instead of failing on large or complex jobs."""
    start = monotonic()
    attempts = ((search_limit, start + .6 * (deadline - start)), (8, deadline))
    for limit, attempt_deadline in attempts:
        try:
            return _compact_layout(parts, order, clearance, length, width, False, False, attempt_deadline, limit)
        except PackingTimeout:
            continue
    candidates = [_guillotine_layout(parts, order, clearance, length, width),
                  _shelf_layout(parts, order, clearance, length, width)]
    return min(candidates, key=lambda sheets: len(sheets))


def _pack_group(parts, clearance, length, width, deadline):
    if not parts:
        return []
    count = sum(part[3] for part in parts)
    order = list(range(len(parts)))
    search_limit = 40 if count > 160 else None
    best = _first_layout(parts, order, clearance, length, width, deadline, search_limit)

    def score(sheets):
        return (len(sheets), round(sum(sheet.used_length * sheet.used_width for sheet in sheets), 6),
                sum(sheet.used_length + sheet.used_width for sheet in sheets))

    # Keep a complete layout available while looking for improvements.
    # The first layout is already complete; spend only as long on improving it as the job size justifies,
    # and very little when it already uses the fewest sheets the total part area allows.
    total_area = sum(part[2].area * part[3] for part in parts)
    lower_bound = max(1, ceil(total_area / (length * width)))
    budget = 1.5 if len(best) <= lower_bound else min(12, 2 + .15 * count)
    improvement_deadline = min(deadline - .5, monotonic() + budget)
    patterns_by_part = {}
    try:
        for index, part in enumerate(parts):
            if part[3] > 1:
                patterns_by_part[index] = _pair_footprints(part[5][:FREE_ROTATION_PAIR_ANGLES], clearance, length, width,
                                                           improvement_deadline)
        if any(patterns_by_part.values()):
            for vertical in (False, True):
                paired = _paired_layout(parts, patterns_by_part, clearance, length, width, improvement_deadline,
                                        search_limit, vertical)
                if score(paired) < score(best):
                    best = paired
    except PackingTimeout:
        pass
    if count <= 160:
        by_area = sorted(order, key=lambda index: -parts[index][2].area)
        for trial_order, vertical in ((order, True), (by_area, False)):
            try:
                candidate = _compact_layout(parts, trial_order, clearance, length, width, vertical,
                                            count <= 32, improvement_deadline)
            except PackingTimeout:
                break
            if score(candidate) < score(best):
                best = candidate
    if len(best) > 1 and monotonic() < deadline - .5:
        _consolidate(best, parts, clearance, length, width, min(deadline - .3, monotonic() + min(CONSOLIDATION_SECONDS, 2 + count / 200)))
    if any(patterns_by_part.values()):
        _interlock_adjacent(best, parts, patterns_by_part, clearance, min(deadline, monotonic() + 2))
    return [sheet.placements for sheet in best]


def _aligned_layout(parts, clearance, length, width, deadline, strategy, sweep=False):
    """Compare fitting orientations at the corners of maximal empty rectangles."""
    options = []
    for part in parts:
        sizes = {}
        for angle, shape, _ in [*part[5], *(part[5].extra if sweep else ())]:
            w, h = shape.bounds[2:]
            sizes.setdefault((round(w, 9), round(h, 9)), angle)
        options.append(sizes)
    def priority(i):
        w, h = min(options[i], key=lambda size: size[0] * size[1])
        return (max(w, h), w * h, min(w, h), w + h, parts[i][2].area)[strategy % 5]

    order = sorted(range(len(parts)), key=priority, reverse=True)
    sheets, spaces = [], []
    for i in order:
        for _ in range(parts[i][3]):
            if monotonic() >= deadline:
                raise PackingTimeout("Aligned layout search timed out.")
            for index in range(len(spaces) + 1):
                if index == len(spaces):
                    spaces.append([(0., 0., length, width)])
                    sheets.append([])
                free = spaces[index]
                choices = []
                for x, y, right, top in free:
                    for (w, h), angle in options[i].items():
                        dx, dy = right - x - w, top - y - h
                        if min(dx, dy) >= -1e-7:
                            if strategy % 3 == 0:
                                score = (y + h, x + w)
                            elif strategy % 3 == 1:
                                score = (min(dx, dy), max(dx, dy))
                            else:
                                score = ((right - x) * (top - y) - w * h, min(dx, dy))
                            choices.append((score, y, x, h, w, angle))
                if choices:
                    break
            _, y, x, h, w, angle = min(choices)
            sheets[index].append((i, angle, x, y))
            # Split every intersecting space, including overlapping alternatives.
            left, bottom, right, top = x - clearance, y - clearance, x + w + clearance, y + h + clearance
            remaining = set()
            for a, b, c, d in free:
                if a >= right or b >= top or c <= left or d <= bottom:
                    remaining.add((a, b, c, d))
                    continue
                if a < left:
                    remaining.add((a, b, left, d))
                if b < bottom:
                    remaining.add((a, b, c, bottom))
                if c > right:
                    remaining.add((right, b, c, d))
                if d > top:
                    remaining.add((a, top, c, d))
            spaces[index] = [rect for rect in remaining if not any(
                a <= rect[0] and b <= rect[1] and c >= rect[2] and d >= rect[3]
                for a, b, c, d in remaining if (a, b, c, d) != rect)]
    return sheets


def _row_pitch(first, second, clearance, vertical, deadline):
    """Find a safe advance along one common baseline, including sloped edges."""
    low, high = 0., first.bounds[2 + vertical] + clearance
    while high - low > 1e-5:
        if monotonic() >= deadline:
            raise PackingTimeout("Row search timed out.")
        middle = (low + high) / 2
        shifted = _translated(second, 0, middle) if vertical else _translated(second, middle, 0)
        if _separated(first, shifted, clearance):
            high = middle
        else:
            low = middle
    return high


def _horizontal_layout(parts, clearance, length, width, deadline):
    """Build left-to-right rows of similar height, keeping each row on one baseline."""
    options = {}
    for i, part in enumerate(parts):
        straight = [item for item in part[5] if not _off_axis(item[0])] or part[5]
        height = min(shape.bounds[3] for _, shape, _ in straight)
        options[i] = [(angle, shape) for angle, shape, _ in straight if shape.bounds[3] <= height + 1e-7]

    def dimensions(i):
        w, h = options[i][0][1].bounds[2:]
        return round(h, 5), round(w, 5)

    order = sorted(options, key=dimensions, reverse=True)
    pitches = {}

    def advance(i, a, j, b):
        key = i, a, j, b
        if key not in pitches:
            pitches[key] = _row_pitch(parts[i][4][a], parts[j][4][b], clearance, False, deadline)
        return pitches[key]

    sheets = []
    row = PackedSheet()
    skyline = []
    y = 0.
    for i in order:
        for remaining in range(parts[i][3], 0, -1):
            if monotonic() >= deadline:
                raise PackingTimeout("Horizontal row search timed out.")
            choices = []
            for angle, shape in options[i]:
                w = shape.bounds[2]
                x = 0.
                if row.placements:
                    j, prev, left, _ = row.placements[-1]
                    x = left + advance(j, prev, i, angle)
                    # A deep notch can reach past the preceding part.
                    if not _fits(_translated(shape, x, 0), row, clearance):
                        x = row.used_length + clearance
                # Look ahead one copy to choose the tighter end of a tapered pair.
                reach = w
                if remaining > 1:
                    reach = min(advance(i, angle, i, b) + other.bounds[2] for b, other in options[i])
                choices.append((x + w > length + 1e-7, x + reach, x, angle, shape))
            overflow, _, x, angle, shape = min(choices, key=lambda item: item[:4])
            # Keep a run of small copies together when it fits on a fresh line.
            run = remaining * (shape.bounds[2] + clearance) - clearance
            fresh = (remaining == parts[i][3] and remaining >= 3 and row.placements
                     and run <= length and x + run > length)
            if overflow or fresh:
                row = PackedSheet()
                _, _, _, angle, shape = min(choices, key=lambda item: (item[1] - item[2], item[3]))
                # Start a shorter row above the low end of the previous row if
                # the entire remaining span is clear from there to the right edge.
                x = 0.
                highest = max(top for top, _ in skyline)
                for top, right in sorted(skyline, reverse=True):
                    y = top + clearance
                    if max(x, right + clearance) + shape.bounds[2] > length + 1e-7:
                        break
                    x = max(x, right + clearance)
                if fresh or y + shape.bounds[3] > highest + 1e-7:
                    x, y = 0., highest + clearance
                skyline = [(top, right) for top, right in skyline if top + clearance > y]
            if not sheets or y + shape.bounds[3] > width + 1e-7:
                sheets.append([])
                skyline = []
                row = PackedSheet()
                x = y = 0.
            row.add((i, angle, x, 0.), _translated(shape, x, 0.), [])
            skyline.append((y + shape.bounds[3], x + shape.bounds[2]))
            sheets[-1].append((i, angle, x, y))
    return sheets


def _repeat_rows(parts, clearance, length, width, deadline, vertical=False):
    """Pack alternating runs as single rectangles, then restore the individual contours."""
    batches, expansion = [], []
    capacity = width if vertical else length
    grouped = False
    for index, part in enumerate(parts):
        quantity = part[3]
        best = None
        if quantity >= 3:
            profiles = {angle: shape for angle, shape, contacts in part[5] if contacts}
            for angle, first in profiles.items():
                turn = _angle_key(angle + 180)
                if turn not in profiles or turn < angle:
                    continue
                second = profiles[turn]
                span = max(first.bounds[2 + vertical], second.bounds[2 + vertical])
                depth = max(first.bounds[3 - vertical], second.bounds[3 - vertical])
                forward = _row_pitch(first, second, clearance, vertical, deadline)
                backward = _row_pitch(second, first, clearance, vertical, deadline)
                # Copies two positions apart must also clear each other.
                period = max(span + clearance, forward + backward)
                if period >= 1.99 * (span + clearance):
                    continue
                start, other, gap = (angle, turn, forward) if forward <= backward else (turn, angle, backward)
                pairs = max(0, int((capacity - span + 1e-7) // period))
                count = min(quantity, 2 * pairs + 1 + int(pairs * period + gap + span <= capacity + 1e-7))
                if count < 3:
                    continue
                extent = ((count - 1) // 2) * period + (gap if count % 2 == 0 else 0) + span
                key = (extent * depth / count, -count, depth, start)
                if best is None or key < best[0]:
                    best = key, count, extent, depth, start, other, gap, period
        if best:
            grouped = True
            _, count, extent, depth, start, other, gap, period = best
            members = []
            for j in range(count):
                offset = (j // 2) * period + (gap if j % 2 else 0.)
                members.append((other if j % 2 else start, 0. if vertical else offset, offset if vertical else 0.))
            envelope = box(0, 0, depth, extent) if vertical else box(0, 0, extent, depth)
            batches.append((*part[:2], envelope, quantity // count, {0: envelope}, [(0, envelope, [])]))
            expansion.append((index, [members]))
            quantity %= count
        elif quantity == 2:
            # Large matching panels can also nest head-to-tail above a row.
            patterns = _pair_footprints(part[5][:FREE_ROTATION_PAIR_ANGLES], clearance, length, width, deadline)
            if patterns:
                grouped = True
                options = [(j, shape, []) for j, (shape, _) in enumerate(patterns)]
                batches.append((*part[:2], options[0][1], 1, {j: s for j, s, _ in options}, options))
                expansion.append((index, [members for _, members in patterns]))
                continue
        if quantity:
            batches.append((*part[:3], quantity, *part[4:]))
            expansion.append((index, None))
    if not grouped:
        return
    for strategy in (0, 1, 4):
        layout = _aligned_layout(batches, clearance, length, width, deadline, strategy)
        result = []
        for sheet in layout:
            placements = []
            for batch, angle, x, y in sheet:
                index, patterns = expansion[batch]
                members = patterns[angle] if patterns else [(angle, 0, 0)]
                placements.extend((index, a, x + dx, y + dy) for a, dx, dy in members)
            result.append(placements)
        yield result


def _settle(shape, x, y, sheet, clearance, step, deadline):
    """Slide a valid placement towards both stock edges using vector clearance tests."""
    while step >= .01 and monotonic() < deadline:
        moved = False
        for dx, dy in ((step, 0), (0, step)):
            nx, ny = max(0., x - dx), max(0., y - dy)
            if (nx, ny) != (x, y) and _fits(_translated(shape, nx, ny), sheet, clearance):
                x, y, moved = nx, ny, True
        if not moved:
            step /= 2
    return x, y


def _raster_layout(parts, order, clearance, length, width, deadline, mode=0, max_angles=40,
                   prefer_half_turn=False):
    """First-fit nesting of the real part outlines at every allowed angle.

    Each sheet keeps a raster of the occupied area (cut-outs inside parts stay free, so smaller parts can sit in
    them). Template matching finds where a rotated part fits, the exact outline test then confirms the position,
    and the part is slid against its neighbours so the coarse grid does not waste material. ``mode`` 0 fills
    along the sheet length from the bottom, mode 1 fills upwards from the left edge.
    """
    import cv2
    import numpy as np

    cell = max(length, width) / 400
    grid_w, grid_h = int(ceil(length / cell)) + 1, int(ceil(width / cell)) + 1
    radius = int(ceil(clearance / cell)) if clearance > 1e-9 else 0
    kernel = np.ones((2 * radius + 1, 2 * radius + 1), np.uint8) if radius else None

    def paint(mask, shape, dx=0.0, dy=0.0):
        for polygon in ([shape] if shape.geom_type == "Polygon" else shape.geoms):
            rings = [np.rint((np.asarray(ring.coords) + (dx, dy)) / cell).astype(np.int32)
                     for ring in [polygon.exterior, *polygon.interiors]]
            cv2.fillPoly(mask, rings, 1)

    templates = {}

    def angles_for(i):
        everything = [*parts[i][5], *parts[i][5].extra]
        if len(everything) > max_angles:
            primary = len(parts[i][5])
            rest = everything[primary:]
            stride = max(1, len(rest) / max(1, max_angles - primary))
            everything = everything[:primary] + [rest[int(k * stride)] for k in range(max(0, max_angles - primary))
                                                if int(k * stride) < len(rest)]
        return everything

    def template(i, angle, shape):
        key = i, angle
        if key not in templates:
            w, h = shape.bounds[2:]
            image = np.zeros((int(ceil(h / cell)) + 1, int(ceil(w / cell)) + 1), np.float32)
            paint(image, shape)
            templates[key] = image
        return templates[key]

    sheets = []      # (PackedSheet, occupancy mask)

    def try_sheet(i, sheet, mask):
        candidates = []
        for angle, shape, contacts in angles_for(i):
            w, h = shape.bounds[2:]
            image = template(i, angle, shape)
            if image.shape[0] > mask.shape[0] or image.shape[1] > mask.shape[1]:
                continue
            free = cv2.matchTemplate(mask, image, cv2.TM_CCORR) < .5
            # nonzero already visits cells in row order. Transpose for a vertical sweep.
            rows, cols = np.nonzero(free if mode == 0 else free.T)
            for row, col in zip(rows[:3], cols[:3]):
                if mode:
                    row, col = col, row
                x, y = float(col) * cell, float(row) * cell
                key = (y + h, x + w) if mode == 0 else (x + w, y + h)
                candidates.append((key, angle, shape, contacts, x, y, w, h))
        # Verify the best raster positions with the exact outlines; only the winner is slid into contact.
        # Equal bounding boxes can expose very different pockets for the next part.
        offset = 180 if prefer_half_turn else 0
        for _, angle, shape, contacts, x, y, w, h in sorted(
                candidates, key=lambda item: (item[0], (item[1] + offset) % 360)):
            if monotonic() >= deadline:
                raise PackingTimeout("Raster layout search timed out.")
            x, y = min(x, length - w), min(y, width - h)
            if not _fits(_translated(shape, x, y), sheet, clearance):
                continue
            x, y = _settle(shape, x, y, sheet, clearance, 2 * cell, deadline)
            sheet.add((i, angle, x, y), _translated(shape, x, y), [])
            paint(mask, shape, x, y)
            return True
        return False

    def refresh(sheet, mask):
        mask[:] = 0
        for shape in sheet.shapes:
            paint(mask, shape)
        if kernel is not None:
            mask[:] = cv2.dilate(mask, kernel)

    for i in order:
        for _ in range(parts[i][3]):
            if monotonic() >= deadline:
                raise PackingTimeout("Raster layout search timed out.")
            placed = False
            for sheet, mask in sheets:
                if sheet.area + parts[i][2].area > length * width:
                    continue
                if try_sheet(i, sheet, mask):
                    placed = True
                    if kernel is not None:
                        refresh(sheet, mask)
                    break
            if not placed:
                sheet, mask = PackedSheet(), np.zeros((grid_h, grid_w), np.float32)
                sheets.append((sheet, mask))
                if not try_sheet(i, sheet, mask):
                    angle, shape, _ = parts[i][5][0]
                    sheet.add((i, angle, 0.0, 0.0), shape, [])
                    paint(mask, shape)
                if kernel is not None:
                    refresh(sheet, mask)
    return [sheet.placements for sheet, _ in sheets]


def _raster_orders(parts):
    """Part orders worth trying: big outlines first (a plate with a window counts at full size), long parts first."""
    def envelope(i):
        shape = parts[i][2]
        return sum(Polygon(polygon.exterior).area for polygon in ([shape] if shape.geom_type == "Polygon" else shape.geoms))

    def longest(i):
        left, bottom, right, top = parts[i][2].bounds
        return max(right - left, top - bottom)

    indices = list(range(len(parts)))
    base = sorted(indices, key=lambda i: -envelope(i))
    yield base
    yield sorted(indices, key=lambda i: (-round(longest(i) / 300), -envelope(i)))
    yield sorted(indices, key=lambda i: -parts[i][2].area)
    generator = Random(len(parts) * 7919)
    while True:
        order = base[:]
        reach = max(2, min(len(order) - 1, len(order) // 2))
        for _ in range(max(2, len(order) // 8)):
            a = generator.randrange(reach)
            b = min(len(order) - 1, a + generator.randrange(1, 4))
            order[a], order[b] = order[b], order[a]
        yield order


def _off_axis(angle):
    return abs(angle - round(angle / 90) * 90) > 1e-6


def _layout_score(sheets, parts, length=None, width=None):
    used = 0.0
    strip = 0.0
    aligned = 0
    spread = 0.0
    tilted = 0
    for placements in sheets:
        right = top = 0.0
        lines = set()
        for part_index, angle, x, y in placements:
            bounds = parts[part_index][4][angle].bounds
            # Count shared baselines for repeated parts, including half turns.
            row = (part_index, round(angle % 180, 5), 'y', round(y, 3))
            column = (part_index, round(angle % 180, 5), 'x', round(x, 3))
            aligned += int(row in lines) + .25 * int(column in lines)
            lines.update((row, column))
            spread += x + y + (bounds[2] + bounds[3]) / 2
            tilted += int(_off_axis(angle))
            right, top = max(right, x + bounds[2]), max(top, y + bounds[3])
        used += right * top
        # Fill vertically: the stock consumed is the full-width slice up to the right edge of the nest, so the
        # offcut left on the plate is one wide piece rather than a thin strip above a row layout.
        strip += (.5 * width * right + .5 * (length or right) * top) if width else (length or right) * top
    # Reward a continuous offcut above the nest while still charging for gaps
    # within its bounding rectangle. Sheet count always takes precedence.
    count = max(1, sum(map(len, sheets)))
    cost = (.72 * used + .28 * strip) * (1 + (.08 * tilted - .04 * aligned) / count)
    return len(sheets), round(cost, 3), round(used, 3), tilted, -aligned, round(spread, 3)


def _compact_remnant(placements, parts, clearance, length, width, deadline):
    """Repack a partially emptied sheet to expose a continuous strip of stock."""
    indices = [p[0] for p in placements]
    singles = [(*parts[i][:3], 1, *parts[i][4:]) for i in indices]
    best = _layout_score([placements], parts, length, width)
    for strategy in range(6):
        for sweep in (False, True):
            try:
                candidate = _aligned_layout(singles, clearance, length, width, deadline, strategy, sweep)
            except PackingTimeout:
                return placements
            if len(candidate) != 1:
                continue
            restored = [(indices[i], a, x, y) for i, a, x, y in candidate[0]]
            score = _layout_score([restored], parts, length, width)
            if score < best:
                best = score
                placements = restored
    return placements


def _fill_contour_gaps(layout, parts, clearance, length, width, deadline):
    """Use coarse masks to locate gaps, accepting moves only after exact contour checks."""
    import cv2
    import numpy as np

    def paint(mask, shape, cell):
        polygons = [shape] if shape.geom_type == "Polygon" else shape.geoms
        for polygon in polygons:
            rings = [np.rint(np.asarray(ring.coords) / cell).astype(np.int32)
                     for ring in [polygon.exterior, *polygon.interiors]]
            cv2.fillPoly(mask, rings, 1)

    sheets = []
    for placements in layout:
        sheet = PackedSheet()
        for i, angle, x, y in placements:
            sheet.add((i, angle, x, y), _translated(parts[i][4][angle], x, y), [])
        sheets.append(sheet)
    sheets.sort(key=lambda sheet: -sheet.area)
    masks = {}

    def try_gap(target, i, until, current=None):
        limit_x, limit_y = target.used_length, target.used_width
        if current:
            _, old_angle, old_x, old_y = current
            old_shape = parts[i][4][old_angle]
            limit_x = max(limit_x, old_x + old_shape.bounds[2])
            limit_y = max(limit_y, old_y + old_shape.bounds[3])
        if parts[i][2].area > limit_y * limit_x - target.area + 1e-7:
            return False
        # Use the occupied region as the scale, so small jobs on large stock
        # retain enough resolution to see their notches and internal cutouts.
        cell = max(limit_x, limit_y) / 320
        if target not in masks:
            mask = np.zeros((int(limit_y / cell) + 1, int(limit_x / cell) + 1), np.uint8)
            for shape in target.shapes:
                paint(mask, shape, cell)
            radius = int(clearance / cell)
            if radius:
                if radius >= max(mask.shape):
                    return False
                mask = cv2.dilate(mask, np.ones((2 * radius + 1, 2 * radius + 1), np.uint8))
            masks[target] = mask
        mask = masks[target]

        def rank(angle, x, y, w, h):
            return (max(target.used_length, x + w) * max(target.used_width, y + h),
                    _off_axis(angle), y + h, x + w)

        best = None
        if current:
            # The original location may be in a slot too tight for the raster to see.
            x, y = _settle(old_shape, old_x, old_y, target, clearance, cell * 4, until)
            best = rank(old_angle, x, y, *old_shape.bounds[2:]), (i, old_angle, x, y), old_shape
        for angle, shape, _ in [*parts[i][5], *parts[i][5].extra]:
            if monotonic() >= until:
                break
            w, h = shape.bounds[2:]
            if w > limit_x or h > limit_y or (best and rank(angle, 0, 0, w, h) >= best[0]):
                continue
            template = np.zeros((int(h / cell) + 1, int(w / cell) + 1), np.uint8)
            paint(template, shape, cell)
            overlap = cv2.matchTemplate(mask, template, cv2.TM_CCORR)
            # Sample the lower-left corners of distinct pockets as well as the
            # first few cells. Adjacent samples alone often hit the same obstacle.
            free = overlap < .5
            corners = free.copy()
            corners[1:] &= ~free[:-1]
            corners[:, 1:] &= ~free[:, :-1]
            rows, cols = np.nonzero(corners)
            for row, col in zip(rows[:12], cols[:12]):
                x, y = float(col) * cell, float(row) * cell
                score = rank(angle, x, y, w, h)
                if x + w > limit_x or y + h > limit_y or (best and score >= best[0]):
                    continue
                for dx, dy in ((0, 0), (cell, 0), (0, cell), (cell, cell)):
                    nx, ny = x + dx, y + dy
                    score = rank(angle, nx, ny, w, h)
                    if nx + w > limit_x or ny + h > limit_y or (best and score >= best[0]):
                        continue
                    if _fits(_translated(shape, nx, ny), target, clearance):
                        best = score, (i, angle, nx, ny), shape
                        break
        if best:
            _, (_, angle, x, y), shape = best
            x, y = _settle(shape, x, y, target, clearance, 2 * cell, until)
            target.add((i, angle, x, y), _translated(shape, x, y), [])
            masks.pop(target, None)
            return True
        return False

    move_deadline = deadline - max(0, (deadline - monotonic()) * .35)
    for index in range(len(sheets) - 1, 0, -1):
        donor = sheets[index]
        remaining = []
        for placement in sorted(donor.placements, key=lambda p: -parts[p[0]][2].area):
            if monotonic() >= move_deadline or not any(try_gap(target, placement[0], move_deadline)
                                                       for target in sheets[:index]):
                remaining.append(placement)
        donor.placements = remaining
    masks.clear()
    for number, sheet in enumerate(reversed(sheets)):
        if sheet.placements and monotonic() < deadline:
            now = monotonic()
            until = now + (deadline - now) / (len(sheets) - number)
            placements = _compact_remnant(sheet.placements[:], parts, clearance, length, width,
                                           now + (until - now) * .2)
            sheet.placements = placements
            if len(placements) < 2:
                continue
            # Rebuild from the surviving placements after transfers. Removing one
            # part at a time lets us test its alternatives against every neighbour.
            shapes = [_translated(parts[i][4][a], x, y) for i, a, x, y in placements]
            for _ in range(2):
                changed = False
                order = sorted(range(len(shapes)), key=lambda j: -sum(shapes[j].bounds[2:]))
                for j in order:
                    if monotonic() >= until:
                        break
                    target = PackedSheet()
                    for k, shape in enumerate(shapes):
                        if k != j:
                            target.add(placements[k], shape, [])
                    original = placements[j]
                    if try_gap(target, original[0], until, original):
                        placements[j], shapes[j] = target.placements[-1], target.shapes[-1]
                        changed |= placements[j] != original
                    masks.pop(target, None)
                if not changed or monotonic() >= until:
                    break
    return [sheet.placements for sheet in sheets if sheet.placements]


def _search_layouts(parts, fallback_parts, clearance, length, width, deadline):
    """Use horizontal rows as a baseline, then search for tighter contour fits."""
    if not parts:
        return [], parts
    best = None
    try:
        horizontal = _horizontal_layout(parts, clearance, length, width, min(deadline, monotonic() + 2))
        score = _layout_score(horizontal, parts, length, width)
        best = score, horizontal, parts
        area = sum(part[2].area * part[3] for part in parts)
        # Skip further search only for a nearly solid strip, not just a low sheet count.
        if len(horizontal) == 1 and area >= .985 * length * max(
                y + parts[i][4][a].bounds[3] for i, a, _, y in horizontal[0]):
            return horizontal, parts
    except PackingTimeout:
        pass
    if not fallback_parts:
        try:
            baseline = _pack_group(parts, clearance, length, width, deadline)
            score = _layout_score(baseline, parts, length, width)
            if best is None or score < best[0]:
                best = score, baseline, parts
        except PackingTimeout:
            if best is None:
                raise
    if any(part[3] >= 3 for part in parts):
        row_deadline = min(deadline, monotonic() + 2)
        try:
            for vertical in (False, True):
                for candidate in _repeat_rows(parts, clearance, length, width, row_deadline, vertical):
                    score = _layout_score(candidate, parts, length, width)
                    if best is None or score < best[0]:
                        best = score, candidate, parts
        except PackingTimeout:
            pass
    if not fallback_parts:
        return best[1], parts
    count = sum(part[3] for part in parts)
    gap_budget = min(20, max(0, deadline - monotonic()) * .45) if count > 1 else 0
    deadline -= gap_budget
    start = monotonic()
    first_deadline = start + .5 * (deadline - start)
    # Keep a fast, orderly baseline before spending the budget on contour searches.
    for trial in range(30):
        sweep = trial % 2 == 1
        aligned = parts if sweep else fallback_parts
        try:
            candidate = _aligned_layout(aligned, clearance, length, width, min(first_deadline, start + 4),
                                        trial // 2, sweep)
        except PackingTimeout:
            break
        score = _layout_score(candidate, aligned, length, width)
        if best is None or score < best[0]:
            best = score, candidate, aligned
    # Try several orders with straight outlines first. Otherwise a slightly lower
    # diagonal placement can win every local choice and leave a jagged frontier.
    raster_deadline = monotonic() + min(20, max(0, deadline - monotonic()) * .3) if len(parts) > 1 else 0
    straight_deadline = monotonic() + max(0, raster_deadline - monotonic()) * .35
    if len(parts) > 1 and monotonic() < straight_deadline:
        straight = []
        for part in parts:
            options = _Footprints(item for item in part[5] if not _off_axis(item[0]))
            straight.append((*part[:5], options or _Footprints(part[5][:1])))
        seen = set()
        try:
            for trial, order in enumerate(_raster_orders(straight)):
                if trial >= 12 or len(seen) >= 5 or monotonic() >= straight_deadline:
                    break
                if tuple(order) in seen:
                    continue
                seen.add(tuple(order))
                for mode, turn in ((0, False), (0, True), (1, False)):
                    candidate = _raster_layout(straight, order, clearance, length, width, straight_deadline,
                                               mode, prefer_half_turn=turn)
                    score = _layout_score(candidate, parts, length, width)
                    if best is None or score < best[0]:
                        best = score, candidate, parts
        except (PackingTimeout, ImportError):
            pass
    # Keep free angles available for tight pockets and reductions in sheet count.
    lower_bound = max(1, ceil(sum(part[2].area * part[3] for part in parts) / (length * width)))
    stale = 0
    try:
        for tries, order in enumerate(_raster_orders(parts)):
            # Even at the sheet-count lower bound, try both directions for a larger offcut.
            if monotonic() >= raster_deadline or tries >= 16 or stale >= 5 or (
                    tries >= 2 and best and best[0][0] <= lower_bound):
                break
            candidate = _raster_layout(parts, order, clearance, length, width, raster_deadline, mode=tries % 2)
            score = _layout_score(candidate, parts, length, width)
            if best is None or score < best[0]:
                best, stale = (score, candidate, parts), 0
            else:
                stale += 1
    except (PackingTimeout, ImportError):
        pass
    for candidate_parts, limit in ((fallback_parts, first_deadline), (parts, deadline)):
        if best is not None:
            limit = min(limit, monotonic() + 12)
        try:
            candidate = _pack_group(candidate_parts, clearance, length, width, limit)
        except PackingTimeout:
            if best is None and candidate_parts is parts:
                raise
            continue
        score = _layout_score(candidate, candidate_parts, length, width)
        if best is None or score < best[0]:
            best = score, candidate, candidate_parts
    if gap_budget > 0:
        compact = _fill_contour_gaps(best[1], parts, clearance, length, width,
                                     min(deadline + gap_budget, monotonic() + gap_budget))
        if _layout_score(compact, parts, length, width) < best[0]:
            return compact, parts
    return best[1], best[2]


# --------------------------------------------------------------------------------------------------------------
# Tightening stage. A sheet that is not full is re-nested inside a smaller and smaller rectangle, so its parts end
# up as one compact block and the rest of the sheet stays a single reusable offcut instead of being scattered
# between parts. Every candidate is re-checked against the exact outlines, so nothing here can introduce an
# overlap, a clearance violation or a part outside the sheet.
# --------------------------------------------------------------------------------------------------------------
SQUEEZE_SECONDS = 10
SQUEEZE_SHARE = .2
SQUEEZE_MIN_PARTS = 8          # small sets keep the engine's established row layout
SQUEEZE_MIN_SAVING = .75      # keep the squeeze only if it cuts the length used by at least 25%


def _extent(placements, parts):
    """Right and top edge of the rectangle that encloses a sheet's placed parts."""
    right = top = 0.0
    for i, angle, x, y in placements:
        bounds = parts[i][4][angle].bounds
        right, top = max(right, x + bounds[2]), max(top, y + bounds[3])
    return right, top


def _sheet_is_valid(placements, parts, clearance, length, width):
    """Exact check: inside the sheet, and every pair of outlines at least ``clearance`` apart."""
    sheet = PackedSheet()
    for i, angle, x, y in placements:
        shape = _translated(parts[i][4][angle], x, y)
        min_x, min_y, max_x, max_y = shape.bounds
        if (min_x < -1e-7 or min_y < -1e-7 or max_x > length + 1e-7 or max_y > width + 1e-7
                or not _fits(shape, sheet, clearance)):
            return False
        sheet.add((i, angle, x, y), shape, [])
    return True


STRAIGHT_REPACK_SECONDS = 12   # time for repacking all sheets into straight columns
STRAIGHT_MIN_PARTS = 3


def _repack_straight(sheets, parts, clearance, length, width, deadline):
    """Replace a sheet by a straight-column repack of the same parts when that is a smaller, valid block."""
    from app.maxrects import MIN_GAIN, repack

    result = [list(sheet) for sheet in sheets]
    pending = [k for k, sheet in enumerate(result) if len(sheet) >= STRAIGHT_MIN_PARTS]
    for number, k in enumerate(pending):
        budget = (deadline - monotonic()) / (len(pending) - number)
        if budget < .2:
            break
        right, top = _extent(result[k], parts)
        best_area = right * top
        until = monotonic() + budget
        try:
            candidates = sorted(repack(result[k], parts, clearance, length, width, until, _off_axis),
                                key=lambda c: (c[0] * c[1], c[0]))
            for c_right, c_top, candidate in candidates[:6]:
                if c_right * c_top >= best_area * (1 - MIN_GAIN):
                    break
                if _sheet_is_valid(candidate, parts, clearance, length, width):
                    result[k] = candidate
                    break
        except Exception:  # noqa: BLE001 - an optional improvement must never lose a layout
            continue
    return result


def _is_loose(placements, parts, sheet_area):
    """A sheet worth squeezing: several parts, well short of full, and not already a tight block."""
    if len(placements) < SQUEEZE_MIN_PARTS:
        return False
    area = sum(parts[i][2].area for i, *_ in placements)
    right, top = _extent(placements, parts)
    return area < .8 * sheet_area and area < .9 * right * top


def _single_sheet_layouts(singles, clearance, length, width, until):
    """Layouts of ``singles`` inside one length x width rectangle, from the fast packers.

    Yields lists of sheets; callers keep only those with exactly one sheet. A packer that finds a part cannot
    fit the rectangle at any orientation is skipped, and a packer that runs out of time ends the search.
    """
    for strategy in range(5):
        for sweep in (False, True):
            if monotonic() >= until:
                return
            try:
                yield _aligned_layout(singles, clearance, length, width, until, strategy, sweep)
            except PackingTimeout:
                return
            except (ValueError, IndexError):
                continue
    count = len(singles)
    by_area = sorted(range(count), key=lambda index: -singles[index][2].area)
    for vertical in (False, True):
        for order in (list(range(count)), by_area):
            if monotonic() >= until:
                return
            try:
                yield [sheet.placements for sheet in _compact_layout(
                    singles, order, clearance, length, width, vertical, count <= 24, until)]
            except PackingTimeout:
                return
    # The raster packer follows the real outlines, so angled parts settle against each other. Filling along the
    # length (mode 0) gives wide strips and filling up the width (mode 1) gives compact blocks; both are tried.
    try:
        straight = []
        for part in singles:
            options = _Footprints(item for item in part[5] if not _off_axis(item[0]))
            straight.append((*part[:5], options or _Footprints(part[5][:1])))
        orders = _raster_orders(singles) if count > 1 else iter(())
        for trial, order in enumerate(orders):
            if trial >= 2:
                return
            for pool in (straight, singles):
                for mode, turn in ((1, False), (0, False), (1, True), (0, True)):
                    if monotonic() >= until:
                        return
                    yield _raster_layout(pool, order, clearance, length, width, until, mode, prefer_half_turn=turn)
    except (PackingTimeout, ImportError):
        return


def _consumed(placements, parts):
    """(length, width) of stock a sheet's parts use; the strip of stock to their right stays reusable."""
    return _extent(placements, parts)


def _squeeze_sheet(placements, parts, clearance, length, width, deadline):
    """Re-nest one sheet's parts as a compact block that uses as little of the sheet as possible.

    The shortest length of the full-width plate comes first, since the rest of the plate stays as one reusable
    offcut; the height of the block is then trimmed. The best valid result found is kept.
    """
    indices = [p[0] for p in placements]
    singles = [(*parts[i][:3], 1, *parts[i][4:]) for i in indices]
    area = sum(parts[i][2].area for i in indices)
    best = list(placements)
    container = [length, width]

    def better(candidate, reference, axis):
        right, top = _consumed(candidate, parts)
        ref_right, ref_top = _consumed(reference, parts)
        first, second = ((right, top), (ref_right, ref_top)) if axis == 0 else ((top, right), (ref_top, ref_right))
        return first[0] < second[0] - 1 or (first[0] <= second[0] + 1 and first[1] < second[1] - 1)

    for axis in (0, 1):
        hi = min(_consumed(best, parts)[axis], container[axis])
        lo = area / container[1 - axis]
        probe, failed = hi * .85, False
        for _ in range(6):
            if monotonic() >= deadline or hi - lo < .02 * hi:
                break
            size = list(container)
            size[axis] = probe = max(probe, lo)
            until = min(deadline, monotonic() + min(5., max(.5, (deadline - monotonic()) / 2.5)))
            found = None
            for sheets in _single_sheet_layouts(singles, clearance, size[0], size[1], until):
                if len(sheets) != 1:
                    continue
                restored = [(indices[i], a, x, y) for i, a, x, y in sheets[0]]
                if (found is None or better(restored, found, axis)) \
                        and _sheet_is_valid(restored, parts, clearance, size[0], size[1]):
                    found = restored
            if found:
                hi = min(hi, _consumed(found, parts)[axis])
                if better(found, best, axis):
                    best = found
                probe = (lo + hi) / 2 if failed else hi * .85
            else:
                failed, lo = True, max(lo, probe)
                probe = (lo + hi) / 2
        container[axis] = min(container[axis], _consumed(best, parts)[axis])
    # Re-arranging a sheet is only worth it for a real saving; small gains are not worth giving up the
    # engine's usual row layout, which keeps long edges and copies of a part together.
    if _consumed(best, parts)[0] > SQUEEZE_MIN_SAVING * _consumed(placements, parts)[0]:
        return list(placements)
    return best


def _tighten_layout(layout, parts, clearance, length, width, deadline):
    """Squeeze every loose sheet, least-filled work first, within the time that remains."""
    loose = [k for k, sheet in enumerate(layout) if _is_loose(sheet, parts, length * width)]
    deadline = min(deadline, monotonic() + SQUEEZE_SECONDS)
    result = [list(sheet) for sheet in layout]
    for number, k in enumerate(loose):
        left = deadline - monotonic()
        if left < .3:
            break
        try:
            result[k] = _squeeze_sheet(result[k], parts, clearance, length, width,
                                       monotonic() + left / (len(loose) - number))
        except (PackingTimeout, GEOSException):
            continue
    return result


def _block_cost(right, top):
    """Balance occupied area and aspect ratio without favoring a sheet axis."""
    area = right * top
    return area + min(.35 * area, .18 * (right - top) ** 2)


def _block_sheet(placements, parts, clearance, length, width, deadline, stock_sizes):
    """Try compact rectangles and opposing contour pairs on an already complete sheet."""
    from collections import Counter

    expected = Counter(i for i, *_ in placements)
    right, top = _extent(placements, parts)
    # Do not turn a layout that fits narrower stock into one needing a larger sheet.
    length, width = min(((w, h) for w, h in stock_sizes if w >= right - 1e-7 and h >= top - 1e-7),
                        key=lambda size: size[0] * size[1], default=(length, width))
    indices = sorted(expected)
    best = placements
    best_score = _block_cost(right, top), right * top, right
    area_limit = right * top * 1.05
    area = sum(parts[i][2].area * expected[i] for i in indices)
    if best_score[0] <= area * 1.001:
        return best

    def consider(layout):
        nonlocal best, best_score
        if len(layout) != 1 or len(layout[0]) != len(placements):
            return
        candidate = [(indices[i], a, x, y) for i, a, x, y in layout[0]]
        w, h = _extent(candidate, parts)
        score = _block_cost(w, h), w * h, w
        if (score < best_score and w * h <= area_limit
                and Counter(i for i, *_ in candidate) == expected
                and _sheet_is_valid(candidate, parts, clearance, length, width)):
            best_score, best = score, candidate

    # Retain both directions of each useful orientation for interlocking edges.
    options = []
    envelope_area = 0.
    min_length = 0.
    for i in indices:
        if monotonic() >= deadline:
            return best
        footprints = parts[i][5]
        choices = []
        for item in (*footprints, *footprints.extra):
            w, h = item[1].bounds[2:]
            if w <= length + 1e-7 and h <= width + 1e-7:
                choices.append((w, h, item))
        if not choices:
            return best
        choices.sort(key=lambda row: (row[0] * row[1], row[2][0]))
        envelope_area += choices[0][0] * choices[0][1] * expected[i]
        min_length = max(min_length, min(w for w, _, _ in choices))
        options.append(choices)

    # Probe around a square and around the minimum width of the longest part.
    # A target can force turns that greedy placement on a full sheet never tries.
    side = max(envelope_area ** .5, envelope_area / width, min_length)
    targets = [min(length, max(min_length, side * factor))
               for factor in (1, 1.08, .92, 1.2, .8, 1.4, .65, 1.65)]
    targets.extend([length, min_length])
    for choices in options:
        for w, h, _ in choices[:4]:
            copies = max(1, round((side + clearance) / (w + clearance)))
            targets.append(min(length, max(min_length, copies * (w + clearance) - clearance)))
    until = monotonic() + max(0, deadline - monotonic()) * .45
    pools = []
    for limit in dict.fromkeys(targets):
        if monotonic() >= until:
            break
        if limit * width < area - 1e-6:
            continue
        pool = []
        for i, choices in zip(indices, options):
            fits = _Footprints(item for w, h, item in choices if w <= limit + 1e-7)
            if not fits:
                break
            pool.append((*parts[i][:3], expected[i], parts[i][4], fits))
        if len(pool) != len(indices):
            continue
        pools.append((limit, pool))
        try:
            for strategy in (0, 1, 2, 4, 6):
                consider(_aligned_layout(pool, clearance, limit, width, until, strategy))
        except PackingTimeout:
            break

    # Rectangular bounds overstate the space used by a taper or notch. Also
    # test real edges inside the compact targets, including alternating pairs.
    for limit, pool in pools:
        if monotonic() >= deadline:
            break
        trial_end = min(deadline, monotonic() + .35)
        try:
            consider(_horizontal_layout(pool, clearance, limit, width, trial_end))
            for layout in _repeat_rows(pool, clearance, limit, width, trial_end):
                consider(layout)
        except PackingTimeout:
            continue
    return best


def _compact_blocks(layout, parts, clearance, length, width, deadline, stock_sizes):
    result = list(layout)
    for index, sheet in enumerate(layout):
        now = monotonic()
        if now >= deadline:
            break
        try:
            result[index] = _block_sheet(sheet, parts, clearance, length, width,
                                         now + (deadline - now) / (len(layout) - index), stock_sizes)
        except (PackingTimeout, GEOSException):
            continue
    return result


def _pack_best(parts, fallback_parts, clearance, length, width, deadline):
    """Find a complete layout, then use part of the time budget to tighten the sheets that are not full."""
    reserve = min(SQUEEZE_SECONDS, max(0.0, deadline - monotonic()) * SQUEEZE_SHARE)
    try:
        layout, used_parts = _search_layouts(parts, fallback_parts, clearance, length, width, deadline - reserve)
    except PackingTimeout:
        if reserve <= 0:
            raise
        return _search_layouts(parts, fallback_parts, clearance, length, width, deadline)
    return _tighten_layout(layout, used_parts, clearance, length, width, deadline), used_parts


def _footprints(profiles, length, width, contacts):
    result = []
    rectangular_sizes = set()
    for angle, shape in profiles.items():
        right, top = shape.bounds[2:]
        if right > length + 1e-7 or top > width + 1e-7:
            continue
        rectangle = shape.geom_type == "Polygon" and not shape.interiors and shape.equals(shape.envelope)
        if rectangle:
            size = (round(right, 9), round(top, 9))
            if size in rectangular_sizes:
                continue
            rectangular_sizes.add(size)
        result.append((angle, shape, [] if rectangle else contacts(angle)))
    return result


def _serialize_shape(shape):
    if shape.geom_type == "Polygon":
        shapes = [shape]
    else:
        shapes = [part for part in shape.geoms if part.geom_type == "Polygon"]
    return [
        {
            "outer": [[round(x, 9), round(y, 9)] for x, y in part.exterior.coords],
            "holes": [[[round(x, 9), round(y, 9)] for x, y in ring.coords] for ring in part.interiors],
        }
        for part in shapes
    ]


def _paths_inside(paths, left, bottom, right, top):
    # A cubic Bezier lies inside the convex hull of its control points.
    return all(left - 1e-6 <= x <= right + 1e-6 and bottom - 1e-6 <= y <= top + 1e-6
               for path in paths for cmd in path for x, y in zip(cmd[1::2], cmd[2::2]))


# --------------------------------------------------------------------------------------------------------------
# Hollow filling
#
# A large part often has a cut-out, and large parts leave enclosed gaps between them. Smaller parts that sit
# elsewhere on the sheet (or on a later sheet) are moved into such an empty space whenever their real outline
# fits there with the required clearance. Every move is checked with the same exact outline test that the
# normal placement uses, and a sheet that fails the final exact check keeps its original layout.
# --------------------------------------------------------------------------------------------------------------
HOLLOW_SCAN_CELLS = 48           # trial positions per axis when scanning one empty space
HOLLOW_MAX_EXTRA_ANGLES = 12     # free-rotation sweep angles tried per part in addition to the chosen ones
HOLLOW_LOOSE_PENALTY = .08       # a sweep angle must beat an edge-aligned angle by this share of the part height


def _enclosed_voids(shapes, clearance):
    """Empty spaces in and between placed outlines: cut-outs, open recesses of U/L/C shapes and gaps between parts.

    Each space is the region where another part's outline may lie while still keeping ``clearance`` from every
    placed outline.
    """
    if not shapes:
        return []
    grown = unary_union([shape.buffer(clearance, quad_segs=8) if clearance > 1e-7 else shape for shape in shapes])
    polygons = [grown] if grown.geom_type == "Polygon" else list(grown.geoms)
    voids = []
    for polygon in polygons:
        for ring in polygon.interiors:
            free = Polygon(ring).difference(grown)
            voids.extend([free] if free.geom_type == "Polygon" else
                         [g for g in getattr(free, "geoms", []) if g.geom_type == "Polygon"])
    # Open pockets: the recess of a U, L or C shaped part is not enclosed, but it lies inside the part's convex hull.
    for shape in shapes:
        hull = shape.convex_hull
        if hull.geom_type != "Polygon" or hull.area - shape.area < 1e-6:
            continue
        free = hull.difference(grown)
        for g in ([free] if free.geom_type == "Polygon" else getattr(free, "geoms", [])):
            # A cut-out that is already listed as an enclosed space is not listed again.
            if g.geom_type == "Polygon" and not any(known.buffer(1e-3).covers(g) for known in voids):
                voids.append(g)
    return [void for void in voids if not void.is_empty and void.area > 1e-6]


def _angle_options(parts, i):
    """(angle, is_sweep) pairs for a part: the chosen and edge-aligned angles first, then a thin sweep."""
    tiers = parts[i][5]
    extra = list(getattr(tiers, "extra", ()))
    extra = extra[::max(1, ceil(len(extra) / HOLLOW_MAX_EXTRA_ANGLES))]
    return [(item[0], False) for item in tiers] + [(item[0], True) for item in extra]


def _scan_values(start, span, step):
    count = ceil(span / step - 1e-9) if span > 1e-7 else 0
    return [start + min(span, k * step) for k in range(count + 1)]


def _gravity_spot(parts, i, region, covers, sheet, clearance, deadline):
    """Lowest, then left-most position for part ``i`` inside ``region``, as ``(i, angle, x, y)``.

    Parts settle to the floor of the space and then slide against the wall, which stacks them in tidy rows
    and leaves the rest of the space as one open area. Edge-aligned angles are preferred over sweep angles.
    """
    v_left, v_bottom, v_right, v_top = region.bounds
    best = None
    for angle, loose in _angle_options(parts, i):
        profile = parts[i][4][angle]
        w, h = profile.bounds[2:]
        if w > v_right - v_left + 1e-7 or h > v_top - v_bottom + 1e-7 or profile.area > region.area + 1e-7:
            continue
        penalty = HOLLOW_LOOSE_PENALTY * h if loose else 0.
        if best and v_bottom + h + penalty >= best[0][0] - 1e-9:
            continue
        span_x, span_y = v_right - v_left - w, v_top - v_bottom - h
        step = max(clearance, min(w, h) / 4, span_x / HOLLOW_SCAN_CELLS, span_y / HOLLOW_SCAN_CELLS, .5)
        xs = _scan_values(v_left, span_x, step)
        found = None
        for y in _scan_values(v_bottom, span_y, step):
            rank = y + h + penalty
            if best and rank >= best[0][0] - 1e-9:
                break
            for x in xs:
                if monotonic() >= deadline:
                    raise PackingTimeout("Hollow filling reached its time limit.")
                positioned = _translated(profile, x, y)
                if covers(positioned) and _fits(positioned, sheet, clearance):
                    found = rank, x, y
                    break
            if found:
                break
        if found and (best is None or (found[0], found[1]) < (best[0][0], best[0][1])):
            best = (found[0], found[1]), angle, found[1], found[2], profile
    if not best:
        return None
    _, angle, x, y, profile = best
    # Slide down and left until the part touches its neighbours, keeping it inside the space.
    sx, sy = _settle(profile, x, y, sheet, clearance, max(.2, min(profile.bounds[2:]) / 8),
                     min(deadline, monotonic() + .5))
    if (sx, sy) != (x, y) and covers(_translated(profile, sx, sy)):
        x, y = sx, sy
    return i, angle, x, y


def _fill_hollows(layout, parts, clearance, length, width, deadline):
    """Move parts into empty spaces (cut-outs, recesses, gaps) and pack what sits there tidily."""
    if monotonic() >= deadline or not layout or not parts:
        return layout
    from shapely.prepared import prep

    members = []        # per sheet: list of [placement, shape]
    for placements in layout:
        members.append([[(i, a, x, y), _translated(parts[i][4][a], x, y)] for i, a, x, y in placements])

    def build(k, skip=()):
        sheet = PackedSheet()
        for entry in members[k]:
            if not any(entry is other for other in skip):
                sheet.add(entry[0], entry[1], [])
        return sheet

    sheets = [build(k) for k in range(len(members))]
    min_area = min(parts[i][4][a].area for i, a, *_ in (p for sheet in layout for p in sheet))

    def enclosed(k, shape):
        """True when the shape already lies inside a cut-out or recess of another part on its sheet."""
        for _, other_shape in members[k]:
            if other_shape is shape or not other_shape.envelope.covers(shape.envelope):
                continue
            if other_shape.convex_hull.covers(shape):
                return True
        return False

    moved, enclosed_ids, failed, changed = set(), set(), set(), set()

    def move_in():
        """Move parts from elsewhere into empty spaces. Returns True when anything moved."""
        any_moved = False
        progress = True
        while progress and monotonic() < deadline:
            progress = False
            for k in range(len(sheets)):
                voids = [v for v in _enclosed_voids(sheets[k].shapes, clearance) if v.area >= min_area - 1e-7]
                voids.sort(key=lambda v: -v.area)
                for void in voids:
                    signature = (k, round(void.area, 1), round(void.bounds[0], 1), round(void.bounds[1], 1))
                    covers = prep(void.buffer(1e-4)).covers
                    candidates = [(n, m) for n, sheet in enumerate(members) for m in range(len(sheet))
                                  if id(sheet[m][1]) not in moved]
                    candidates.sort(key=lambda nm: (0 if nm[0] > k else 1 if nm[0] == k else 2,
                                                    -members[nm[0]][nm[1]][1].area))
                    for n, m in candidates:
                        placement, shape = members[n][m]
                        i = placement[0]
                        if ((signature, i) in failed or id(shape) in enclosed_ids
                                or parts[i][4][placement[1]].area > void.area):
                            continue
                        spot = _gravity_spot(parts, i, void, covers, sheets[k], clearance, deadline)
                        if not spot:
                            failed.add((signature, i))
                            continue
                        if enclosed(n, shape):
                            # Already inside a cut-out or recess of another part: moving it gains nothing.
                            enclosed_ids.add(id(shape))
                            continue
                        positioned = _translated(parts[i][4][spot[1]], spot[2], spot[3])
                        del members[n][m]
                        members[k].append([spot, positioned])
                        moved.add(id(positioned))
                        changed.update((n, k))
                        sheets[n], sheets[k] = build(n), build(k)
                        progress = any_moved = True
                        break
                    if progress:
                        break
                if progress:
                    break
        return any_moved

    def repack():
        """Re-pack the parts that sit in a part's recess or cut-out, lowest and leftmost first."""
        improved = False
        for k in range(len(members)):
            for host_entry in list(members[k]):
                host = host_entry[1]
                hull = host.convex_hull
                if hull.geom_type != "Polygon" or hull.area - host.area < min_area:
                    continue
                contents = [e for e in members[k] if e is not host_entry and hull.covers(e[1])
                            and e[1].area <= .5 * host.area]
                if not contents:
                    continue
                rest = [e for e in members[k] if not any(e is c for c in contents)]
                grown = unary_union([e[1].buffer(clearance, quad_segs=8) if clearance > 1e-7 else e[1]
                                     for e in rest])
                region = hull.difference(grown)
                if region.is_empty:
                    continue
                covers = prep(region.buffer(1e-4)).covers

                def cost(shapes):
                    """Height of the stack first, then how low and how far left the parts sit."""
                    shapes = list(shapes)
                    top = max(sh.bounds[3] for sh in shapes)
                    return round(top), sum(sh.area * (sh.centroid.y + .3 * sh.centroid.x) for sh in shapes)

                orders = (lambda e: -e[1].area, lambda e: -e[1].bounds[3] + e[1].bounds[1],
                          lambda e: -e[1].bounds[2] + e[1].bounds[0],
                          lambda e: -max(e[1].bounds[2] - e[1].bounds[0], e[1].bounds[3] - e[1].bounds[1]))
                best = None
                for key in orders:
                    sheet = build(k, skip=contents)
                    placed = []
                    for entry in sorted(contents, key=key):
                        spot = _gravity_spot(parts, entry[0][0], region, covers, sheet, clearance, deadline)
                        if not spot:
                            placed = None
                            break
                        shape = _translated(parts[spot[0]][4][spot[1]], spot[2], spot[3])
                        sheet.add(spot, shape, [])
                        placed.append((entry, spot, shape))
                    if placed and (best is None or cost(sh for _, _, sh in placed) < best[0]):
                        best = cost(sh for _, _, sh in placed), placed
                if not best:
                    continue
                old_top, old_energy = cost(e[1] for e in contents)
                new_top, new_energy = best[0]
                if new_top < old_top - 1 or (new_top <= old_top + 1 and new_energy < .98 * old_energy - 1e-6):
                    for entry, spot, shape in best[1]:
                        entry[0], entry[1] = spot, shape
                    changed.add(k)
                    improved = True
                    sheets[k] = build(k)
        return improved

    def valid():
        return all(_sheet_is_valid([e[0] for e in members[k]], parts, clearance, length, width)
                   for k in changed if members[k])

    try:
        move_in()
        snapshot = [[list(e) for e in sheet] for sheet in members]
        saved = set(changed)
        try:
            if repack():
                move_in()
        except (PackingTimeout, GEOSException):
            pass
        if not valid():
            # The tidy-up failed the exact check: keep the moves made before it, if those are valid.
            members[:] = snapshot
            changed.intersection_update(saved)
            changed.update(saved)
    except (PackingTimeout, GEOSException):
        pass
    if not valid():
        return layout
    result = []
    for k, placements in enumerate(layout):
        if k in changed:
            placements = [e[0] for e in members[k]]
        if placements:
            result.append(placements)
    return result


def nest_parts(records, config):
    length = float(config["sheet_length_mm"])
    width = float(config["sheet_width_mm"])
    deadline = config.get("_deadline", monotonic() + NESTING_TIMEOUT_SECONDS)
    clearance, margin = manufacturing_offsets(effective_spacing(config), config.get("kerf_mm", 0),
                                               config.get("sheet_margin_mm", 0))
    rotations = normalize_rotations(config.get("rotations", [0, 90, 180, 270]))
    if not isfinite(length) or not isfinite(width) or length <= 0 or width <= 0:
        raise NestingError("Sheet length and width must be positive finite values.")
    if 2 * margin >= min(length, width):
        raise NestingError("The sheet margin and kerf leave no usable cutting area.")

    prepared = []
    excluded = []
    for record in records:
        if monotonic() >= deadline:
            raise PackingTimeout("Nesting reached the execution limit while preparing component profiles.")
        name = record.get("part_number") or record.get("source_name")
        flags = list(record.get("review_flags") or [])
        if record.get("status") == "unsupported":
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "Unsupported file type; no component geometry was extracted."})
            continue
        if record.get("status") == "failed":
            reason = record.get("extraction_error") or "Drawing extraction failed."
            excluded.append({"drawing_id": record["id"], "name": name, "reason": reason})
            continue
        if record.get("status") in ("pending", "processing"):
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "Drawing processing has not completed."})
            continue
        if not record.get("geometry"):
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "No usable closed geometry was extracted."})
            continue
        if any(flag.startswith(("Raster-derived outline", "A vector contour could not be reproduced",
                                "Could not flatten a ")) for flag in flags):
            excluded.append({"drawing_id": record["id"], "name": name,
                             "reason": "The source did not yield a verified vector contour. Supply a closed DXF or dimensioned vector PDF."})
            continue
        if not record.get("material") or record.get("thickness_mm") is None:
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "Material and thickness must be reviewed before nesting."})
            continue
        if config.get("material") and record["material"].strip().casefold() != str(config["material"]).strip().casefold():
            excluded.append({"drawing_id": record["id"], "name": name, "reason": f'Material does not match selected sheet material "{config["material"]}".'})
            continue
        if abs(float(record["thickness_mm"]) - float(config["thickness_mm"])) > 1e-6:
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "Thickness does not match selected sheet thickness."})
            continue
        if blocking_flags(flags) and not record.get("review_confirmed"):
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "Extraction review is still required."})
            continue
        try:
            shape = _shape_from_record(record)
            if record.get("quantity") is None:
                raise NestingError("Quantity is unknown; enter a verified quantity before nesting.")
            quantity = int(record["quantity"])
            if quantity < 1:
                raise NestingError("Quantity must be greater than zero.")
        except (NestingError, TypeError, ValueError, GEOSException) as exc:
            excluded.append({"drawing_id": record["id"], "name": name, "reason": str(exc)})
            continue
        prepared.append((name, record, shape, quantity))

    instance_total = sum(item[3] for item in prepared)
    if instance_total > MAX_NESTING_INSTANCES:
        raise NestingError(
            f"Nesting contains {instance_total} part instances; the configured limit is {MAX_NESTING_INSTANCES}."
        )

    geometry_tolerance = max(
        (max((item.get("chord_error_units", 0) for item in record["geometry"]), default=0)
         * record["scale_mm_per_unit"] for _, record, _, _ in prepared), default=0,
    )
    clearance += 2 * geometry_tolerance
    margin += geometry_tolerance
    cut_length, cut_width = length - 2 * margin, width - 2 * margin
    prepared.sort(key=lambda item: (-item[2].envelope.area, -item[2].area, str(item[0]).casefold(), item[1]["id"]))
    parts = []
    fallback_parts = []
    origins = {}
    full_span = {}
    free_rotation = bool(config.get("free_rotation", False))
    rotation_step = float(config.get("rotation_step_deg", 5))
    for name, record, base_shape, quantity in prepared:
        profiles = {}
        if free_rotation:
            primary_angles, extra_angles = free_rotation_angles(base_shape, rotations, rotation_step)
        else:
            primary_angles, extra_angles = rotations, []
        for angle in [*primary_angles, *extra_angles]:
            profile = affinity.rotate(base_shape, angle, origin=(0, 0), use_radians=False)
            min_x, min_y, _, _ = profile.bounds
            profiles[angle] = _translated(profile, -min_x, -min_y)
            origins[record["id"], angle] = (min_x, min_y)
            # A nominal full-length strip can touch both cutting boundaries if its
            # actual vector paths fit. Reserve the entire row or column during packing.
            w, h = profiles[angle].bounds[2:]
            dx, dy = max(0., w - cut_length) / 2, max(0., h - cut_width) / 2
            if (geometry_tolerance and 1e-7 < max(dx, dy) <= geometry_tolerance + 1e-8
                    and min(cut_length, cut_width) > 0):
                paths = placed_contour_paths(record["geometry"], record["scale_mm_per_unit"],
                                             angle, -min_x, -min_y)
                if _paths_inside(paths, -geometry_tolerance + dx, -geometry_tolerance + dy,
                                 cut_length + geometry_tolerance + dx, cut_width + geometry_tolerance + dy):
                    full_span[record["id"], angle] = profiles[angle], dx, dy
                    profiles[angle] = box(0, 0, min(w, cut_length), min(h, cut_width))

        # Simplify once per drawing and rotate the same contact points with its profile.
        source_contacts = _contact_points(base_shape)
        def contacts(angle):
            left, bottom = origins[record["id"], angle]
            c, s = cos(radians(angle)), sin(radians(angle))
            return [(c*x - s*y - left, s*x + c*y - bottom) for x, y in source_contacts]

        available = {item[0]: item for item in _footprints(profiles, cut_length, cut_width, contacts)}

        def build(first, rest):
            tiers = _Footprints(available[a] for a in first if a in available)
            tiers.extra = tuple(available[a] for a in rest if a in available)
            if not tiers and tiers.extra:
                tiers, tiers.extra = _Footprints(tiers.extra), ()
            return tiers

        footprints = build(primary_angles, extra_angles)
        if not footprints:
            excluded.append({
                "drawing_id": record["id"],
                "name": name,
                "reason": f"Part does not fit inside the usable area of a {length:g} x {width:g} mm sheet at any allowed rotation.",
            })
            continue
        parts.append((name, record, base_shape, quantity, profiles, footprints))
        if free_rotation:
            # Strategy A keeps the chosen angles first and turns parts freely only to fill gaps; strategy B
            # tries the edge-aligned angles first. The better of the two layouts is kept.
            plain = [angle for angle in primary_angles if angle in rotations]
            others = [angle for angle in [*primary_angles, *extra_angles] if angle not in plain]
            fallback_parts.append((name, record, base_shape, quantity, profiles, build(plain, others) or footprints))

    compact = config.get("compact_blocks", False)
    reserve = min(5., max(0., deadline - monotonic()) * .08) if compact else 0.
    hollow_reserve = min(6., max(0., deadline - monotonic()) * .06)
    sheets, parts = _pack_best(parts, fallback_parts, clearance, cut_length, cut_width,
                               deadline - reserve - hollow_reserve)
    if compact:
        sizes = [(w - 2 * margin, h - 2 * margin) for w, h in config.get("_stock_sizes", ())
                 if w <= length and h <= width]
        sheets = _compact_blocks(sheets, parts, clearance, cut_length, cut_width,
                                 min(deadline - hollow_reserve, monotonic() + reserve), sizes)
    # Small parts go inside the cut-outs of big parts and into enclosed gaps between parts.
    sheets = _fill_hollows(sheets, parts, clearance, cut_length, cut_width,
                           min(deadline, monotonic() + max(hollow_reserve, 4.)))
    if config.get("tidy_layout", True) and config.get('_tidy_seconds', TIDY_SECONDS) > 0 and sheets:
        # Neat, axis-aligned rows and flush edges, as long as the stock used stays within a small tolerance.
        from app.tidy import improve_sheets
        sheets = improve_sheets(sheets, parts, clearance, cut_length, cut_width,
                                monotonic() + config.get('_tidy_seconds', TIDY_SECONDS), TIDY_AREA_TOLERANCE)
    sheets = _repack_straight(sheets, parts, clearance, cut_length, cut_width,
                              min(deadline + 10, monotonic() + STRAIGHT_REPACK_SECONDS))
    instance_counts = [0] * len(parts)
    layouts = []
    total_area = length * width * len(sheets)
    component_area = 0.0
    for index, sheet in enumerate(sheets):
        entries = []
        sheet_area = 0.0
        sheet_materials = {}
        for part_index, angle, x, y in sheet:
            name, record, base_shape, quantity, profiles, _ = parts[part_index]
            instance_counts[part_index] += 1
            spelling = " ".join(str(record.get("material") or "").split())
            sheet_materials.setdefault(re.sub(r"[\s_.-]+", "", spelling).casefold(), spelling)
            sheet_area += base_shape.area
            x += margin
            y += margin
            profile, dx, dy = full_span.get((record["id"], angle), (profiles[angle], 0., 0.))
            x -= dx
            y -= dy
            raw_left, raw_bottom, raw_right, raw_top = base_shape.bounds
            entry = {
                "instance_id": f'{record["id"]}:{instance_counts[part_index]}',
                "drawing_id": record["id"],
                "part_number": record.get("part_number") or name,
                "component_name": record.get("component_name") or "",
                "quantity": quantity,
                "area_mm2": base_shape.area,
                "original_length_mm": record.get("length_mm") or raw_right - raw_left,
                "original_width_mm": record.get("width_mm") or raw_top - raw_bottom,
                "size_length_mm": raw_right - raw_left,
                "size_width_mm": raw_top - raw_bottom,
                "cut_length_mm": base_shape.length,
                "material": spelling,
                "rotation": angle,
                "x_mm": x,
                "y_mm": y,
                "geometry": _serialize_shape(_translated(profile, x, y)),
            }
            if any(polygon.get("contour_paths") for polygon in record["geometry"]):
                left, bottom = origins[record["id"], angle]
                entry["contour_paths"] = placed_contour_paths(record["geometry"], record["scale_mm_per_unit"],
                                                              angle, x - left, y - bottom)
            entries.append(entry)
        component_area += sheet_area
        extent_x = extent_y = 0.0
        for entry in entries:
            for polygon in entry["geometry"]:
                for px, py in polygon["outer"]:
                    extent_x, extent_y = max(extent_x, px), max(extent_y, py)
        layouts.append({
            "required_length_mm": min(length, ceil(extent_x + margin)) if entries else 0,
            "required_width_mm": min(width, ceil(extent_y + margin)) if entries else 0,
            "sheet_number": index + 1,
            "sheet_length_mm": length,
            "sheet_width_mm": width,
            "material": config["material"] or " / ".join(sorted(m for m in sheet_materials.values() if m)),
            "thickness_mm": config["thickness_mm"],
            "geometry_tolerance_mm": geometry_tolerance,
            "sheet_margin_mm": config.get("sheet_margin_mm", 0),
            "kerf_mm": config.get("kerf_mm", 0),
            "part_clearance_mm": effective_spacing(config),
            "placed_count": len(entries),
            "utilization_percent": round(sheet_area / (length * width) * 100, 2),
            "scrap_percent": round((1 - sheet_area / (length * width)) * 100, 2),
            "component_area_mm2": round(sheet_area, 2),
            "unused_area_mm2": round(length * width - sheet_area, 2),
            "parts": entries,
        })

    return layouts, excluded, {
        "sheet_count": len(layouts),
        "placed_count": sum(item["placed_count"] for item in layouts),
        "excluded_count": len(excluded),
        "total_area_mm2": round(total_area, 2),
        "component_area_mm2": round(component_area, 2),
        "unused_area_mm2": round(total_area - component_area, 2),
        "utilization_percent": round(component_area / total_area * 100, 2) if total_area else 0,
        "scrap_percent": round((1 - component_area / total_area) * 100, 2) if total_area else 0,
    }


# --------------------------------------------------------------------------------------------------------------
# Near-square block refinement
#
# After the normal search, a sheet that is only partly filled is nested again inside a smaller, near-square
# container (bounded in length AND width). The engine then rotates and re-orders the parts to fill that
# container, so the parts end up in one compact, roughly square block and the rest of the sheet is one large
# reusable offcut. A refined sheet replaces the original only if it holds exactly the same parts, passes the
# exact outline/clearance validation, and its block (area plus an aspect-ratio penalty) is smaller.
# --------------------------------------------------------------------------------------------------------------
SQUARE_MIN_PARTS = 3              # fewer parts than this cannot form a meaningful block
SQUARE_ROUNDS = 4                 # successive shrink attempts per sheet
SQUARE_SHRINK = (.92, .96)        # target block area as a share of the block found so far, tightest first
SQUARE_RATIOS = (1., 1.22, .82)   # block aspect ratios (length / width) tried around a square
SQUARE_DENSITY_LIMIT = .86        # a block already this dense cannot be tightened in a useful way
SQUARE_MIN_GAIN = .01             # keep a refined block only if its cost is at least 1% lower
SQUARE_MIN_ATTEMPT = 14           # the engine needs about this long to fit a tighter block


def _layout_extent(parts):
    points = [point for item in parts for polygon in item["geometry"] for point in polygon["outer"]]
    return max(x for x, _ in points), max(y for _, y in points)


SQUARE_FAR_ASPECT = 1.35          # a block longer than this (length / width) is "far from square"
SQUARE_START_DENSITIES = (.58, .64, .70)   # first square containers tried for a far-from-square block, loosest first


def _square_containers(right, top, area, length, width, best_cost=None):
    """Near-square rectangles worth trying instead of the current ``right`` x ``top`` block.

    A long thin block may be squarer at a slightly larger area, so for such a block the search first tries
    squares sized from the parts' own area (cheaper by the block cost), then tightens from the first success.
    """
    seen = set()

    def container(target, ratio):
        w = min(length, (target * ratio) ** .5)
        h = target / w
        if h > width:
            h = width
            w = min(length, target / h)
        return w, h

    if best_cost is not None and max(right / top, top / right) > SQUARE_FAR_ASPECT:
        for density in SQUARE_START_DENSITIES:
            for ratio in SQUARE_RATIOS:
                w, h = container(area / density, ratio)
                key = (round(w), round(h))
                if (key in seen or w * h < area * 1.02 or _block_cost(w, h) >= best_cost * (1 - SQUARE_MIN_GAIN)):
                    continue
                seen.add(key)
                yield w, h
    for shrink in SQUARE_SHRINK:
        target = right * top * shrink
        if target < area * 1.04:
            continue
        for ratio in SQUARE_RATIOS:
            w, h = container(target, ratio)
            key = (round(w), round(h))
            if key in seen or w * h < area * 1.02 or (w >= right - 1 and h >= top - 1):
                continue
            seen.add(key)
            yield w, h


def _refine_sheet(layout, records, config, until):
    parts = layout["parts"]
    if len(parts) < SQUARE_MIN_PARTS or any(item["drawing_id"] not in records for item in parts):
        return layout
    area = sum(item["area_mm2"] for item in parts)
    right, top = _layout_extent(parts)
    if area >= SQUARE_DENSITY_LIMIT * right * top:
        return layout
    length, width = layout["sheet_length_mm"], layout["sheet_width_mm"]
    counts = {}
    for item in parts:
        counts[item["drawing_id"]] = counts.get(item["drawing_id"], 0) + 1
    sub_records = [{**records[drawing_id], "quantity": count} for drawing_id, count in counts.items()]
    best, best_cost = layout, _block_cost(right, top)
    for _ in range(SQUARE_ROUNDS):
        containers = list(_square_containers(right, top, area, length, width, best_cost))
        improved = False
        for number, (w, h) in enumerate(containers):
            now = monotonic()
            if until - now < SQUARE_MIN_ATTEMPT * .75:
                return best
            try:
                found, excluded, _ = nest_parts(sub_records, {
                    **config, "sheet_length_mm": w, "sheet_width_mm": h, "compact_blocks": False, "_tidy_seconds": min(TIDY_SECONDS, 8),
                    "_deadline": now + min(until - now, max(SQUARE_MIN_ATTEMPT, (until - now) / max(1, len(containers) - number))),
                })
            except (NestingError, GEOSException):
                continue
            if len(found) != 1 or excluded or found[0]["placed_count"] != len(parts):
                continue
            new_right, new_top = _layout_extent(found[0]["parts"])
            cost = _block_cost(new_right, new_top)
            if cost >= best_cost * (1 - SQUARE_MIN_GAIN):
                continue
            candidate = refresh_required_size({**layout, "parts": found[0]["parts"]})
            # Keep each part's original instance id and demand so saved edits and reports stay consistent.
            ids, quantities = {}, {}
            for item in sorted(parts, key=lambda p: (p["drawing_id"], int(str(p["instance_id"]).rsplit(":", 1)[-1]))):
                ids.setdefault(item["drawing_id"], []).append(item["instance_id"])
                quantities[item["drawing_id"]] = item["quantity"]
            candidate["parts"] = [{**item, "instance_id": ids[item["drawing_id"]].pop(0),
                                   "quantity": quantities[item["drawing_id"]]} for item in found[0]["parts"]]
            try:
                validate_layout([candidate], config.get("spacing_mm", 5), config.get("kerf_mm", 0),
                                config.get("sheet_margin_mm", 0), config.get("spacing_by_thickness", False))
            except NestingError:
                continue
            best, best_cost, right, top = candidate, cost, new_right, new_top
            improved = True
            break              # plan the next, tighter containers around the new block
        if not improved:
            break
    return best


def refine_square_blocks(result, records, config, seconds):
    """Tighten partly filled sheets of a finished nesting result into near-square blocks.

    ``seconds`` is a dedicated refinement window. It is shared between the sheets in proportion to the block
    area each one wastes, so the loosest sheets get the most search time.
    """
    layouts, excluded, summary = result
    by_id = {record["id"]: record for record in records}
    until = monotonic() + seconds
    waste = {}
    for k, layout in enumerate(layouts):
        if len(layout["parts"]) >= SQUARE_MIN_PARTS:
            block = prod(_layout_extent(layout["parts"]))
            if layout["component_area_mm2"] < SQUARE_DENSITY_LIMIT * block:
                waste[k] = block - layout["component_area_mm2"]
    refined = list(layouts)
    remaining = sum(waste.values())
    for k in sorted(waste, key=waste.get, reverse=True):
        now = monotonic()
        if until - now < SQUARE_MIN_ATTEMPT * .75:
            break
        share = waste[k] / remaining if remaining else 1.
        remaining -= waste[k]
        try:
            refined[k] = _refine_sheet(layouts[k], by_id, config, now + max(SQUARE_MIN_ATTEMPT, (until - now) * share))
        except (NestingError, GEOSException):
            continue
    return refined, excluded, summary


def validate_layout(layouts, spacing_mm=0, kerf_mm=0, sheet_margin_mm=0, spacing_by_thickness=False):
    for layout in layouts:
        spacing = spacing_for_thickness(layout.get("thickness_mm"), spacing_mm) if spacing_by_thickness else spacing_mm
        clearance, margin = manufacturing_offsets(spacing, kerf_mm, sheet_margin_mm)
        tolerance = layout.get("geometry_tolerance_mm", 0)
        minimum_gap = clearance + 2 * tolerance
        edge_offset = margin + tolerance
        sheet_length = layout["sheet_length_mm"]
        sheet_width = layout["sheet_width_mm"]
        items = layout["parts"]
        shapes = []
        for item in items:
            current_parts = [Polygon(part["outer"], part.get("holes", [])) for part in item["geometry"]]
            current = unary_union(current_parts)
            if current.is_empty or not current.is_valid:
                raise NestingError(f"Part {item['part_number']} has an invalid placed contour.")
            min_x, min_y, max_x, max_y = current.bounds
            if (min(min_x, min_y) < edge_offset - 1e-6 or max_x > sheet_length - edge_offset + 1e-6
                    or max_y > sheet_width - edge_offset + 1e-6):
                if (min(min_x, min_y) < margin - 1e-6 or max_x > sheet_length - margin + 1e-6
                        or max_y > sheet_width - margin + 1e-6
                        or not _paths_inside(item.get("contour_paths", []), margin, margin,
                                             sheet_length - margin, sheet_width - margin)):
                    raise NestingError(f"Part {item['part_number']} crosses the cutting boundary of sheet {layout['sheet_number']}.")
            shapes.append(current)
        tree = STRtree(shapes)
        for index, current in enumerate(shapes):
            min_x, min_y, max_x, max_y = current.bounds
            area = box(min_x - minimum_gap, min_y - minimum_gap, max_x + minimum_gap, max_y + minimum_gap)
            for prior_index in tree.query(area):
                if prior_index >= index:
                    continue
                prior = shapes[prior_index]
                if not _separated(current, prior, minimum_gap):
                    raise NestingError(f"Parts {items[index]['part_number']} and {items[prior_index]['part_number']} violate the required spacing.")
