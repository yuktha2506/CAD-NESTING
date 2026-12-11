"""Detect plate-with-raised-boss drawings, which cannot be cut from flat sheet.

A flat sheet part has a constant thickness. A drawing such as a plate with a
turned or welded threaded boss shows a *stepped* side view (the plate plus a
shorter block standing on it) and normally carries a thread note such as
``THREAD M8X1-6H``. Both signals are required, so a flat plate that only has a
tapped hole is still nested.
"""
import math
import re

from shapely.geometry import LineString, Polygon
from shapely import union_all
from shapely.ops import polygonize_full, unary_union
from shapely.strtree import STRtree

THREAD_NOTE = re.compile(r"\b(?:THREAD(?:ED)?|THD)\s*[:\-]?\s*M\s?\d", re.I)

MAX_CLUSTER_PAGE_FRACTION = 0.15   # a view of one part is small compared with the sheet
EDGE_MARGIN_FRACTION = 0.02        # ignore frames and title blocks hugging the page edge
MIN_NOTCH_FRACTION = 0.10          # share of the bounding box left empty by the step
MIN_FACE_PAGE_FRACTION = 0.0002


def has_thread_note(text):
    return bool(THREAD_NOTE.search(text or ""))


def _triangle_points(drawing):
    if not drawing.get("fill") or len(drawing["items"]) != 3 or any(i[0] != "l" for i in drawing["items"]):
        return None
    points = []
    for item in drawing["items"]:
        for point in (item[1], item[2]):
            if not any(math.dist((point.x, point.y), other) < 1e-3 for other in points):
                points.append((point.x, point.y))
    return points if len(points) == 3 else None


def arrow_tips(drawings, page_width):
    """Return (tip, axis, length) for dimension arrowheads.

    Arrowheads are small filled triangles that share no corner with another
    filled triangle. Text drawn as filled glyph meshes is made of connected
    triangles, so it is not mistaken for arrows.
    """
    triangles = [points for points in map(_triangle_points, drawings) if points]
    corners = {}
    for points in triangles:
        for point in points:
            key = (round(point[0], 2), round(point[1], 2))
            corners[key] = corners.get(key, 0) + 1
    tips = []
    limit = page_width * 0.04
    for points in triangles:
        if any(corners[(round(p[0], 2), round(p[1], 2))] > 1 for p in points):
            continue
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        if max(max(xs) - min(xs), max(ys) - min(ys)) > limit:
            continue
        best = None
        for index, tip in enumerate(points):
            a, b = [p for i, p in enumerate(points) if i != index]
            base = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            span = math.dist(tip, base)
            if best is None or span > best[0]:
                best = (span, tip, base)
        length, tip, base = best
        if length > 1e-9:
            tips.append((tip, ((tip[0] - base[0]) / length, (tip[1] - base[1]) / length), length))
    return tips


def drop_dimension_lines(segments, tips):
    """Remove segments that run out of a dimension arrowhead along its axis."""
    if not tips:
        return segments
    kept = []
    for segment in segments:
        coords = list(segment.coords)
        drop = False
        if len(coords) == 2:
            for tip, axis, length in tips:
                for end, other in ((coords[0], coords[1]), (coords[1], coords[0])):
                    if math.dist(end, tip) <= max(length * 0.5, 0.2):
                        dx, dy = other[0] - end[0], other[1] - end[1]
                        norm = math.hypot(dx, dy)
                        if norm > 1e-9 and abs(dx * axis[1] - dy * axis[0]) / norm < 0.05:
                            drop = True
        if not drop:
            kept.append(segment)
    return kept


def _is_orthogonal(coords, tolerance):
    return all(
        abs(a[0] - b[0]) <= tolerance or abs(a[1] - b[1]) <= tolerance
        for a, b in zip(coords, coords[1:])
    )


def step_extents(segments, page_width, page_height):
    """Edge lengths of a stepped (T or L) outline formed by touching rectangles.

    Returns an empty list when no stepped outline is found."""
    if not segments:
        return []
    page_area = page_width * page_height
    tolerance = max(page_width, page_height) * 1e-4
    # PDF coordinates carry tiny rounding gaps; snap so touching edges really touch.
    polygons, _, _, _ = polygonize_full(union_all(segments, grid_size=max(page_width, page_height) * 6e-5))
    faces = []
    for polygon in polygons.geoms:
        shell = Polygon(polygon.exterior)
        if not page_area * MIN_FACE_PAGE_FRACTION <= shell.area <= page_area * MAX_CLUSTER_PAGE_FRACTION:
            continue
        if shell.envelope.area - shell.area > shell.area * 0.01:
            continue
        faces.append(polygon)
    if len(faces) < 2:
        return []

    tree = STRtree(faces)
    parent = list(range(len(faces)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for index, face in enumerate(faces):
        for other in tree.query(face.buffer(tolerance)):
            if other != index and face.buffer(tolerance).intersection(faces[other].buffer(tolerance)).area > 0:
                shared = face.boundary.intersection(faces[other].boundary)
                if shared.length > tolerance * 10:
                    parent[find(index)] = find(other)

    clusters = {}
    for index in range(len(faces)):
        clusters.setdefault(find(index), []).append(faces[index])
    margin_x, margin_y = page_width * EDGE_MARGIN_FRACTION, page_height * EDGE_MARGIN_FRACTION
    for members in clusters.values():
        if len(members) < 2:
            continue
        merged = unary_union([Polygon(face.exterior).buffer(tolerance, join_style="mitre") for face in members])
        if merged.geom_type != "Polygon":
            continue
        outline = Polygon(merged.exterior).buffer(-tolerance, join_style="mitre").simplify(tolerance * 2)
        if outline.geom_type != "Polygon" or outline.is_empty:
            continue
        min_x, min_y, max_x, max_y = outline.bounds
        if (min_x < margin_x or min_y < margin_y
                or max_x > page_width - margin_x or max_y > page_height - margin_y):
            continue
        coords = list(outline.exterior.coords)
        corners = len(coords) - 1
        if corners not in (6, 8) or not _is_orthogonal(coords, tolerance * 2):
            continue
        bounds_area = (max_x - min_x) * (max_y - min_y)
        if (bounds_area - outline.area) / bounds_area >= MIN_NOTCH_FRACTION:
            # Edge lengths of the stepped outline (the longest is the plate itself). The far edge
            # of the raised block is among them, whatever hidden lines split the faces.
            edges = sorted(math.dist(a, b) for a, b in zip(coords, coords[1:]))
            return edges[:-1]
    return []


def has_stepped_view(segments, page_width, page_height):
    return bool(step_extents(segments, page_width, page_height))


def circles(drawings):
    """(cx, cy, diameter) of every circle drawn as four Bezier arcs."""
    found = []
    for drawing in drawings:
        if drawing.get("fill"):
            continue
        curves = [item for item in drawing["items"] if item[0] == "c"]
        if len(curves) % 4 or not curves:
            continue
        for start in range(0, len(curves), 4):
            points = [(p.x, p.y) for item in curves[start:start + 4] for p in item[1:]]
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            width, height = max(xs) - min(xs), max(ys) - min(ys)
            if width > 0 and abs(width - height) <= width * 0.02:
                found.append(((max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2, width))
    return found


def has_boss_ring(drawings, extents, tolerance=0.03):
    """Two concentric circles whose outer diameter equals the width of the raised block."""
    found = circles(drawings)
    for cx, cy, outer in found:
        if any(abs(outer - size) <= outer * tolerance for size in extents) and any(
            math.dist((cx, cy), (x, y)) < max(0.5, outer * 0.01) and d < outer * 0.95
            for x, y, d in found
        ):
            return True
    return False


def page_has_raised_boss(text, drawings, segments, page_width, page_height):
    """A stepped view, plus a thread note or a boss ring in the front view.

    ``segments`` must be the stroked line work only; filled shapes are text and arrows.
    Many CAD exports draw text as vector strokes, so the thread note is not always readable.
    """
    segments = drop_dimension_lines(segments, arrow_tips(drawings, page_width))
    extents = step_extents(segments, page_width, page_height)
    if not extents:
        return False
    return has_thread_note(text) or has_boss_ring(drawings, extents)
