"""Source curves paired with bounded-error polygons for placement and collision checks."""
from math import ceil, cos, dist, floor, pi, radians, sin, sqrt, tan, tau


def arc_vertices(cx, cy, radius, start, sweep, tolerance):
    start = radians(start)
    sweep = radians(sweep)
    step = min(pi / 4, sqrt(8 * tolerance / radius))
    count = max(1, ceil(abs(sweep) / step))
    if count > 16384:
        raise ValueError("Curve exceeds the supported contour precision budget.")
    parameters = {i / count for i in range(count + 1)}
    for quarter in range(-8, 13):
        parameter = (quarter * pi / 2 - start) / sweep
        if 0 < parameter < 1:
            parameters.add(parameter)
    vertices = []
    for t in sorted(parameters):
        point = (cx + radius * cos(start + sweep * t), cy + radius * sin(start + sweep * t))
        if not vertices or dist(vertices[-1], point) > 1e-7:
            vertices.append(point)
    if abs(abs(sweep) - tau) < 1e-9:
        vertices[-1] = vertices[0]
    if len(vertices) < 2:
        raise ValueError("Curve is smaller than the supported contour precision.")
    return vertices


def cubic_vertices(start, first, second, end, tolerance):
    points = [start]
    stack = [(start, first, second, end, 0)]

    def midpoint(a, b):
        return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)

    def deviation(point, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length_squared = dx * dx + dy * dy
        if not length_squared:
            return dist(point, a)
        ratio = ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / length_squared
        t = min(1, max(0, ratio))
        return dist(point, (a[0] + t * dx, a[1] + t * dy))

    while stack:
        a, b, c, d, depth = stack.pop()
        if max(deviation(b, a, d), deviation(c, a, d)) <= tolerance:
            points.append(d)
            continue
        if depth >= 15:
            raise ValueError("Curve exceeds the supported contour precision budget.")
        ab, bc, cd = midpoint(a, b), midpoint(b, c), midpoint(c, d)
        left, right = midpoint(ab, bc), midpoint(bc, cd)
        center = midpoint(left, right)
        stack.extend(((center, right, cd, d, depth + 1), (a, ab, left, center, depth + 1)))
    return points


def _reverse_curve(vertices, command):
    if command[0] == "A":
        _, x, y, radius, start, sweep = command
        return ["A", x, y, radius, start + sweep, -sweep]
    _, x1, y1, x2, y2, _, _ = command
    return ["C", x2, y2, x1, y1, *vertices[0]]


def attach_source_curves(geometry, curves, tolerance, snapped=False):
    """Replace sampled edge runs with their original vector commands for export."""
    if not curves:
        return False

    # GEOS can round either side of a grid boundary during endpoint repair.
    # Match nearby source vertices across neighboring cells.
    epsilon = .00016 if snapped else .000002

    def key(point):
        return tuple(floor(value / epsilon) for value in point)

    def nearby(index, point):
        x, y = key(point)
        return (item for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                for item in index.get((x + dx, y + dy), ()))

    starts = {}
    curved_edges = {}
    for vertices, command in curves:
        for chain, vector in ((vertices, command), (vertices[::-1], _reverse_curve(vertices, command))):
            starts.setdefault(key(chain[0]), []).append((chain, vector))
            for a, b in zip(chain, chain[1:]):
                curved_edges.setdefault(key(a), []).append((a, b))

    def is_sampled_curve_edge(a, b):
        return any(dist(a, x) <= epsilon and dist(b, y) <= epsilon for x, y in nearby(curved_edges, a))

    complete = True
    for polygon in geometry:
        paths = []
        contains_curves = False
        for ring in [polygon["outer"], *polygon.get("holes", [])]:
            points = ring[:-1]
            n = len(points)
            doubled = points + points + points[:1]
            matches = {}
            for index in range(n):
                for chain, command in nearby(starts, points[index]):
                    if len(chain) <= n + 1 and all(dist(a, b) <= epsilon for a, b in
                                                    zip(chain, doubled[index:index + len(chain)])):
                        matches[index] = (len(chain) - 1, command)
                        break
            if not matches:
                if any(is_sampled_curve_edge(a, b) for a, b in zip(points, points[1:] + points[:1])):
                    complete = False
                paths.append(None)
                continue
            first = next(iter(matches))
            path = [["M", *points[first]]]
            position = first
            while position < first + n:
                index = position % n
                if index in matches:
                    span, command = matches[index]
                    path.append(command)
                    position += span
                else:
                    next_index = (index + 1) % n
                    if is_sampled_curve_edge(points[index], points[next_index]):
                        complete = False
                    path.append(["L", *points[next_index]])
                    position += 1
            paths.append(path)
            contains_curves = True
        if contains_curves:
            polygon["contour_paths"] = paths
            polygon["chord_error_units"] = tolerance + epsilon
    return not complete


def _arc_beziers(command):
    _, cx, cy, radius, start, sweep = command
    count = ceil(abs(sweep) / 11.25)
    delta = radians(sweep / count)
    factor = 4 / 3 * tan(delta / 4)
    for i in range(count):
        a = radians(start) + i * delta
        b = a + delta
        yield ["C", cx + radius * (cos(a) - factor * sin(a)), cy + radius * (sin(a) + factor * cos(a)),
               cx + radius * (cos(b) + factor * sin(b)), cy + radius * (sin(b) - factor * cos(b)),
               cx + radius * cos(b), cy + radius * sin(b)]


def placed_contour_paths(geometry, scale, rotation, offset_x, offset_y):
    """Transform source paths by the same uniform scale and rigid pose as the polygon."""
    c, s = cos(radians(rotation)), sin(radians(rotation))
    paths = []
    for polygon in geometry:
        rings = [polygon["outer"], *polygon.get("holes", [])]
        stored = polygon.get("contour_paths") or [None] * len(rings)
        for ring, path in zip(rings, stored):
            path = path or [["M", *ring[0]], *([["L", *point] for point in ring[1:]])]
            transformed = []
            for command in path:
                commands = _arc_beziers(command) if command[0] == "A" else (command,)
                for kind, *coords in commands:
                    points = []
                    for x, y in zip(coords[::2], coords[1::2]):
                        points.extend((scale * (c * x - s * y) + offset_x, scale * (s * x + c * y) + offset_y))
                    transformed.append([kind, *points])
            paths.append(transformed)
    return paths
