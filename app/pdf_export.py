from io import BytesIO

from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from app.report_geometry import draw_part_label, draw_part_outline, draw_part_thumbnail, draw_stock_outline, parts_on_sheet


def _draw_sheet(pdf, layout, summary, total_sheets):
    length = layout["sheet_length_mm"]
    width = layout["sheet_width_mm"]
    text_size = min(24, max(8, min(length, width) * mm / 170))
    title_size = text_size * 1.4
    text_left = 15 * mm
    margin_x = max(text_left, (145 - length) * mm / 2)
    stock_footer = max(32 * mm, text_size * 5)
    parts = parts_on_sheet(layout)
    row_height = max(18, text_size * 1.65)
    margin_y = stock_footer + (len(parts) + 2) * row_height
    header = max(20 * mm, title_size * 3)
    page_width, page_height = length * mm + 2 * margin_x, width * mm + margin_y + header
    pdf.setPageSize((page_width, page_height))
    pdf.setTitle(f'CAD Nesting - Sheet {layout["sheet_number"]}')
    pdf.setFont("Helvetica-Bold", title_size)
    pdf.drawString(text_left, page_height - title_size * 1.25, "CAD NESTING LAYOUT")
    pdf.setFont("Helvetica", text_size)
    title = (
        f'Sheet {layout["sheet_number"]} of {total_sheets}  |  '
        f'{layout["material"]}  |  {layout["thickness_mm"]:g} mm'
    )
    title_y = page_height - title_size * 2.2
    stock_dimensions = f'{length:g} x {width:g} mm'
    available = page_width - 2 * text_left - pdf.stringWidth(stock_dimensions, "Helvetica", text_size) - mm * 4
    while pdf.stringWidth(title, "Helvetica", text_size) > available and len(title) > 4:
        title = title[:-5] + "..."
    pdf.drawString(text_left, title_y, title)
    pdf.drawRightString(page_width - text_left, title_y, stock_dimensions)

    pdf.setLineWidth(max(.35, text_size / 12))
    draw_stock_outline(pdf, layout, margin_x, margin_y, mm)
    kerf = layout.get("kerf_mm", 0)
    sheet_margin = layout.get("sheet_margin_mm", 0)
    for item in layout["parts"]:
        pdf.setStrokeColorRGB(0.04, 0.39, 0.49)
        pdf.setLineWidth(max(.25, text_size / 16))
        draw_part_outline(pdf, item, margin_x, margin_y, mm)
        draw_part_label(pdf, item, margin_x, margin_y, mm, text_size)

    placed = layout["placed_count"]
    _draw_parts_table(pdf, layout, parts, text_left, margin_y - row_height / 2,
                      min(page_width - 2 * text_left, text_size * 60), row_height, text_size)
    footer_y = stock_footer - 3.3 * text_size
    pdf.setFont("Helvetica", text_size)
    scrap = layout.get("scrap_percent", 100 - layout["utilization_percent"])
    pdf.drawString(text_left, footer_y + 2.8 * text_size, f"Parts on sheet: {placed}  |  Scrap rate: {scrap:.2f}%")
    pdf.drawString(text_left, footer_y + 1.6 * text_size, f'Material utilization: {layout["utilization_percent"]:.2f}%'
                   f'  |  Unused area: {layout["unused_area_mm2"]:,.2f} mm2')
    pdf.drawString(text_left, footer_y + .4 * text_size,
                   f'Clearance: {layout.get("part_clearance_mm", 0):g} mm  |  Kerf: {kerf:g} mm  |  Margin: {sheet_margin:g} mm')
    pdf.drawString(text_left, footer_y - .8 * text_size + 2, "Scale: 1:1 at actual print size")
    pdf.showPage()


def _draw_parts_table(pdf, layout, parts, left, top, width, row_height, text_size):
    widths = [width * fraction for fraction in (.18, .30, .17, .12, .23)]
    labels = ("Drawing view", "Part number", "Thickness (mm)", "Quantity", "Original size")
    padding = text_size * .4
    pdf.setFillColorRGB(.90, .94, .95)
    pdf.rect(left, top - row_height, width, row_height, stroke=0, fill=1)

    def draw_cells(values, y, font):
        x = left
        pdf.setFillColorRGB(.08, .16, .20)
        for value, column in zip(values, widths):
            if value:
                font_size = min(text_size, (column - 2 * padding) / pdf.stringWidth(value, font, 1))
                pdf.setFont(font, font_size)
                pdf.drawString(x + padding, y + (row_height - font_size) / 2, value)
            x += column

    draw_cells(labels, top - row_height, "Helvetica-Bold")
    for index, (part, quantity) in enumerate(parts):
        y = top - (index + 2) * row_height
        pdf.setLineWidth(max(.25, text_size / 28))
        pdf.setStrokeColorRGB(.80, .87, .89)
        pdf.line(left, y, left + width, y)
        pdf.setStrokeColorRGB(.04, .39, .49)
        draw_part_thumbnail(pdf, part, left + padding, y + padding,
                            widths[0] - 2 * padding, row_height - 2 * padding)
        part_length, part_width = part.get("original_length_mm"), part.get("original_width_mm")
        dimensions = f"{part_length:.2f} x {part_width:.2f} mm" if part_length and part_width else ""
        draw_cells(("", part["part_number"] or part["component_name"] or "Part", f'{layout["thickness_mm"]:g}',
                    str(quantity), dimensions), y, "Helvetica")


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
