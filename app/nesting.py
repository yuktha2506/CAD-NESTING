from itertools import product
from math import ceil, floor, isfinite, sqrt

from shapely import affinity
from shapely.geometry import Polygon, box
from shapely.strtree import STRtree

from app.config import MAX_NESTING_INSTANCES
from app.nesting_exclusions import blocking_flags

class NestingError(ValueError):
    pass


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
    from shapely.ops import unary_union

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


def _fits(shape, sheet, clearance, sheet_length, sheet_width, tree):
    min_x, min_y, max_x, max_y = shape.bounds
    epsilon = 1e-7
    if min_x < -epsilon or min_y < -epsilon or max_x > sheet_length + epsilon or max_y > sheet_width + epsilon:
        return False
    query_shape = box(min_x - clearance, min_y - clearance, max_x + clearance, max_y + clearance)
    for index in tree.query(query_shape) if tree is not None else ():
        placed = sheet[int(index)]["shape"]
        distance = shape.distance(placed)
        if (clearance > epsilon and distance + epsilon < clearance) or (
            clearance <= epsilon and shape.relate_pattern(placed, "T********")
        ):
            return False
    return True


def _contact_points(shape):
    simplified = shape.simplify(.05, preserve_topology=True)
    points = list((simplified if simplified.geom_type == "Polygon" else simplified.convex_hull).exterior.coords)[:-1]
    if len(points) > 16:
        points = list(simplified.convex_hull.exterior.coords)[:-1]
    step = max(1, ceil(len(points) / 12))
    return points[::step]


def _candidate_positions(shape, sheet, clearance, contacts):
    _, _, shape_max_x, shape_max_y = shape.bounds
    positions = {(0.0, 0.0)}
    for placed in sheet:
        placed_min_x, placed_min_y, placed_max_x, placed_max_y = placed["shape"].bounds
        positions.update(product(
            (0.0, placed_max_x + clearance, placed_min_x, placed_min_x - shape_max_x - clearance),
            (0.0, placed_max_y + clearance, placed_min_y, placed_min_y - shape_max_y - clearance),
        ))
        if contacts:
            for (px, py), (sx, sy) in product(placed["contacts"], contacts):
                positions.update((
                    (px - sx + clearance, py - sy + clearance),
                    (px - sx - clearance, py - sy + clearance),
                    (px - sx + clearance, py - sy - clearance),
                    (px - sx - clearance, py - sy - clearance),
                ))
    return {(max(0.0, x), max(0.0, y)) for x, y in positions}


def _position_on_sheet(shape, sheet, clearance, sheet_length, sheet_width, vertical, contacts):
    tree = STRtree([item["shape"] for item in sheet]) if sheet else None
    _, _, right, top = shape.bounds
    positions = _candidate_positions(shape, sheet, clearance, contacts)
    for x, y in sorted(positions, key=lambda p: p if vertical else (p[1], p[0])):
        if x + right > sheet_length + 1e-7 or y + top > sheet_width + 1e-7:
            continue
        positioned = _translated(shape, x, y)
        if _fits(positioned, sheet, clearance, sheet_length, sheet_width, tree):
            return positioned, x, y
    return None


def _grid_layout(profiles, quantity, clearance, length, width):
    best = None
    for angle, footprint, _ in profiles:
        _, _, part_length, part_width = footprint.bounds
        columns = floor((length + clearance + 1e-8) / (part_length + clearance))
        rows = floor((width + clearance + 1e-8) / (part_width + clearance))
        capacity = columns * rows
        if not capacity:
            continue
        target = min(quantity, capacity)
        min_columns = ceil(target / rows)
        balanced_columns = round(sqrt(target * (part_width + clearance) / (part_length + clearance)))
        for columns_used in {min(columns, target), min_columns, min(columns, max(min_columns, balanced_columns))}:
            per_sheet = columns_used * rows
            sheet_count = ceil(quantity / per_sheet)
            first_count = min(quantity, per_sheet)
            occupied_length = columns_used * (part_length + clearance) - clearance
            occupied_width = ceil(first_count / columns_used) * (part_width + clearance) - clearance
            score = (sheet_count, round(occupied_length * occupied_width, 6), occupied_length + occupied_width, angle)
            if best is None or score < best[0]:
                best = (score, angle, columns_used, per_sheet, part_length + clearance, part_width + clearance)
    if best is None:
        return []
    _, angle, columns, capacity, dx, dy = best
    return [
        [(angle, (index % columns) * dx, (index // columns) * dy) for index in range(min(capacity, quantity - start))]
        for start in range(0, quantity, capacity)
    ]


def _compact_layout(profiles, quantity, clearance, length, width, vertical):
    sheets = []
    placements = []
    for _ in range(quantity):
        if not sheets:
            sheets.append([])
            placements.append([])
        sheet = sheets[-1]
        choices = []
        for angle, footprint, contacts in profiles:
            position = _position_on_sheet(footprint, sheet, clearance, length, width, vertical, contacts)
            if position is not None:
                shape, x, y = position
                choices.append(((x, y, shape.bounds[2], shape.bounds[3]) if vertical else
                                (y, x, shape.bounds[3], shape.bounds[2]), angle, shape, x, y, contacts))
        if not choices:
            if not sheet:
                return []
            sheets.append([])
            placements.append([])
            angle, shape, contacts = profiles[0]
            sheet = sheets[-1]
            x = y = 0.0
        else:
            _, angle, shape, x, y, contacts = min(choices, key=lambda choice: (choice[0], choice[1]))
        sheet.append({"shape": shape, "contacts": [(px + x, py + y) for px, py in contacts]})
        placements[-1].append((angle, x, y))
    return placements


def _pack_part(profiles, quantity, clearance, length, width, planning):
    footprints = []
    for angle, shape in profiles.items():
        footprint = box(*shape.bounds) if planning else shape
        _, _, right, top = footprint.bounds
        if right <= length + 1e-8 and top <= width + 1e-8:
            contacts = _contact_points(footprint) if 1 < quantity <= 30 and not footprint.equals(box(*shape.bounds)) else []
            footprints.append((angle, footprint, contacts))
    if not footprints:
        return []
    candidates = [_grid_layout(footprints, quantity, clearance, length, width)]
    if 1 < quantity <= 60:
        candidates.extend(_compact_layout(footprints, quantity, clearance, length, width, vertical)
                          for vertical in (False, True))

    def score(sheets):
        occupied = perimeter = 0.0
        for sheet in sheets:
            used_length = max(x + profiles[angle].bounds[2] for angle, x, y in sheet)
            used_width = max(y + profiles[angle].bounds[3] for angle, x, y in sheet)
            occupied += used_length * used_width
            perimeter += used_length + used_width
        return len(sheets), round(occupied, 6), perimeter

    return min((sheets for sheets in candidates if sheets), key=score, default=[])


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
    clearance = float(config.get("spacing_mm", 5))
    rotations = sorted(set(config.get("rotations", [0, 90, 180, 270])))
    if not isfinite(length) or not isfinite(width) or length <= 0 or width <= 0:
        raise NestingError("Sheet length and width must be positive finite values.")
    if not isfinite(clearance) or clearance < 0:
        raise NestingError("Part spacing must be a non-negative finite value.")
    if not rotations or any(angle not in (0, 90, 180, 270) for angle in rotations):
        raise NestingError("Rotations may only contain 0, 90, 180, and 270 degrees.")

    prepared = []
    excluded = []
    for record in records:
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
        if not record.get("material") or record.get("thickness_mm") is None:
            excluded.append({"drawing_id": record["id"], "name": name, "reason": "Material and thickness must be reviewed before nesting."})
            continue
        if record["material"].strip().casefold() != str(config["material"]).strip().casefold():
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
        except (NestingError, TypeError, ValueError) as exc:
            excluded.append({"drawing_id": record["id"], "name": name, "reason": str(exc)})
            continue
        prepared.append((name, record, shape, quantity))

    instance_total = sum(item[3] for item in prepared)
    if instance_total > MAX_NESTING_INSTANCES:
        raise NestingError(
            f"Nesting contains {instance_total} part instances; the configured limit is {MAX_NESTING_INSTANCES}."
        )

    prepared.sort(key=lambda item: (str(item[0]).casefold(), str(item[1].get("source_name") or "").casefold(), item[1]["id"]))
    sheets = []
    planning = config.get("planning_preview", False)
    for name, record, base_shape, quantity in prepared:
        profiles = {}
        for angle in rotations:
            profile = affinity.rotate(base_shape, angle, origin=(0, 0), use_radians=False)
            min_x, min_y, _, _ = profile.bounds
            profiles[angle] = _translated(profile, -min_x, -min_y)
        batches = _pack_part(profiles, quantity, clearance, length, width, planning)
        if not batches:
            excluded.append({
                "drawing_id": record["id"],
                "name": name,
                "reason": f"Part does not fit on a {length:g} x {width:g} mm sheet at any allowed rotation.",
            })
            continue
        instance_index = 0
        for batch in batches:
            entries = []
            for angle, x, y in batch:
                instance_index += 1
                entries.append({
                    "instance_id": f'{record["id"]}:{instance_index}',
                    "drawing_id": record["id"],
                    "part_number": record.get("part_number") or name,
                    "component_name": record.get("component_name") or "",
                    "quantity": quantity,
                    "rotation": angle,
                    "x_mm": x,
                    "y_mm": y,
                    "geometry": _serialize_shape(_translated(profiles[angle], x, y)),
                })
            sheets.append((entries, base_shape.area * len(entries)))

    layouts = []
    total_area = length * width * len(sheets)
    component_area = 0.0
    for index, (entries, sheet_area) in enumerate(sheets):
        component_area += sheet_area
        layouts.append({
            "sheet_number": index + 1,
            "sheet_length_mm": length,
            "sheet_width_mm": width,
            "material": config["material"],
            "thickness_mm": config["thickness_mm"],
            "part_number": entries[0]["part_number"],
            "drawing_id": entries[0]["drawing_id"],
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


def validate_layout(layouts, spacing_mm=0):
    for layout in layouts:
        sheet_length = layout["sheet_length_mm"]
        sheet_width = layout["sheet_width_mm"]
        items = layout["parts"]
        shapes = []
        for item in items:
            current_parts = [Polygon(part["outer"], part.get("holes", [])) for part in item["geometry"]]
            from shapely.ops import unary_union

            current = unary_union(current_parts)
            min_x, min_y, max_x, max_y = current.bounds
            if min_x < -1e-6 or min_y < -1e-6 or max_x > sheet_length + 1e-6 or max_y > sheet_width + 1e-6:
                raise NestingError(f"Part {item['part_number']} lies outside sheet {layout['sheet_number']}.")
            shapes.append(current)
        tree = STRtree(shapes)
        for index, current in enumerate(shapes):
            min_x, min_y, max_x, max_y = current.bounds
            area = box(min_x - spacing_mm, min_y - spacing_mm, max_x + spacing_mm, max_y + spacing_mm)
            for prior_index in tree.query(area):
                if prior_index >= index:
                    continue
                prior = shapes[prior_index]
                distance = current.distance(prior)
                if distance + 1e-6 < spacing_mm or (
                    spacing_mm <= 1e-7 and current.relate_pattern(prior, "T********")
                ):
                    raise NestingError(f"Parts {items[index]['part_number']} and {items[prior_index]['part_number']} violate the required spacing.")
