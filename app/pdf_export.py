from io import BytesIO

from reportlab.lib.units import mm
from reportlab.pdfgen import canvas


def _draw_sheet(pdf, layout, summary, total_sheets):
    length = layout["sheet_length_mm"]
    width = layout["sheet_width_mm"]
    margin_x, margin_y = 15 * mm, 36 * mm
    page_width, page_height = (length + 30) * mm, (width + 66) * mm
    pdf.setPageSize((page_width, page_height))
    pdf.setTitle(f'CAD Nesting - Sheet {layout["sheet_number"]}')
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(margin_x, page_height - 13 * mm, "CAD NESTING LAYOUT")
    pdf.setFont("Helvetica", 8)
    title = (
        f'Sheet {layout["sheet_number"]} of {total_sheets}  |  '
        f'{layout["material"]}  |  {layout["thickness_mm"]:g} mm'
    )
    pdf.drawString(margin_x, page_height - 20 * mm, title)
    pdf.drawRightString(page_width - margin_x, page_height - 20 * mm, f'{length:g} x {width:g} mm')
    if layout.get("part_number"):
        pdf.drawString(margin_x, page_height - 25 * mm, f'Part: {layout["part_number"]}')

    pdf.setLineWidth(0.35)
    pdf.setStrokeColorRGB(0.12, 0.19, 0.23)
    pdf.rect(margin_x, margin_y, length * mm, width * mm, stroke=1, fill=0)
    for item in layout["parts"]:
        pdf.setStrokeColorRGB(0.04, 0.39, 0.49)
        pdf.setLineWidth(0.25)
        for polygon in item["geometry"]:
            for ring in [polygon["outer"]] + polygon.get("holes", []):
                path = pdf.beginPath()
                path.moveTo(margin_x + ring[0][0] * mm, margin_y + ring[0][1] * mm)
                for x, y in ring[1:]:
                    path.lineTo(margin_x + x * mm, margin_y + y * mm)
                path.close()
                pdf.drawPath(path, stroke=1, fill=0)
        coordinates = [point for part in item["geometry"] for point in part["outer"]]
        if coordinates:
            center_x = (min(point[0] for point in coordinates) + max(point[0] for point in coordinates)) / 2
            center_y = (min(point[1] for point in coordinates) + max(point[1] for point in coordinates)) / 2
            pdf.setFillColorRGB(0.08, 0.16, 0.2)
            pdf.setFont("Helvetica", 5)
            label = f'{item["part_number"]} | {item["component_name"]} | QTY {item["quantity"]}'
            pdf.drawCentredString(
                margin_x + center_x * mm,
                margin_y + center_y * mm,
                label[:72],
            )

    placed = layout["placed_count"]
    footer_y = 22 * mm
    pdf.setFont("Helvetica", 8)
    scrap = layout.get("scrap_percent", 100 - layout["utilization_percent"])
    pdf.drawString(margin_x, footer_y + 7 * mm, f"Parts on sheet: {placed}  |  Scrap rate: {scrap:.2f}%")
    pdf.drawString(margin_x, footer_y, f'Material utilization: {layout["utilization_percent"]:.2f}%')
    pdf.drawString(margin_x + 62 * mm, footer_y, f'Unused area: {layout["unused_area_mm2"]:,.2f} mm2')
    pdf.drawRightString(page_width - margin_x, footer_y, "Drawing scale: 1:1 when printed at actual size")
    pdf.showPage()


def generate_nesting_pdf(layouts, summary, sheet_number=None):
    if not layouts:
        raise ValueError("There are no validated sheets to export.")
    selected = layouts
    if sheet_number is not None:
        selected = [layout for layout in layouts if layout["sheet_number"] == sheet_number]
        if not selected:
            raise ValueError(f"Sheet {sheet_number} does not exist in this nesting run.")
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pageCompression=1)
    for layout in selected:
        _draw_sheet(pdf, layout, summary, len(layouts))
    pdf.save()
    buffer.seek(0)
    return buffer
