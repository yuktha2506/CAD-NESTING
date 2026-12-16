from io import BytesIO

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from app.part_metrics import cut_text, part_metrics, size_text, weight_text
from app.report_geometry import draw_part_label, draw_part_outline, draw_part_thumbnail, draw_stock_outline, parts_on_sheet


def _draw_actual_size_sheet(pdf, layout, total_sheets, summary=None):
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

    _draw_diagram(pdf, layout, margin_x, margin_y, mm, text_size)
    kerf = layout.get("kerf_mm", 0)
    sheet_margin = layout.get("sheet_margin_mm", 0)

    placed = layout["placed_count"]
    _draw_parts_table(pdf, layout, parts, text_left, margin_y - row_height / 2,
                      min(page_width - 2 * text_left, text_size * 80), row_height, text_size)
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


def _draw_diagram(pdf, layout, x, y, scale, label_size):
    pdf.setLineWidth(max(.5, label_size / 12))
    draw_stock_outline(pdf, layout, x, y, scale)
    pdf.setStrokeColorRGB(.04, .39, .49)
    pdf.setLineWidth(max(.45, label_size / 16))
    for part in layout["parts"]:
        draw_part_outline(pdf, part, x, y, scale)
        draw_part_label(pdf, part, x, y, scale, label_size)


def _job_totals(summary):
    """One line with the job-level results: sheets, components, material utilization and wastage."""
    if not summary or not summary.get("sheet_count"):
        return ""
    utilization = summary.get("utilization_percent", 0)
    wastage = summary.get("scrap_percent", 100 - utilization)
    return (f'Job totals: {summary["sheet_count"]} sheets  |  {summary["placed_count"]} components  |  '
            f'{utilization:.2f}% material utilization  |  {wastage:.2f}% wastage')


def _draw_report_heading(pdf, layout, total_sheets, left, top, width, continued, totals=""):
    pdf.setFillColorRGB(.08, .16, .20)
    pdf.setFont("Helvetica-Bold", 17)
    heading = "CAD Nesting Report" if not continued else "CAD Nesting Report - Parts continued"
    pdf.drawString(left, top, heading)
    material = f'Sheet {layout["sheet_number"]} of {total_sheets}  |  '
    material += f'{layout["thickness_mm"]:g} mm  |  {layout["material"]}'
    pdf.setFont("Helvetica", min(10, width / pdf.stringWidth(material, "Helvetica", 1)))
    pdf.drawString(left, top - 20, material)
    pdf.setFont("Helvetica", 10)
    stock = f'{layout["sheet_length_mm"]:g} x {layout["sheet_width_mm"]:g} mm stock'
    utilization = f'{layout["utilization_percent"]:.2f}% utilized'
    scrap = layout.get("scrap_percent", 100 - layout["utilization_percent"])
    details = f'{stock}  |  {layout["placed_count"]} parts  |  {utilization}  |  {scrap:.2f}% scrap'
    pdf.drawString(left, top - 36, details)
    if totals:
        pdf.setFont("Helvetica-Bold", min(9, width / pdf.stringWidth(totals, "Helvetica-Bold", 1)))
        pdf.drawString(left, top - 49, totals)


def _draw_compact_sheet(pdf, layout, total_sheets, summary=None):
    page_width, page_height = A4
    left = 15 * mm
    content_width = page_width - 2 * left
    heading_top = page_height - left - 12
    length, width = layout["sheet_length_mm"], layout["sheet_width_mm"]
    diagram_top = heading_top - 58
    diagram_height = 72 * mm
    scale = min((content_width - 12) / length, diagram_height / width)
    ratio = f"1:{mm / scale:.2f}" if scale <= mm else f"{scale / mm:.2f}:1"
    diagram_x = (page_width - length * scale) / 2
    diagram_y = diagram_top - (diagram_height + width * scale) / 2
    parts = parts_on_sheet(layout)
    row_height = 25
    offset = 0
    while True:
        pdf.setPageSize(A4)
        _draw_report_heading(pdf, layout, total_sheets, left, heading_top, content_width, offset > 0,
                             _job_totals(summary))
        if offset == 0:
            _draw_diagram(pdf, layout, diagram_x, diagram_y, scale, 8)
            note_y = diagram_top - diagram_height - 14
            pdf.setFillColorRGB(.28, .38, .42)
            pdf.setFont("Helvetica", 9)
            pdf.drawCentredString(page_width / 2, note_y, f"Diagram scale {ratio} at actual print size")
            table_top = note_y - 16
        else:
            table_top = heading_top - 56
        capacity = int((table_top - left - 14) // row_height) - 1
        _draw_parts_table(pdf, layout, parts[offset:offset + capacity], left, table_top, content_width, row_height, 11)
        offset += capacity
        pdf.setFillColorRGB(.28, .38, .42)
        pdf.setFont("Helvetica", 8)
        pdf.drawString(left, left - 12, f'Clearance {layout.get("part_clearance_mm", 0):g} mm  |  '
                       f'Kerf {layout.get("kerf_mm", 0):g} mm  |  Margin {layout.get("sheet_margin_mm", 0):g} mm')
        pdf.drawString(left, left - 24, "Weight is per part (net plate area x thickness x density). "
                       "Cutting length is the full perimeter, including holes.")
        pdf.drawString(left, left, f'Sheet {layout["sheet_number"]}  |  '
                       f'{layout["unused_area_mm2"]:,.2f} mm2 unused')
        if offset < len(parts):
            pdf.drawRightString(page_width - left, left, "Parts table continues on next page")
        pdf.showPage()
        if offset >= len(parts):
            break


def _draw_parts_table(pdf, layout, parts, left, top, width, row_height, text_size):
    widths = [width * fraction for fraction in (.11, .19, .12, .19, .09, .11, .19)]
    labels = ("Drawing view", "Part number", "Thickness (mm)", "Size L x B", "Quantity", "Weight (kg)",
              "Cutting length (m)")
    padding = text_size * .4
    pdf.setFillColorRGB(.90, .94, .95)
    pdf.rect(left, top - row_height, width, row_height, stroke=0, fill=1)

    header_size = min(text_size, *((column - 2 * padding) / pdf.stringWidth(label, "Helvetica-Bold", 1)
                                   for label, column in zip(labels, widths)))

    def draw_cells(values, y, font, fixed_size=None):
        x = left
        column_number = 0
        pdf.setFillColorRGB(.08, .16, .20)
        for value, column in zip(values, widths):
            if value:
                font_size = fixed_size or min(text_size, (column - 2 * padding) / pdf.stringWidth(value, font, 1))
                pdf.setFont(font, font_size)
                baseline = y + (row_height - font_size) / 2
                if column_number >= 2:  # thickness onward are centred in their columns
                    pdf.drawCentredString(x + column / 2, baseline, value)
                else:
                    pdf.drawString(x + padding, baseline, value)
            x += column
            column_number += 1

    draw_cells(labels, top - row_height, "Helvetica-Bold", header_size)
    for index, (part, quantity) in enumerate(parts):
        y = top - (index + 2) * row_height
        pdf.setLineWidth(max(.25, text_size / 28))
        pdf.setStrokeColorRGB(.80, .87, .89)
        pdf.line(left, y, left + width, y)
        pdf.setStrokeColorRGB(.04, .39, .49)
        draw_part_thumbnail(pdf, part, left + padding, y + padding,
                            widths[0] - 2 * padding, row_height - 2 * padding)
        metrics = part_metrics(part, layout["thickness_mm"], layout["material"])
        draw_cells(("", part["part_number"] or part["component_name"] or "Part", f'{layout["thickness_mm"]:g}',
                    (size_text(metrics) + " mm") if metrics else "", str(quantity), weight_text(metrics), cut_text(metrics)), y, "Helvetica")


def generate_nesting_pdf(layouts, summary, sheet_number=None, *, actual_size=False):
    if not layouts:
        raise ValueError("There are no validated sheets to export.")
    selected = layouts
    if sheet_number is not None:
        selected = [layout for layout in layouts if layout["sheet_number"] == sheet_number]
        if not selected:
            raise ValueError(f"Sheet {sheet_number} does not exist in this nesting run.")
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pageCompression=1)
    pdf.setTitle("CAD Nesting Report")
    draw_sheet = _draw_actual_size_sheet if actual_size else _draw_compact_sheet
    for layout in selected:
        draw_sheet(pdf, layout, len(layouts), summary)
    pdf.save()
    buffer.seek(0)
    return buffer
