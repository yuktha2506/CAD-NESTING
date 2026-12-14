from itertools import product
from math import ceil, hypot, isfinite
from time import monotonic

from shapely import affinity
from shapely.errors import GEOSException
from shapely.geometry import Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union
from shapely.strtree import STRtree

from app.config import MAX_NESTING_INSTANCES, NESTING_TIMEOUT_SECONDS
from app.contours import placed_contour_paths
from app.nesting_exclusions import blocking_flags

class NestingError(ValueError):
    pass


class PackingTimeout(NestingError):
    pass


def normalize_rotations(angles):
    if not angles or len(angles) > 36 or any(not isfinite(angle) for angle in angles):
        raise NestingError("Enter between 1 and 36 finite rotation angles.")
    return sorted({round(angle % 360, 9) % 360 for angle in angles})


def manufacturing_offsets(spacing_mm=0, kerf_mm=0, margin_mm=0):
    if any(not isfinite(value) or value < 0 for value in (spacing_mm, kerf_mm, margin_mm)):
        raise NestingError("Clearance, kerf and sheet margin must be non-negative finite values.")
    return spacing_mm + kerf_mm, margin_mm + kerf_mm / 2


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
    return affinity.translate(shape, xoff=x, yoff=y)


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


def _compact_layout(parts, order, clearance, length, width, vertical, thorough, deadline, search_limit=None):
    sheets = []
    blocked = {}
    dimension = 2 if vertical else 3
    for part_index in order:
        _, _, base_shape, quantity, _, footprints = parts[part_index]
        footprints = sorted(footprints, key=lambda item: (item[1].bounds[dimension], item[0]))
        failed = blocked.setdefault(base_shape.wkb, {}) if search_limit else {}
        filled_for_part = set()
        for _ in range(quantity):
            if monotonic() >= deadline:
                raise PackingTimeout("Nesting reached the execution limit before finding a complete layout.")
            recent_sheets = sheets if thorough else sheets[-(2 if search_limit else 8):]
            for sheet in recent_sheets:
                if (sheet in filled_for_part or failed.get(sheet) == len(sheet.shapes)
                        or sheet.area + base_shape.area > length * width + 1e-6):
                    continue
                choices = []
                for angle, footprint, contacts in footprints:
                    position = _position_on_sheet(footprint, sheet, clearance, length, width, vertical, contacts,
                                                  thorough, deadline, search_limit)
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
                    break
                filled_for_part.add(sheet)
                failed[sheet] = len(sheet.shapes)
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
    return _shelf_layout(parts, order, clearance, length, width)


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
                patterns_by_part[index] = _pair_footprints(part[5], clearance, length, width, improvement_deadline)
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
    if any(patterns_by_part.values()):
        _interlock_adjacent(best, parts, patterns_by_part, clearance, min(deadline, monotonic() + 2))
    return [sheet.placements for sheet in best]


def _footprints(profiles, length, width):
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
        result.append((angle, shape, [] if rectangle else _contact_points(shape)))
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


def nest_parts(records, config):
    length = float(config["sheet_length_mm"])
    width = float(config["sheet_width_mm"])
    deadline = config.get("_deadline", monotonic() + NESTING_TIMEOUT_SECONDS)
    clearance, margin = manufacturing_offsets(config.get("spacing_mm", 5), config.get("kerf_mm", 0),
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
    origins = {}
    for name, record, base_shape, quantity in prepared:
        profiles = {}
        for angle in rotations:
            profile = affinity.rotate(base_shape, angle, origin=(0, 0), use_radians=False)
            min_x, min_y, _, _ = profile.bounds
            profiles[angle] = _translated(profile, -min_x, -min_y)
            origins[record["id"], angle] = (min_x, min_y)
        footprints = _footprints(profiles, cut_length, cut_width)
        if not footprints:
            excluded.append({
                "drawing_id": record["id"],
                "name": name,
                "reason": f"Part does not fit inside the usable area of a {length:g} x {width:g} mm sheet at any allowed rotation.",
            })
            continue
        parts.append((name, record, base_shape, quantity, profiles, footprints))

    sheets = _pack_group(parts, clearance, cut_length, cut_width, deadline)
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
            sheet_materials.setdefault(" ".join(str(record.get("material") or "").split()).casefold(),
                                       " ".join(str(record.get("material") or "").split()))
            sheet_area += base_shape.area
            x += margin
            y += margin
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
                "rotation": angle,
                "x_mm": x,
                "y_mm": y,
                "geometry": _serialize_shape(_translated(profiles[angle], x, y)),
            }
            if any(polygon.get("contour_paths") for polygon in record["geometry"]):
                left, bottom = origins[record["id"], angle]
                entry["contour_paths"] = placed_contour_paths(record["geometry"], record["scale_mm_per_unit"],
                                                              angle, x - left, y - bottom)
            entries.append(entry)
        component_area += sheet_area
        layouts.append({
            "sheet_number": index + 1,
            "sheet_length_mm": length,
            "sheet_width_mm": width,
            "material": config["material"] or " / ".join(sorted(m for m in sheet_materials.values() if m)),
            "thickness_mm": config["thickness_mm"],
            "geometry_tolerance_mm": geometry_tolerance,
            "sheet_margin_mm": config.get("sheet_margin_mm", 0),
            "kerf_mm": config.get("kerf_mm", 0),
            "part_clearance_mm": config.get("spacing_mm", 5),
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


def validate_layout(layouts, spacing_mm=0, kerf_mm=0, sheet_margin_mm=0):
    clearance, margin = manufacturing_offsets(spacing_mm, kerf_mm, sheet_margin_mm)
    for layout in layouts:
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
