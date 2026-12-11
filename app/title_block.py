"""Read scale and material from a drawing's title block, and check the scale.

PDF coordinates are points (1/72 inch). A drawing exported at true paper size with
``SCALE n:m`` in its title block has ``mm per point = 25.4 / 72 * m / n``. The scale is
only trusted when the page is a standard ISO sheet, and it is *confirmed* when the size
of the extracted outline matches dimensions printed on the drawing.
"""
import re

POINT_MM = 25.4 / 72
TITLE_BLOCK_TOP = 0.65          # title blocks sit in the lower part of the sheet
ISO_SHEETS_MM = {"A0": (841, 1189), "A1": (594, 841), "A2": (420, 594), "A3": (297, 420), "A4": (210, 297)}
RATIO = re.compile(r"^(\d+(?:[.,]\d+)?)\s*[:/]\s*(\d+(?:[.,]\d+)?)$")
NUMBER = re.compile(r"^\d+(?:[.,]\d+)?$")
NOT_A_MATERIAL = {"", "N/A", "NA", "N.A", "N.A.", "NONE", "NIL", "-", "--", "—", "TBA", "TBD", "?"}


def _label(text):
    return text.upper().strip(".:")


def _float(value):
    return float(value.replace(",", "."))


def iso_sheet(page_width, page_height, tolerance=0.02):
    """Name of the ISO sheet size the page matches, or None."""
    short, long = sorted((page_width, page_height))
    for name, (a, b) in ISO_SHEETS_MM.items():
        if abs(short - a / POINT_MM) <= a / POINT_MM * tolerance and abs(long - b / POINT_MM) <= b / POINT_MM * tolerance:
            return name
    return None


def title_scale_ratio(words, page_height):
    """(drawing, real) from the SCALE cell, e.g. ``1:2`` -> (1.0, 2.0); None if absent."""
    labels = [w for w in words if _label(w[4]) == "SCALE" and w[1] > page_height * TITLE_BLOCK_TOP]
    for label in sorted(labels, key=lambda w: (w[1], w[0])):
        centre = (label[0] + label[2]) / 2
        candidates = []
        for word in words:
            match = RATIO.match(word[4])
            if not match:
                continue
            below = label[3] - 1 <= word[1] <= label[3] + 30 and abs((word[0] + word[2]) / 2 - centre) < 40
            beside = abs(word[1] - label[1]) < 4 and label[2] - 2 <= word[0] <= label[2] + 60
            if below or beside:
                candidates.append((abs(word[1] - label[3]) + abs((word[0] + word[2]) / 2 - centre) * 0.2, match))
        if candidates:
            match = min(candidates, key=lambda item: item[0])[1]
            drawing, real = _float(match.group(1)), _float(match.group(2))
            if drawing > 0 and real > 0:
                return drawing, real
    return None


def title_material(words, page_height):
    """Material grade written in the MATERIAL cell, or None when blank or 'N/A'."""
    row_labels = [w for w in words if _label(w[4]) == "MATERIAL" and w[1] > page_height * TITLE_BLOCK_TOP]
    for label in sorted(row_labels, key=lambda w: (w[0], w[1])):
        neighbours = [w for w in words if abs(w[1] - label[1]) < 3 and label[2] - 1 <= w[0] <= label[2] + 6]
        if any(_label(w[4]) == "SPECIFICATION" for w in neighbours):
            continue  # this is the "MATERIAL SPECIFICATION" cell
        right = min(
            [w[0] for w in words if abs(w[1] - label[1]) < 3 and w[0] > label[2] + 20 and _label(w[4]) in ("MATERIAL", "WELDING", "FINISH")],
            default=1e9,
        )
        cell = [w for w in words
                if label[3] - 1 <= w[1] <= label[3] + 6 and label[0] - 3 <= (w[0] + w[2]) / 2 < right]
        text = " ".join(w[4] for w in sorted(cell, key=lambda w: (round(w[1]), w[0]))).strip()
        if text.upper() not in NOT_A_MATERIAL:
            return text[:255]
    return None


def scale_from_title_block(words, page_width, page_height):
    """mm per PDF point from the title block, or None when it cannot be trusted."""
    ratio = title_scale_ratio(words, page_height)
    if not ratio or not iso_sheet(page_width, page_height):
        return None
    drawing, real = ratio
    return POINT_MM * real / drawing, ratio


def confirm_scale(words, page_width, page_height, segment_lengths, mm_per_point, needed=2):
    """True when printed dimensions match the lengths of lines actually drawn at this scale.

    A drawing exported at the wrong size (fit to page, cropped) fails this check, because its
    dimension lines are no longer as long as the numbers beside them say.
    """
    from bisect import bisect_left

    lengths = sorted(segment_lengths)
    if not lengths:
        return False
    matched = set()
    for word in words:
        in_title_block = word[1] > page_height * 0.78 and word[2] > page_width * 0.45
        if in_title_block or not NUMBER.match(word[4]):
            continue
        value = _float(word[4])
        if value < 10:
            continue  # small numbers match unrelated lines too easily
        target = value / mm_per_point
        index = bisect_left(lengths, target * 0.985)
        if index < len(lengths) and lengths[index] <= target * 1.015:
            matched.add(value)
    return len(matched) >= needed
