"""Size, weight and cutting length of a placed part, shared by the web table, Excel and PDF reports."""
import re

from shapely import affinity
from shapely.geometry import Polygon
from shapely.ops import unary_union

# Plate density in kg/m3. Mild steel and Hardox are 7850; stainless and aluminium are matched by name.
STEEL_DENSITY = 7850.0
STAINLESS_DENSITY = 8000.0
ALUMINIUM_DENSITY = 2700.0


def density_kg_m3(material):
    name = re.sub(r"[\s_.-]+", "", str(material or "")).casefold()
    if "stainless" in name or re.fullmatch(r"(ss)?3[01]\d[lh]?", name):
        return STAINLESS_DENSITY
    if "alumin" in name or "alu" == name:
        return ALUMINIUM_DENSITY
    return STEEL_DENSITY


def _placed_shape(part):
    polygons = [Polygon(item["outer"], item.get("holes", [])) for item in part.get("geometry") or []]
    return unary_union(polygons) if polygons else None


def part_metrics(part, thickness_mm, material=None):
    """Return length, breadth (bounding box, mm), weight (kg, one piece) and cutting length (mm).

    Cutting length is the full perimeter of the part: the outer contour plus every hole.
    Weight uses the net plate area (holes removed) x thickness x density.
    New nesting runs store the values at placement time; older saved runs are rebuilt from the placed outline.
    """
    shape = None
    area = part.get("area_mm2")
    cut = part.get("cut_length_mm")
    length, breadth = part.get("size_length_mm"), part.get("size_width_mm")
    if area is None or cut is None or length is None or breadth is None:
        shape = _placed_shape(part)
        if shape is None or shape.is_empty:
            return None
        area = shape.area if area is None else area
        cut = shape.length if cut is None else cut
        if length is None or breadth is None:
            # Undo the placement rotation so the box is measured along the part's own axes.
            upright = affinity.rotate(shape, -(part.get("rotation") or 0), origin=(0, 0))
            left, bottom, right, top = upright.bounds
            length, breadth = right - left, top - bottom
    length, breadth = max(length, breadth), min(length, breadth)
    weight = area * thickness_mm * density_kg_m3(part.get("material") or material) / 1e9
    return {"length_mm": length, "breadth_mm": breadth, "weight_kg": weight, "cut_length_mm": cut}


def size_text(metrics):
    return f'{metrics["length_mm"]:.2f} x {metrics["breadth_mm"]:.2f}' if metrics else ""


def weight_text(metrics):
    return f'{metrics["weight_kg"]:.3f}' if metrics else ""


def cut_text(metrics):
    return f'{metrics["cut_length_mm"] / 1000:.3f}' if metrics else ""


def layouts_with_metrics(layouts):
    """Copies of the layouts whose parts carry a `metrics` entry for the browser table (stored data is untouched)."""
    return [{**layout, "parts": [{**part, "metrics": part_metrics(part, layout["thickness_mm"], layout.get("material"))}
                                 for part in layout["parts"]]} for layout in layouts]
