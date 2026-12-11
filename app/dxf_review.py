from math import isfinite

from shapely.errors import GEOSException
from shapely.geometry import Polygon

from app.job_metadata import SECTION_STOCK_FLAG
from app.nesting_exclusions import blocking_flags, drawing_exclusion


UNIT_FLAG = "DXF drawing units are missing or unsupported;"
REPAIRED_FLAG = "Tiny endpoint gaps were joined to recover the DXF outline;"
INFORMATIONAL_FLAGS = (UNIT_FLAG, "Duplicate geometry of ")


def accepts_automatic_review(drawing):
    if not can_set_dxf_defaults(drawing):
        return False
    geometry = drawing.geometry or []
    scale = drawing.scale_mm_per_unit
    if len(geometry) != 1 or scale is None or not isfinite(scale) or scale <= 0:
        return False
    if not (drawing.material and drawing.material.strip() and (drawing.quantity or 0) > 0
            and (drawing.thickness_mm or 0) > 0):
        return False
    for flag in blocking_flags(drawing.review_flags):
        if flag.startswith(INFORMATIONAL_FLAGS):
            continue
        if flag.startswith(REPAIRED_FLAG) and scale * 0.0001 <= 0.05:
            continue
        return False
    try:
        profile = geometry[0]
        shape = Polygon(profile["outer"], profile.get("holes", []))
        return shape.is_valid and shape.area > 0
    except (KeyError, ValueError, TypeError, GEOSException):
        return False


def can_set_dxf_defaults(drawing):
    return (drawing.extension == "dxf" and drawing.status in ("processed", "review") and bool(drawing.geometry)
            and SECTION_STOCK_FLAG not in (drawing.review_flags or [])
            and not drawing_exclusion(drawing.source_name, drawing.component_name, drawing.review_flags))
