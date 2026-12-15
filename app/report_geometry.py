from shapely.geometry import Point, Polygon


def parts_on_sheet(layout):
    grouped = {}
    for part in layout["parts"]:
        key = part.get("drawing_id") or part["part_number"]
        if key not in grouped:
            grouped[key] = [part, 0]
        grouped[key][1] += 1
    return sorted(grouped.values(), key=lambda row: str(row[0]["part_number"] or "").casefold())


def draw_part_outline(pdf, part, x, y, scale):
    contours = part.get("contour_paths")
    if not contours:
        contours = (
            [["M", *ring[0]], *[["L", *point] for point in ring[1:]]]
            for polygon in part["geometry"] for ring in [polygon["outer"], *polygon.get("holes", [])]
        )
    for contour in contours:
        path = pdf.beginPath()
        for command, *coordinates in contour:
            points = []
            for px, py in zip(coordinates[::2], coordinates[1::2]):
                points.extend((x + px * scale, y + py * scale))
            if command == "M":
                path.moveTo(*points)
            elif command == "L":
                path.lineTo(*points)
            else:
                path.curveTo(*points)
        path.close()
        pdf.drawPath(path, stroke=1, fill=0)


def draw_part_thumbnail(pdf, part, x, y, width, height):
    points = [point for polygon in part["geometry"] for point in polygon["outer"]]
    if not points:
        return
    xs, ys = zip(*points)
    left, bottom = min(xs), min(ys)
    span_x, span_y = max(xs) - left, max(ys) - bottom
    if not span_x or not span_y:
        return
    scale = min(width / span_x, height / span_y)
    draw_part_outline(pdf, part, x + (width - span_x * scale) / 2 - left * scale,
                      y + (height - span_y * scale) / 2 - bottom * scale, scale)


def draw_part_label(pdf, part, x, y, scale, max_size):
    if not part["geometry"]:
        return
    solid = max((Polygon(profile["outer"], profile.get("holes", [])) for profile in part["geometry"]),
                key=lambda shape: shape.area)
    left, bottom, right, top = solid.bounds
    point = Point((left + right) / 2, (bottom + top) / 2)
    if not solid.contains(point):
        point = solid.representative_point()
    label = (part["part_number"] or part["component_name"] or "Part")[:72]
    available = point.distance(solid.boundary) * scale
    label_width = pdf.stringWidth(label, "Helvetica", 1)
    if not label_width:
        return
    label_size = min(max_size, available, available * 1.6 / label_width)
    if label_size >= 2.5:
        pdf.setFillColorRGB(.08, .16, .20)
        pdf.setFont("Helvetica", label_size)
        pdf.drawCentredString(x + point.x * scale, y + point.y * scale - label_size * .3, label)


def draw_stock_outline(pdf, layout, x, y, scale):
    length, width = layout["sheet_length_mm"], layout["sheet_width_mm"]
    pdf.setStrokeColorRGB(.12, .19, .23)
    pdf.rect(x, y, length * scale, width * scale, stroke=1, fill=0)
    inset = layout.get("sheet_margin_mm", 0) + layout.get("kerf_mm", 0) / 2
    if inset:
        pdf.saveState()
        pdf.setDash(4, 3)
        pdf.setStrokeColorRGB(.55, .61, .63)
        pdf.rect(x + inset * scale, y + inset * scale, (length - 2 * inset) * scale,
                 (width - 2 * inset) * scale, stroke=1, fill=0)
        pdf.restoreState()

    req_l, req_w = layout.get("required_length_mm"), layout.get("required_width_mm")
    if req_l and req_w and (req_l < length - 1 or req_w < width - 1):
        pdf.saveState()
        pdf.setDash(5, 3)
        pdf.setStrokeColorRGB(.84, .16, .16)
        pdf.setFillColorRGB(.84, .16, .16)
        pdf.rect(x, y, req_l * scale, req_w * scale, stroke=1, fill=0)
        pdf.setFont("Helvetica-Bold", 7)
        pdf.drawRightString(x + req_l * scale, y + req_w * scale + 3, f"REQ {req_w:g} W x {req_l:g} L")
        pdf.restoreState()
