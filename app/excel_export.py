from io import BytesIO

import pymupdf
import xlsxwriter
from reportlab.pdfgen import canvas

from app.part_metrics import part_metrics, size_text
from app.report_geometry import draw_part_label, draw_part_outline, draw_part_thumbnail, draw_stock_outline, parts_on_sheet


def _diagram_png(width, height, draw):
    document = BytesIO()
    pdf = canvas.Canvas(document, pagesize=(width, height))
    draw(pdf)
    pdf.showPage()
    pdf.save()
    with pymupdf.open(stream=document.getvalue(), filetype="pdf") as source:
        image = source[0].get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
        return BytesIO(image.tobytes("png")), width / image.width, height / image.height


def _sheet_diagram(layout):
    length, width = layout["sheet_length_mm"], layout["sheet_width_mm"]
    padding = 10
    scale = min(744 / length, 360 / width)

    def draw(pdf):
        pdf.setLineWidth(.9)
        draw_stock_outline(pdf, layout, padding, padding, scale)
        pdf.setStrokeColorRGB(.04, .39, .49)
        pdf.setLineWidth(.8)
        for part in layout["parts"]:
            draw_part_outline(pdf, part, padding, padding, scale)
            draw_part_label(pdf, part, padding, padding, scale, 10)

    height = width * scale + 2 * padding
    return height, _diagram_png(length * scale + 2 * padding, height, draw)


def _profile_image(part):
    def draw(pdf):
        pdf.setStrokeColorRGB(.04, .39, .49)
        pdf.setLineWidth(.9)
        draw_part_thumbnail(pdf, part, 5, 5, 116, 42)

    return _diagram_png(126, 52, draw)


def _insert_image(sheet, row, column, name, diagram, offset=0):
    image, x_scale, y_scale = diagram
    sheet.insert_image(row, column, name, {
        "image_data": image, "x_scale": x_scale, "y_scale": y_scale, "x_offset": offset,
        "object_position": 1, "description": name,
    })


def generate_nesting_excel(layouts):
    if not layouts:
        raise ValueError("There are no validated sheets to export.")
    output = BytesIO()
    options = {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    with xlsxwriter.Workbook(output, options) as book:
        body = {"font_name": "Helvetica Neue", "font_size": 10, "valign": "vcenter", "font_color": "#142F3A"}
        title = book.add_format({**body, "font_size": 14, "bold": True, "bottom": 1, "bottom_color": "#9EB2B9"})
        detail = book.add_format({**body, "font_color": "#48616C"})
        header = book.add_format({**body, "bold": True, "bg_color": "#E7EFF1"})
        header_center = book.add_format({**body, "bold": True, "bg_color": "#E7EFF1", "align": "center"})
        thickness_format = book.add_format({**body, "align": "center", "bottom": 1, "bottom_color": "#E1E9EC"})
        text = book.add_format({**body, "text_wrap": True, "bottom": 1, "bottom_color": "#E1E9EC"})
        number = book.add_format({**body, "bottom": 1, "bottom_color": "#E1E9EC"})
        quantity_format = book.add_format({**body, "num_format": "0", "align": "center", "bottom": 1, "bottom_color": "#E1E9EC"})
        weight_format = book.add_format({**body, "num_format": "0.000", "align": "center", "bottom": 1, "bottom_color": "#E1E9EC"})
        cut_format = book.add_format({**body, "num_format": "0.000", "align": "center", "bottom": 1, "bottom_color": "#E1E9EC"})
        size_format = book.add_format({**body, "align": "center", "bottom": 1, "bottom_color": "#E1E9EC"})
        percent = book.add_format({**body, "num_format": "0.00%"})
        for layout in layouts:
            thickness = layout["thickness_mm"]
            name = f'{layout["sheet_number"]:02d} - {thickness:g} mm'
            sheet = book.add_worksheet(name)
            sheet.hide_gridlines(2)
            sheet.set_column("A:A", 2)
            for column, pixels in enumerate((144, 324, 144, 150, 168, 130, 150), start=1):
                sheet.set_column_pixels(column, column, pixels)
            sheet.set_row(1, 21)
            sheet.merge_range("B2:H2", f'Nesting sheet {layout["sheet_number"]} · {thickness:g} mm', title)
            sheet.write("B3", name, detail)
            sheet.merge_range("B4:H4", f'{layout["material"]} · '
                              f'{layout["sheet_length_mm"]:g} × {layout["sheet_width_mm"]:g} mm stock', detail)
            sheet.write("B5", "Utilization", detail)
            sheet.write_number("C5", layout["utilization_percent"] / 100, percent)
            sheet.write("D5", "Unused stock", detail)
            sheet.write_number("E5", layout.get("scrap_percent", 100 - layout["utilization_percent"]) / 100, percent)
            diagram_height, diagram = _sheet_diagram(layout)
            sheet.set_row_pixels(5, int(diagram_height) + 8)
            _insert_image(sheet, 5, 1, "Nesting drawing", diagram)
            sheet.write_row(7, 1, ("Drawing view", "Part number"), header)
            sheet.write_row(7, 3, ("Thickness (mm)", "Size L x B (mm)", "Quantity on sheet",
                                   "Weight per part (kg)", "Cutting length (m)"), header_center)
            parts = parts_on_sheet(layout)
            for row, (part, quantity) in enumerate(parts, start=8):
                label = part["part_number"] or part["component_name"] or "Part"
                sheet.set_row_pixels(row, 57)
                sheet.write_blank(row, 1, None, text)
                _insert_image(sheet, row, 1, f"Outline of {label}", _profile_image(part), 6)
                sheet.write_string(row, 2, label, text)
                sheet.write_number(row, 3, thickness, thickness_format)
                sheet.write_number(row, 5, quantity, quantity_format)
                metrics = part_metrics(part, thickness, layout["material"])
                sheet.write_string(row, 4, size_text(metrics), size_format)
                if metrics:
                    sheet.write_number(row, 6, metrics["weight_kg"], weight_format)
                    sheet.write_number(row, 7, metrics["cut_length_mm"] / 1000, cut_format)
                else:
                    sheet.write_blank(row, 6, None, size_format)
                    sheet.write_blank(row, 7, None, size_format)
            if parts:
                sheet.autofilter(7, 1, 7 + len(parts), 7)
            sheet.set_landscape()
            sheet.fit_to_pages(1, 0)
            sheet.print_area(1, 1, 7 + len(parts), 7)
    output.seek(0)
    return output
