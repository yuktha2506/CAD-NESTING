import hashlib
import json
import logging
import math
import re
from pathlib import Path

import ezdxf
import pymupdf as fitz
from shapely import union_all
from shapely.geometry import LineString, Polygon
from shapely.ops import linemerge, polygonize_full, unary_union
from shapely.strtree import STRtree

from app.boss_detection import page_has_raised_boss
from app.config import DEFAULT_DXF_SCALE_MM_PER_UNIT, DEFAULT_MATERIAL
from app.contours import arc_vertices, attach_source_curves, cubic_vertices
from app.nesting_exclusions import BOSS_REASON, blocking_flags
from app.title_block import POINT_MM, confirm_scale, scale_from_title_block, title_material

logger = logging.getLogger(__name__)


LABELS = {
    "part_number": re.compile(r"(?:part|drawing|item)\s*(?:no\.?|number|#)\s*[:\-]\s*(.+)", re.I),
    "component_name": re.compile(r"(?:component|part)\s*name\s*[:\-]\s*(.+)", re.I),
    "material": re.compile(r"material\s*[:\-]\s*(.+)", re.I),
    "thickness": re.compile(r"(?:thickness|thk)\s*[:\-]\s*([0-9]+(?:[.,][0-9]+)?)\s*(mm|millimet(?:er|re)s?|in(?:ch(?:es)?)?)?", re.I),
    "quantity": re.compile(r"(?:quantity|qty)\s*[:\-]\s*(\d+)", re.I),
}
UNIT_FACTORS = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 10: 914.4, 13: 0.001, 14: 100.0}
UNIT_NAMES = {1: "in", 2: "ft", 4: "mm", 5: "cm", 6: "m", 10: "yd", 13: "um", 14: "dm"}
DIMENSION_RE = re.compile(
    r"(?:length|overall\s*length|width|overall\s*width)\s*[:\-]\s*([0-9]+(?:[.,][0-9]+)?)\s*(mm|in(?:ch(?:es)?)?)?",
    re.I,
)
MAX_PDF_PAGE_VECTOR_EDGES = 20_000
MAX_PDF_RASTER_PIXELS = 5_000_000
VECTOR_CURVE_REVIEW = "A vector contour could not be reproduced from its source curves."
ASSUMED_DXF_SCALE_FLAG = "Info: DXF has no unit information; assumed 1 mm per unit"
DXF_PLAUSIBLE_EXTENT_MM = (2.0, 8000.0)
PAPER_RATIOS = ((1, 1), (1, 2), (1, 4), (1, 5), (1, 10), (1, 20), (1, 25), (1, 50), (1, 100),
                (2, 1), (5, 1), (10, 1))


def _number(value):
    return float(value.replace(",", "."))


def _metadata(text, fallback_name):
    result = {
        "part_number": None,
        "component_name": None,
        "material": None,
        "thickness_mm": None,
        "quantity": None,
        "length_mm": None,
        "width_mm": None,
    }
    for line in text.splitlines():
        line = line.strip()
        for key in ("part_number", "component_name", "material"):
            match = LABELS[key].search(line)
            if match:
                result[key] = match.group(1).strip()[:255]
        match = LABELS["thickness"].search(line)
        if match and match.group(2):
            value = _number(match.group(1))
            result["thickness_mm"] = value * (25.4 if (match.group(2) or "").lower().startswith("in") else 1)
        match = LABELS["quantity"].search(line)
        if match:
            result["quantity"] = int(match.group(1))
        match = DIMENSION_RE.search(line)
        if match and match.group(2):
            value = _number(match.group(1))
            value *= 25.4 if (match.group(2) or "").lower().startswith("in") else 1
            if "length" in line.lower():
                result["length_mm"] = value
            else:
                result["width_mm"] = value
    return result


def _polygons_to_geometry(polygons, factor=1.0):
    records = []
    for polygon in sorted(polygons, key=lambda item: item.area, reverse=True):
        if polygon.is_empty or polygon.area <= 1e-10 or not polygon.is_valid:
            continue
        outer = [[round(x * factor, 6), round(y * factor, 6)] for x, y in polygon.exterior.coords]
        holes = [
            [[round(x * factor, 6), round(y * factor, 6)] for x, y in ring.coords]
            for ring in polygon.interiors
        ]
        records.append({"outer": outer, "holes": holes})
    return records


def _fingerprint(geometry):
    points = [point for item in geometry or [] for ring in [item["outer"]] + item.get("holes", []) for point in ring[:-1]]
    if not points:
        return hashlib.sha256(b"").hexdigest()
    canonical = []
    for angle in (0, 90, 180, 270):
        if angle == 0:
            rotated = points
        elif angle == 90:
            rotated = [(-y, x) for x, y in points]
        elif angle == 180:
            rotated = [(-x, -y) for x, y in points]
        else:
            rotated = [(y, -x) for x, y in points]
        min_x = min(point[0] for point in rotated)
        min_y = min(point[1] for point in rotated)
        point_index = 0
        normalized = []
        for item in geometry:
            normalized_rings = []
            for ring in [item["outer"]] + item.get("holes", []):
                length = len(ring) - 1
                ring_points = rotated[point_index:point_index + length]
                point_index += length
                pts = [(round(x - min_x, 5), round(y - min_y, 5)) for x, y in ring_points]
                reversed_pts = list(reversed(pts))
                forward_start = pts.index(min(pts))
                reverse_start = reversed_pts.index(min(reversed_pts))
                forward = pts[forward_start:] + pts[:forward_start]
                reverse = reversed_pts[reverse_start:] + reversed_pts[:reverse_start]
                normalized_rings.append(min(forward, reverse))
            normalized.append(sorted(normalized_rings))
        normalized.sort()
        canonical.append(json.dumps(normalized, separators=(",", ":")))
    value = min(canonical)
    return hashlib.sha256(value.encode()).hexdigest()


def _svg_preview(geometry):
    return _svg_paths([ring for part in geometry for ring in [part["outer"]] + part.get("holes", [])])


def _svg_paths(paths):
    points = [point for path in paths for point in path]
    if not points:
        return ""
    min_x = min(point[0] for point in points)
    max_x = max(point[0] for point in points)
    min_y = min(point[1] for point in points)
    max_y = max(point[1] for point in points)
    width, height = max(max_x - min_x, 1e-6), max(max_y - min_y, 1e-6)
    svg_paths = []
    for path in paths:
        commands = [f"M {path[0][0] - min_x:.6f} {max_y - path[0][1]:.6f}"]
        commands.extend(f"L {x - min_x:.6f} {max_y - y:.6f}" for x, y in path[1:])
        svg_paths.append(" ".join(commands))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.6f} {height:.6f}" '
        f'preserveAspectRatio="xMidYMid meet"><path d="{" ".join(svg_paths)}" fill="none" '
        'stroke="#176b87" stroke-width="0.5" fill-rule="evenodd"/></svg>'
    )


def _dimension_from_geometry(geometry):
    coordinates = [point for item in geometry for point in item["outer"]]
    if not coordinates:
        return None, None
    xs = [point[0] for point in coordinates]
    ys = [point[1] for point in coordinates]
    return max(xs) - min(xs), max(ys) - min(ys)


def _resolve_polygon_faces(polygons):
    polygon_list = list(polygons)
    shells = [Polygon(polygon.exterior) for polygon in polygon_list]
    areas = [shell.area for shell in shells]
    tree = STRtree(shells)
    resolved = []
    for index, polygon in enumerate(polygon_list):
        point = shells[index].representative_point()
        depth = sum(
            1
            for other_index in tree.query(point, predicate="within")
            if areas[other_index] > areas[index]
        )
        if depth % 2 == 0:
            resolved.append(polygon)
    return resolved


def _polygonize_segments(segments, *grid_sizes):
    polygons, dangles, cuts, invalid = polygonize_full(unary_union(segments))
    incomplete_length = dangles.length + cuts.length + invalid.length
    repaired = False
    for grid_size in grid_sizes:
        if not incomplete_length:
            break
        candidate, dangles, cuts, invalid = polygonize_full(union_all(segments, grid_size=grid_size))
        remaining_length = dangles.length + cuts.length + invalid.length
        if not candidate.is_empty and remaining_length < incomplete_length:
            polygons = candidate
            incomplete_length = remaining_length
            repaired = True
    return _resolve_polygon_faces(polygons.geoms), bool(incomplete_length), repaired


def _read_dxf(path):
    """Read a DXF, falling back to ezdxf's recovery mode for damaged or non-standard files."""
    try:
        document = ezdxf.readfile(path)
        if len(document.modelspace()):
            return document
        from ezdxf import recover

        recovered, _ = recover.readfile(path)
        return recovered if len(recovered.modelspace()) else document
    except Exception as first_error:  # noqa: BLE001
        try:
            from ezdxf import recover

            document, _auditor = recover.readfile(path)
            return document
        except Exception:  # noqa: BLE001
            raise first_error


def unreadable_result(source_name, error):
    """A reviewable placeholder for a drawing that could not be read automatically.

    The drawing is still listed (status "review") so the person can fill in its details,
    or exclude it, instead of the whole file being lost as a failure.
    """
    reason = str(error).strip() or (type(error).__name__ if isinstance(error, BaseException) else "unknown error")
    metadata = _metadata("", source_name)
    metadata.update({
        "units": None,
        "scale_mm_per_unit": None,
        "geometry": None,
        "geometry_fingerprint": None,
        "preview_svg": "",
        "status": "review",
        "review_flags": [
            f"Could not read this drawing automatically ({reason[:200]}). "
            "Enter the material, thickness, size and scale manually, or exclude it from nesting."
        ],
    })
    metadata.setdefault("length_mm", None)
    metadata.setdefault("width_mm", None)
    return metadata


def _recover_open_shell(segments, faces):
    """Recover a review candidate when only the internal holes closed in a large DXF."""
    _, bridges, loose, invalid = polygonize_full(union_all(segments, grid_size=.0001))
    if not bridges.is_empty or not invalid.is_empty or loose.length < 1000:
        return None
    chains = linemerge(loose)
    chains = list(getattr(chains, "geoms", [chains]))
    # Some exports overshoot a junction by a fraction of a millimetre.
    long_edges = [line for line in chains if line.length > .3]
    if not long_edges or len(chains) - len(long_edges) > 1:
        return None
    shell = linemerge(long_edges)
    if shell.geom_type != "LineString" or not shell.is_simple:
        return None
    gap = math.dist(shell.coords[0], shell.coords[-1])
    if not 0 < gap <= .2:
        return None
    outline = Polygon(shell.coords)
    if not outline.is_valid or not all(outline.contains(face) and not face.interiors for face in faces):
        return None
    candidate = Polygon(outline.exterior, [face.exterior for face in faces])
    return (candidate, gap) if candidate.is_valid else None


def _merge_shared_face(faces):
    """Remove an internal seam around a tiny tab, retaining its entire outer perimeter."""
    if len(faces) == 2:
        main, tab = sorted(faces, key=lambda shape: -shape.area)
        if (tab.area < main.area * .001 and not tab.interiors and main.touches(tab)
                and main.intersection(tab).length >= tab.length / 2 - 1e-9):
            merged = main.union(tab)
            if merged.geom_type == "Polygon" and merged.is_valid and len(merged.interiors) == len(main.interiors):
                return [merged]
    return faces


def _extract_dxf(path, source_name):
    document = _read_dxf(path)
    modelspace = document.modelspace()
    unit_code = int(document.header.get("$INSUNITS", 0) or 0)
    unit_factor = UNIT_FACTORS.get(unit_code)
    units = UNIT_NAMES.get(unit_code)
    flags = []
    if unit_factor is None:
        if DEFAULT_DXF_SCALE_MM_PER_UNIT is None:
            flags.append("DXF drawing units are missing or unsupported; set a verified scale before nesting.")
        elif unit_code == 0:
            unit_factor = DEFAULT_DXF_SCALE_MM_PER_UNIT
            flags.append(f"Info: Configured DXF scale of {unit_factor:g} mm per unit was applied.")
        else:
            flags.append("DXF drawing units are missing or unsupported; set a verified scale before nesting.")

    segments = []
    source_curves = []
    tolerance = 0.005 / unit_factor if unit_factor else 0.001
    text_parts = []
    entities = list(modelspace)
    stack = list(entities)
    seen_blocks = 0
    while stack:
        entity = stack.pop()
        if entity.dxftype() == "INSERT":
            seen_blocks += 1
            if seen_blocks <= 10000:
                try:
                    stack.extend(entity.virtual_entities())
                except (ValueError, ezdxf.DXFError):
                    flags.append("One or more block references could not be expanded.")
            continue
        if entity.dxftype() in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF"):
            try:
                text_parts.append(entity.plain_text() if entity.dxftype() == "MTEXT" else entity.dxf.text)
            except (AttributeError, ezdxf.DXFError):
                pass
        if entity.dxftype() == "DIMENSION":
            try:
                text_parts.append(entity.dxf.text)
            except (AttributeError, ezdxf.DXFError):
                pass
        if entity.dxftype() not in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE"):
            continue
        line_type = entity.dxf.linetype.upper()
        if line_type == "BYLAYER" and entity.dxf.layer in document.layers:
            line_type = document.layers.get(entity.dxf.layer).dxf.linetype.upper()
        if line_type.startswith(("HIDDEN", "CENTER", "CENTRE")):
            continue
        try:
            from ezdxf.path import make_path

            kind = entity.dxftype()
            if kind in ("LWPOLYLINE", "POLYLINE") and entity.has_arc:
                stack.extend(entity.virtual_entities())
                continue
            if kind in ("ARC", "CIRCLE") and abs(abs(entity.dxf.extrusion.z) - 1) < 1e-10:
                center = entity.ocs().to_wcs(entity.dxf.center)
                radius = entity.dxf.radius
                if not math.isfinite(radius) or radius <= 0:
                    raise ValueError("A DXF arc or circle has an invalid radius.")
                start_angle = entity.dxf.start_angle if kind == "ARC" else 0
                sweep = (entity.dxf.end_angle - start_angle) % 360 if kind == "ARC" else 360
                if kind == "ARC" and math.isclose(sweep, 0):
                    continue
                if entity.dxf.extrusion.z < 0:
                    start_angle, sweep = 180 - start_angle, -sweep
                command = ["A", center.x, center.y, radius, start_angle % 360, sweep]
                vertices = arc_vertices(*command[1:], tolerance)
                source_curves.append((vertices, command))
            else:
                if kind in ("ARC", "CIRCLE", "SPLINE", "ELLIPSE"):
                    flags.append(VECTOR_CURVE_REVIEW)
                vertices = [(point.x, point.y) for point in make_path(entity).flattening(distance=tolerance, segments=8)]
            if len(vertices) >= 2:
                if math.dist(vertices[0], vertices[-1]) > 1e-6:
                    kind = entity.dxftype()
                    if (kind == "LWPOLYLINE" and entity.closed) or (kind == "POLYLINE" and entity.is_closed):
                        vertices.append(vertices[0])
                if len(vertices) >= 4 and math.dist(vertices[0], vertices[-1]) <= 1e-6:
                    segments.append(LineString(vertices))
                else:
                    segments.extend(LineString([a, b]) for a, b in zip(vertices, vertices[1:]) if math.dist(a, b) > 1e-9)
        except (ValueError, TypeError, AttributeError, ezdxf.DXFError):
            flags.append(f"Could not flatten a {entity.dxftype()} entity.")

    polygon_list, incomplete, repaired = _polygonize_segments(segments, 1e-6, 1e-4) if segments else ([], False, False)
    if repaired:
        flags.append("Tiny endpoint gaps were joined to recover the DXF outline; verify it against the original.")
    if incomplete:
        candidate = _recover_open_shell(segments, polygon_list) if polygon_list and unit_code in (0, 4) else None
        if candidate:
            outline, gap = candidate
            polygon_list = [outline]
            flags.append(f"Open outer boundary bridged by {gap:.3f} drawing units. Verify the recovered outline before cutting.")
        else:
            flags.append("Open or invalid boundary entities were detected; review the outline.")
    else:
        merged = _merge_shared_face(polygon_list)
        if merged is not polygon_list:
            flags.append("Info: Joined a small adjoining face along its shared internal seam.")
            polygon_list = merged
    if not polygon_list:
        flags.append("No usable closed component outline was found. A closed profile is needed for nesting.")
    if len(polygon_list) > 1:
        flags.append("Multiple separate closed outlines found; confirm they all belong to this component.")

    geometry = _polygons_to_geometry(polygon_list)
    if attach_source_curves(geometry, source_curves, tolerance, snapped=repaired):
        flags.append(VECTOR_CURVE_REVIEW)
    metadata = _metadata("\n".join(text_parts), source_name)
    if DEFAULT_MATERIAL and not metadata["material"]:
        metadata["material"] = DEFAULT_MATERIAL
        flags.append(f'Info: Configured default material "{DEFAULT_MATERIAL}" was applied.')
    raw_length, raw_width = _dimension_from_geometry(geometry)
    if unit_factor is None and unit_code == 0 and raw_length is not None:
        # Most laser/plasma DXFs are unitless millimetre files. Use 1 mm per unit when the
        # size is plausible for a plate; a matching PDF can later confirm or replace it.
        longest = max(raw_length, raw_width)
        if DXF_PLAUSIBLE_EXTENT_MM[0] <= longest <= DXF_PLAUSIBLE_EXTENT_MM[1]:
            unit_factor = 1.0
            flags[:] = [flag for flag in flags if not flag.startswith("DXF drawing units are missing")]
            flags.append(f"{ASSUMED_DXF_SCALE_FLAG} ({longest:g} units long); it is checked against the "
                         "matching PDF when one is available.")
    if unit_factor is not None and raw_length is not None:
        metadata["length_mm"] = raw_length * unit_factor
        metadata["width_mm"] = raw_width * unit_factor
    else:
        metadata["length_mm"] = None
        metadata["width_mm"] = None
    fingerprint = _fingerprint(_polygons_to_geometry(polygon_list, unit_factor or 1.0)) if geometry else None
    return {
        **metadata,
        "units": units,
        "scale_mm_per_unit": unit_factor,
        "geometry": geometry,
        "geometry_fingerprint": fingerprint,
        "review_flags": flags,
        "preview_svg": _svg_preview(geometry) if geometry else _svg_paths([list(segment.coords) for segment in segments]),
        "status": "processed" if geometry and not flags else "review",
    }


def _drawing_segments(drawing, curves=None):
    segments = []
    for item in drawing.get("items", []):
        kind = item[0]
        if kind == "l":
            start, end = item[1], item[2]
            segments.append(LineString([(start.x, start.y), (end.x, end.y)]))
        elif kind == "re":
            rect = item[1]
            segments.append(LineString([(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1), (rect.x0, rect.y0)]))
        elif kind == "qu":
            quad = item[1]
            points = [(point.x, point.y) for point in (quad.ul, quad.ur, quad.lr, quad.ll)]
            segments.append(LineString(points + [points[0]]))
        elif kind == "c":
            start, control1, control2, end = [(point.x, point.y) for point in item[1:]]
            points = cubic_vertices(start, control1, control2, end, .002)
            if curves is not None:
                curves.append((points, ["C", *control1, *control2, *end]))
            segments.append(LineString(points))
    return segments


def _scale_from_dimension_lines(drawings, words, page):
    """(mm per point, (drawn, real)) when several printed dimensions agree on a standard ratio."""
    from collections import Counter

    from app.boss_detection import arrow_tips
    from app.dxf_reference import _dimension_measurements

    measured = [scale for _, _, scale in _dimension_measurements(
        words, arrow_tips(drawings, page.rect.width), page.rect.height)]
    votes = Counter()
    for drawn, real in PAPER_RATIOS:
        target = POINT_MM * real / drawn
        votes[(drawn, real)] = sum(1 for scale in measured if math.isclose(scale, target, rel_tol=.015))
    (drawn, real), count = votes.most_common(1)[0] if votes else ((1, 1), 0)
    runner_up = sorted(votes.values(), reverse=True)[1:2] or [0]
    if count >= 2 and count > runner_up[0]:
        return POINT_MM * real / drawn, (float(drawn), float(real))
    return None


def _extract_pdf_document(document, source_name):
    text_parts = []
    polygon_count = 0
    best_geometry = []
    best_area = 0.0
    best_is_raster = False
    best_curve_issue = False
    flags = []
    title_scale = None      # (mm per point, (drawing, real), confirmed by printed dimensions)
    title_grade = None
    scale_source = "the title block"
    for page in document:
        textpage = page.get_textpage()   # parse the page text once and reuse it below
        text_parts.append(page.get_text("text", textpage=textpage))
        drawings = page.get_drawings()
        edge_count = sum(16 if item[0] == "c" else 4 if item[0] in {"re", "qu"} else 1
                         for drawing in drawings for item in drawing["items"])
        dense = edge_count > MAX_PDF_PAGE_VECTOR_EDGES
        if dense:
            flags.append(f"Page {page.number + 1} has dense vector artwork; any outline from this page is approximate.")
        source_curves = []
        page_segments = [] if dense else [
            segment for drawing in drawings if drawing.get("type") in ("s", "fs")
            for segment in _drawing_segments(drawing, source_curves)
        ]
        # Filled shapes are text glyphs and arrowheads; only stroked line work forms the views.
        line_work = None
        try:
            stroked = [drawing for drawing in drawings if not drawing.get("fill")]
            if sum(len(drawing["items"]) for drawing in stroked) <= MAX_PDF_PAGE_VECTOR_EDGES:
                line_work = [segment for drawing in stroked for segment in _drawing_segments(drawing)]
        except Exception:  # noqa: BLE001
            logger.warning("Line work could not be read for %s", source_name, exc_info=True)
        if BOSS_REASON not in flags and line_work is not None:
            try:
                if page_has_raised_boss(text_parts[-1], drawings, line_work, page.rect.width, page.rect.height):
                    flags.append(BOSS_REASON)
            except Exception:  # noqa: BLE001 - an optional check must never stop a drawing from loading
                logger.warning("Raised-boss check skipped for %s", source_name, exc_info=True)
        if title_scale is None or title_grade is None:
            try:
                words = page.get_text("words", textpage=textpage)
                if title_grade is None:
                    title_grade = title_material(words, page.rect.height)
                found = scale_from_title_block(words, page.rect.width, page.rect.height) if title_scale is None else None
                if title_scale is None and not found and not dense:
                    found = _scale_from_dimension_lines(drawings, words, page)
                    if found:
                        scale_source = "the printed dimension lines"
                if found:
                    mm_per_point, ratio = found
                    lengths = [math.dist(a, b) for segment in line_work or [] for a, b in zip(segment.coords, segment.coords[1:])]
                    title_scale = (mm_per_point, ratio, confirm_scale(
                        words, page.rect.width, page.rect.height, lengths, mm_per_point))
            except Exception:  # noqa: BLE001 - reading the title block is best effort
                logger.warning("Title block could not be read for %s", source_name, exc_info=True)
        del drawings
        page_polygons = []
        repaired = False
        raster = False
        if page_segments:
            page_segments = [
                LineString([(x, page.rect.height - y) for x, y in segment.coords])
                for segment in page_segments
            ]
            page_polygons, incomplete, repaired = _polygonize_segments(page_segments, 1e-5)
            if repaired:
                flags.append("Tiny endpoint gaps were joined to recover a PDF outline; verify it against the original.")
            if incomplete:
                flags.append("Open or invalid vector boundaries were detected; review the outline.")
            page_polygons = [
                polygon for polygon in page_polygons
                if not (
                    polygon.bounds[2] - polygon.bounds[0] >= page.rect.width * 0.97
                    and polygon.bounds[3] - polygon.bounds[1] >= page.rect.height * 0.97
                )
            ]
        if not page_polygons:
            try:
                raster_polygons = _raster_pdf_outlines(page)
                if raster_polygons:
                    page_polygons = raster_polygons
                    raster = True
            except (ImportError, RuntimeError, OSError) as exc:
                flags.append(f"Raster outline detection was unavailable: {exc}")
        polygon_count += len(page_polygons)
        if page_polygons:
            largest = max(page_polygons, key=lambda item: item.area)
            if not best_geometry or (best_is_raster and not raster) or (best_is_raster == raster and largest.area > best_area):
                best_area = largest.area
                best_is_raster = raster
                best_geometry = _polygons_to_geometry([largest])
                flipped_curves = [
                    ([(x, page.rect.height - y) for x, y in vertices],
                     ["C", command[1], page.rect.height - command[2], command[3], page.rect.height - command[4],
                      command[5], page.rect.height - command[6]])
                    for vertices, command in source_curves
                ] if not raster else []
                best_curve_issue = attach_source_curves(best_geometry, flipped_curves, .002, snapped=repaired)
    text = "\n".join(text_parts)
    if not text.strip():
        try:
            import pytesseract

            _, gray = _pdf_raster(document[0])
            text = pytesseract.image_to_string(gray, timeout=8)
            flags.append("Scanned PDF; OCR text may need verification.")
        except (ImportError, RuntimeError, OSError) as exc:
            flags.append(f"PDF has no extractable text; OCR unavailable: {exc}")

    if not best_geometry:
        flags.append("No usable closed component outline was found. A closed profile is needed for nesting.")
    if polygon_count > 1:
        flags.append("Multiple closed outlines found; confirm the selected component boundaries.")
    if best_is_raster:
        flags.append("Raster-derived outline is approximate; available for drawing review.")
    if best_curve_issue:
        flags.append(VECTOR_CURVE_REVIEW)

    geometry = best_geometry
    metadata = _metadata(text, source_name)
    metadata["units"] = "pdf_pt"
    metadata["scale_mm_per_unit"] = None
    if geometry:
        if title_scale:
            mm_per_point, (drawn, real), confirmed = title_scale
            label = f"{drawn:g}:{real:g}"
            metadata["scale_mm_per_unit"] = mm_per_point
            raw_length, raw_width = _dimension_from_geometry(geometry)
            metadata["length_mm"], metadata["width_mm"] = raw_length * mm_per_point, raw_width * mm_per_point
            if confirmed:
                flags.append(f"Info: Scale {label} read from {scale_source} and confirmed by the printed dimensions.")
            else:
                flags.append(
                    f"Scale {label} was read from {scale_source} but could not be confirmed against the printed "
                    "dimensions; verify it before nesting."
                )
        else:
            # Last resort: the sheet is assumed to be exported at true size (1:1).
            mm_per_point = POINT_MM
            metadata["scale_mm_per_unit"] = mm_per_point
            raw_length, raw_width = _dimension_from_geometry(geometry)
            metadata["length_mm"], metadata["width_mm"] = raw_length * mm_per_point, raw_width * mm_per_point
            flags.append("Scale 1:1 was assumed because no scale could be read from the title block or the "
                         "printed dimensions; verify it against the original before nesting.")
    if not metadata["material"]:
        if title_grade:
            metadata["material"] = title_grade
            flags.append("Info: Material read from the title block.")
        elif DEFAULT_MATERIAL:
            metadata["material"] = DEFAULT_MATERIAL
            flags.append(f'Info: Material is not stated on the drawing; the default "{DEFAULT_MATERIAL}" was applied.')
    metadata["geometry"] = geometry
    metadata["geometry_fingerprint"] = _fingerprint(geometry) if geometry else None
    metadata["review_flags"] = flags
    metadata["preview_svg"] = _svg_preview(geometry)
    metadata["status"] = "processed" if geometry and not blocking_flags(flags) else "review"
    return metadata


def _extract_pdf(path, source_name):
    with fitz.open(path) as document:
        return _extract_pdf_document(document, source_name)


def _pdf_raster(page):
    import numpy as np

    zoom = min(2, math.sqrt(MAX_PDF_RASTER_PIXELS / page.rect.get_area()))
    pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY, alpha=False)
    return zoom, np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width)


def _raster_pdf_outlines(page):
    import cv2

    cv2.setNumThreads(1)
    zoom, gray = _pdf_raster(page)
    height, width = gray.shape
    _, binary = cv2.threshold(gray, 245, 255, cv2.THRESH_BINARY_INV)
    # Keep selectable PDF labels out of the raster contour search.
    for word in page.get_text("words"):
        bounds = (fitz.Rect(word[:4]) * page.rotation_matrix) & page.rect
        if not bounds.is_empty:
            binary[
                max(0, math.floor(bounds.y0 * zoom) - 1):min(height, math.ceil(bounds.y1 * zoom) + 1),
                max(0, math.floor(bounds.x0 * zoom) - 1):min(width, math.ceil(bounds.x1 * zoom) + 1),
            ] = 0
    contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    page_area = width * height
    min_area = max(20, page_area * 0.0005)
    found = []
    for contour in contours:
        area = cv2.contourArea(contour)
        _, _, contour_width, contour_height = cv2.boundingRect(contour)
        if area < min_area or (contour_width >= width * 0.97 and contour_height >= height * 0.97 and area > page_area * 0.75):
            continue
        approximated = cv2.approxPolyDP(contour, max(0.75, cv2.arcLength(contour, True) * 0.0005), True)
        points = [(float(point[0][0]) / zoom, page.rect.height - float(point[0][1]) / zoom) for point in approximated]
        if len(points) < 3:
            continue
        points.append(points[0])
        polygon = Polygon(points)
        if polygon.is_valid and polygon.area > 0:
            found.append(polygon)
    return found


def extract_drawing(path, source_name, extension):
    extension = extension.lower().lstrip(".")
    if extension not in ("dxf", "pdf"):
        raise ValueError(f"Unsupported drawing type: {extension}")
    try:
        return _extract_dxf(path, source_name) if extension == "dxf" else _extract_pdf(path, source_name)
    except Exception as exc:  # noqa: BLE001 - every readable-type file must end up listed
        logger.warning("Could not extract %s; listing it for manual review", source_name, exc_info=True)
        return unreadable_result(source_name, exc)
