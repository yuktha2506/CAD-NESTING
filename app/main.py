import logging
import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime
import mimetypes
from pathlib import Path, PurePosixPath
import shutil
import stat
from time import monotonic
from urllib.parse import quote
from uuid import uuid4
import zipfile

from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from shapely import affinity
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.config import MAX_NESTING_INSTANCES, MAX_UPLOAD_BYTES, NESTING_TIMEOUT_SECONDS, SQUARE_REFINE_SECONDS, STORAGE_DIR
from app.db import Base, engine, get_db, lock_storage
from app.dxf_review import accepts_automatic_review, can_set_dxf_defaults
from app.job_metadata import (
    ASSEMBLY_REFERENCE_FLAG, LEGACY_THICKNESS_SOURCE, SECTION_STOCK_FLAG, THICKNESS_SOURCE, drawing_folder, drawing_identity,
)
from app.models import Drawing, Job, NestingRun
from app.nesting import (
    NestingError, PackingTimeout, _serialize_shape, _shape_from_record, manufacturing_offsets,
    nest_parts, normalize_rotations, refine_square_blocks, validate_layout,
)
from app.nesting_exclusions import MANUAL_REASON, blocking_flags, drawing_exclusion
from app.job_metadata import _stock_sizes, load_bom, profile_key
from app.part_series import BOM_QUANTITY_FLAG, bom_key, resolve_bom, series_exclusions
from app.pdf_export import generate_nesting_pdf
from app.excel_export import generate_nesting_excel
from app.processing import (
    ACTIVE_JOB_STATUSES, process_job, recover_interrupted_jobs, retry_failed_drawings, retryable_drawings, run_local_job,
)

logging.basicConfig(level=logging.INFO)
STATIC_DIR = Path(__file__).parent / "static"
LAYOUT_VERSION = 6
STANDARD_WIDTHS_MM = (1500, 1800, 2000, 2500)
DEFAULT_LENGTH_MM = 6300


@asynccontextmanager
async def lifespan(app: FastAPI):
    with lock_storage():
        Base.metadata.create_all(bind=engine)
        recover_interrupted_jobs()
        yield


app = FastAPI(title="CAD Nesting Studio", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class DrawingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    part_number: str | None = Field(default=None, max_length=255)
    component_name: str | None = Field(default=None, max_length=255)
    length_mm: float | None = Field(default=None, gt=0)
    width_mm: float | None = Field(default=None, gt=0)
    thickness_mm: float | None = Field(default=None, gt=0)
    quantity: int | None = Field(default=None, ge=1)
    material: str | None = Field(default=None, max_length=255)
    scale_mm_per_unit: float | None = Field(default=None, gt=0)
    review_confirmed: bool | None = None
    exclude_from_nesting: bool | None = None


class StockSize(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sheet_length_mm: float = Field(gt=0, le=100000, allow_inf_nan=False)
    sheet_width_mm: float = Field(gt=0, le=100000, allow_inf_nan=False)


class NestingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sheet_length_mm: float = Field(default=DEFAULT_LENGTH_MM, gt=0, le=100000, allow_inf_nan=False)
    # An omitted width selects standard stock independently for each thickness.
    sheet_width_mm: float | None = Field(default=None, gt=0, le=100000, allow_inf_nan=False)
    thickness_mm: float | None = Field(default=None, gt=0, le=1000)
    material: str | None = Field(default=None, min_length=1, max_length=255)
    spacing_mm: float = Field(default=5, ge=0, le=1000)
    kerf_mm: float = Field(default=0, ge=0, le=100, allow_inf_nan=False)
    sheet_margin_mm: float = Field(default=0, ge=0, le=10000, allow_inf_nan=False)
    rotations: list[float] = Field(default_factory=lambda: [0, 90, 180, 270], min_length=1, max_length=36)
    free_rotation: bool = True
    compact_blocks: bool = True
    rotation_step_deg: float = Field(default=5, ge=1, le=90, allow_inf_nan=False)
    alternative_stock_sizes: list[StockSize] = Field(default_factory=list, max_length=4)
    all_groups: bool = False
    # Restrict nesting to the selected BOM, with a number series fallback.
    series_only: bool = True
    # Leave blank to detect the main part number from the assembly drawing or ZIP folder name.
    main_part_number: str | None = Field(default=None, max_length=255)
    planning_preview: bool = False
    preview_dxf_scale: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def require_selected_group(self):
        self.rotations = normalize_rotations(self.rotations)
        _, margin = manufacturing_offsets(self.spacing_mm, self.kerf_mm, self.sheet_margin_mm)
        if self.sheet_width_mm is None and self.alternative_stock_sizes:
            raise ValueError("Select a fixed width to use custom alternative stock sizes.")
        width = self.sheet_width_mm or STANDARD_WIDTHS_MM[-1]
        if min(self.sheet_length_mm, width) <= 2 * margin or any(
                min(option.sheet_length_mm, option.sheet_width_mm) <= 2 * margin
                for option in self.alternative_stock_sizes):
            raise ValueError("Margins and kerf must leave usable area on each configured stock size.")
        if self.planning_preview:
            if self.preview_dxf_scale is None:
                raise ValueError("Enter the scale to assume for unitless DXFs in the planning preview.")
            self.all_groups = True
            return self
        if not self.all_groups and (self.material is None or self.thickness_mm is None):
            raise ValueError("Select a material and thickness, or enable automatic grouping.")
        self.main_part_number = (self.main_part_number or "").strip() or None
        if self.material is not None:
            self.material = self.material.strip()
            if not self.material:
                raise ValueError("Material cannot be blank.")
        return self


class MovePartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sheet_number: int = Field(ge=1)
    instance_id: str = Field(min_length=1)
    x_mm: float = Field(ge=0)
    y_mm: float = Field(ge=0)


class DxfScaleUpdate(BaseModel):
    scale_mm_per_unit: float = Field(gt=0, allow_inf_nan=False)


class BulkFill(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material: str | None = Field(default=None, min_length=1, max_length=255)
    thickness_mm: float | None = Field(default=None, gt=0, le=1000, allow_inf_nan=False)
    quantity: int | None = Field(default=None, ge=1, le=100000)
    pdf_scale_mm_per_unit: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    dxf_scale_mm_per_unit: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    confirm_reviewed: bool = False

    @model_validator(mode="after")
    def needs_something(self):
        if not self.confirm_reviewed and all(
            value is None for value in (
                self.material, self.thickness_mm, self.quantity, self.pdf_scale_mm_per_unit, self.dxf_scale_mm_per_unit,
            )
        ):
            raise ValueError("Enter at least one value to fill, or choose to mark drawings as reviewed.")
        return self


def _drawing_json(item):
    automatic = accepts_automatic_review(item)
    return {
        "id": item.id,
        "source_name": item.source_name,
        "extension": item.extension,
        "status": item.status,
        "part_number": item.part_number,
        "component_name": item.component_name,
        "length_mm": item.length_mm,
        "width_mm": item.width_mm,
        "thickness_mm": item.thickness_mm,
        "quantity": item.quantity,
        "material": item.material,
        "units": item.units,
        "scale_mm_per_unit": item.scale_mm_per_unit,
        "review_flags": item.review_flags or [],
        "review_confirmed": item.review_confirmed,
        "automatic_review": automatic,
        "requires_review": bool(blocking_flags(item.review_flags)) and not (item.review_confirmed or automatic),
        "has_closed_geometry": bool(item.geometry),
        "section_stock": SECTION_STOCK_FLAG in (item.review_flags or []),
        "exclude_from_nesting": MANUAL_REASON in (item.review_flags or []),
        "nesting_exclusion": drawing_exclusion(item.source_name, item.component_name, item.review_flags),
        "preview_available": bool(item.preview_svg),
        "extraction_error": item.extraction_error,
        "duplicate_of": item.duplicate_of,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def _job_json(job):
    completed = job.processed_files + job.failed_files + job.unsupported_files
    return {
        "id": job.id,
        "name": job.name,
        "status": job.status,
        "total_files": job.total_files,
        "processed_files": job.processed_files,
        "failed_files": job.failed_files,
        "unsupported_files": job.unsupported_files,
        "pending_files": job.pending_files,
        "completed_files": completed,
        "progress_percent": round(completed / job.total_files * 100, 1) if job.total_files else 0,
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


def _get_job_or_404(db, job_id):
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job


def _get_run_or_404(db, job_id, run_id):
    run = db.query(NestingRun).filter(NestingRun.job_id == job_id, NestingRun.id == run_id).first()
    if not run:
        raise HTTPException(status_code=404, detail="Nesting run not found.")
    if run.status != "complete":
        raise HTTPException(status_code=409, detail="This nesting run is stale; generate a new layout before previewing or downloading.")
    return run


def _revision_key(revision):
    """Sortable key: numbers compare as numbers (2 < 10), letters alphabetically; no revision is lowest."""
    if revision is None:
        return (0, 0, "")
    text = str(revision).strip().upper()
    return (1, int(text), "") if text.isdigit() else (2, 0, text.rjust(8))


def _superseded_revisions(items):
    """Keep only the latest revision of each drawing, comparing files of the same type (DXF with DXF, PDF with PDF).

    Revisions of one component are recognised by the same file name apart from ``REV-<n>``; the folder is
    ignored so revisions stored in different folders are still matched.
    """
    latest = {}
    for record in items:
        name, revision = drawing_identity(record["source_name"])
        key = (name, record.get("extension"))
        if key not in latest or _revision_key(revision) > _revision_key(latest[key][0]):
            latest[key] = (revision, record["source_name"])
    superseded = {}
    for record in items:
        name, revision = drawing_identity(record["source_name"])
        newest, newest_name = latest[(name, record.get("extension"))]
        if _revision_key(revision) < _revision_key(newest):
            superseded[record["id"]] = {
                "drawing_id": record["id"],
                "name": record.get("part_number") or record["source_name"],
                "reason": f"Superseded by the latest revision {newest} ({PurePosixPath(newest_name.replace(chr(92), '/')).name}).",
            }
    return superseded


DEFAULT_GRADE = "E250"
SPECIAL_MATERIAL_KEYWORDS = ("hardox", "hardon", "stainless")


def _special_material_key(material):
    """Normalized material name for Hardox, Hardon and stainless steel; None for every other material."""
    text = " ".join(str(material or "").split()).casefold()
    if any(word in text for word in SPECIAL_MATERIAL_KEYWORDS):
        return text
    return None


def _nest_with_square_blocks(records, config):
    """Nest ``records``, then use any time left in the budget to pack loose sheets into near-square blocks."""
    deadline = config.get("_deadline", monotonic() + NESTING_TIMEOUT_SECONDS)
    result = _nest_for_stock_options(records, {**config, "_deadline": deadline})
    if not config.get("compact_blocks") or not result[0] or SQUARE_REFINE_SECONDS <= 0:
        return result
    try:
        refined = refine_square_blocks(result, records, config, SQUARE_REFINE_SECONDS)
    except Exception:  # noqa: BLE001 - refinement is an optional improvement and must never lose the layout
        logger.warning("Near-square block refinement was skipped.", exc_info=True)
        return result
    if any(new is not old for new, old in zip(refined[0], result[0])):
        # A tighter block may fit a smaller stock size than the one first chosen.
        _use_smaller_stock(refined, _stock_size_options(config), config)
    return refined


def _stock_size_options(config):
    if config.get("sheet_width_mm") is None:
        _, margin = manufacturing_offsets(config.get("spacing_mm", 5), config.get("kerf_mm", 0),
                                          config.get("sheet_margin_mm", 0))
        return [(config.get("sheet_length_mm", DEFAULT_LENGTH_MM), w) for w in STANDARD_WIDTHS_MM if w > 2 * margin]
    sizes = [(config["sheet_length_mm"], config["sheet_width_mm"])]
    for option in config.get("alternative_stock_sizes", []):
        size = (option["sheet_length_mm"], option["sheet_width_mm"])
        if size not in sizes:
            sizes.append(size)
    return sizes


def _nest_group_task(records, config):
    """Nest one thickness group with its own time budget (runs in this or a worker process)."""
    return _nest_with_square_blocks(records, {**config, "_deadline": monotonic() + NESTING_TIMEOUT_SECONDS})


def _nest_groups(configs, record_groups):
    """Nest every thickness group, in parallel worker processes when several CPU cores are available."""
    workers = min(len(configs), os.cpu_count() or 1, 4)
    if workers > 1:
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                return list(pool.map(_nest_group_task, record_groups, configs))
        except PackingTimeout:
            raise
        except Exception:  # noqa: BLE001 - fall back to one process if workers cannot start or pickle data
            logger.warning("Parallel nesting was unavailable; nesting groups one after another.", exc_info=True)
    return [_nest_group_task(records, config) for records, config in zip(record_groups, configs)]


def _nest_by_material_group(records, config):
    config = {**config, "_deadline": monotonic() + NESTING_TIMEOUT_SECONDS}
    if sum(record.get("quantity") or 0 for record in records if record.get("geometry")) > MAX_NESTING_INSTANCES:
        raise NestingError(f"This job exceeds the configured limit of {MAX_NESTING_INSTANCES} component instances.")
    if not config["all_groups"]:
        return _nest_with_square_blocks(records, config)
    groups = {}
    excluded = []
    for record in records:
        if record.get("status") == "unsupported":
            excluded.append({
                "drawing_id": record["id"],
                "name": record.get("part_number") or record.get("source_name"),
                "reason": "Unsupported file type; no component geometry was extracted.",
            })
            continue
        if record.get("status") == "failed":
            excluded.append({
                "drawing_id": record["id"],
                "name": record.get("part_number") or record.get("source_name"),
                "reason": record.get("extraction_error") or "Drawing extraction failed.",
            })
            continue
        material = record.get("material")
        thickness = record.get("thickness_mm")
        if not record.get("geometry"):
            excluded.append({
                "drawing_id": record["id"],
                "name": record.get("part_number") or record.get("source_name"),
                "reason": "No usable closed geometry was extracted.",
            })
            continue
        missing = [
            label for value, label in (
                (material, "material"), (thickness, "thickness"), (record.get("quantity"), "quantity"),
                (record.get("scale_mm_per_unit"), "scale"),
            ) if value is None or value == ""
        ]
        if missing:
            excluded.append({
                "drawing_id": record["id"],
                "name": record.get("part_number") or record.get("source_name"),
                "reason": f"Missing {', '.join(missing)}.",
            })
            continue
        # One group per thickness, so same-thickness parts share sheets and fill each other's gaps.
        # Hardox, Hardon and stainless steel are the exception: each such material is nested on its own
        # sheets, separately for every thickness.
        key = (float(thickness), _special_material_key(material) or "")
        groups.setdefault(key, (None, float(thickness), []))[2].append(record)

    layouts = []
    total_area = 0.0
    component_area = 0.0
    ordered = [groups[key] for key in sorted(groups)]
    group_configs = [{**config, "material": material, "thickness_mm": thickness, "all_groups": False}
                     for material, thickness, _ in ordered]
    results = _nest_groups(group_configs, [group[2] for group in ordered])
    for group_layouts, group_excluded, group_summary in results:
        for layout in group_layouts:
            layout["sheet_number"] = len(layouts) + 1
            layouts.append(layout)
        excluded.extend(group_excluded)
        total_area += group_summary["total_area_mm2"]
        component_area += group_summary["component_area_mm2"]
    summary = {
        "sheet_count": len(layouts),
        "placed_count": sum(layout["placed_count"] for layout in layouts),
        "excluded_count": len(excluded),
        "total_area_mm2": round(total_area, 2),
        "component_area_mm2": round(component_area, 2),
        "unused_area_mm2": round(total_area - component_area, 2),
        "utilization_percent": round(component_area / total_area * 100, 2) if total_area else 0,
        "scrap_percent": round((1 - component_area / total_area) * 100, 2) if total_area else 0,
    }
    return layouts, excluded, summary


def _nest_auto_width(records, config):
    """Keep thickness groups together, then minimize the total stock width."""
    length = config.get("sheet_length_mm", DEFAULT_LENGTH_MM)
    _, margin = manufacturing_offsets(config.get("spacing_mm", 5), config.get("kerf_mm", 0),
                                      config.get("sheet_margin_mm", 0))
    sizes = [(length, w) for w in STANDARD_WIDTHS_MM if w > 2 * margin]
    deadline = config.get("_deadline", monotonic() + NESTING_TIMEOUT_SECONDS)

    # Start with the widest stock so a failed narrow trial cannot drop oversize
    # components. Most groups can be trimmed to their final width immediately.
    def pack(width, until):
        result = nest_parts(records, {**config, "sheet_length_mm": length,
                                     "sheet_width_mm": width, "_deadline": until, "_stock_sizes": sizes})
        _use_smaller_stock(result, sizes, config)
        return result

    def score(result):
        layouts, _, summary = result
        return -summary["placed_count"], len(layouts), summary["total_area_mm2"]

    best = pack(sizes[-1][1], deadline)
    if not best[0]:
        return best
    # A different packing may fit a narrower width even when trimming cannot.
    # Share the group's remaining search time between the feasible alternatives.
    for index, (_, width) in enumerate(sizes[:-1]):
        layouts, _, summary = best
        if len(layouts) == 1 and layouts[0]["sheet_width_mm"] <= width:
            break
        if summary["component_area_mm2"] > len(layouts) * (length - 2 * margin) * (width - 2 * margin) + .01:
            continue
        now = monotonic()
        if now >= deadline:
            break
        try:
            candidate = pack(width, now + (deadline - now) / (len(sizes) - index - 1))
        except PackingTimeout:
            continue
        if score(candidate) < score(best):
            best = candidate
    return best


def _nest_for_stock_options(records, config):
    if config.get("sheet_width_mm") is None:
        return _nest_auto_width(records, config)
    primary = (config["sheet_length_mm"], config["sheet_width_mm"])
    sizes = [primary]
    for option in config.get("alternative_stock_sizes", []):
        size = (option["sheet_length_mm"], option["sheet_width_mm"])
        if size not in sizes:
            sizes.append(size)
    if len(sizes) == 1:
        return nest_parts(records, config)

    best = None
    candidates = []
    for length, width in sizes:
        try:
            candidate = nest_parts(records, {**config, "sheet_length_mm": length, "sheet_width_mm": width,
                                             "_deadline": monotonic() + NESTING_TIMEOUT_SECONDS, "_stock_sizes": sizes})
        except PackingTimeout:
            if best is None or not best[1][0]:
                raise
            break
        _use_smaller_stock(candidate, sizes, config)
        candidates.append(candidate)
        layouts, _, summary = candidate
        score = (-summary["placed_count"], summary["total_area_mm2"], len(layouts))
        if best is None or score < best[0]:
            best = score, candidate
    layouts, excluded, summary = best[1]
    missing = {item["drawing_id"] for item in excluded}
    for other_layouts, _, _ in candidates:
        if not missing:
            break
        placed_elsewhere = set()
        for layout in other_layouts:
            parts = [part for part in layout["parts"] if part["drawing_id"] in missing]
            if parts:
                placed_elsewhere.update(part["drawing_id"] for part in parts)
                layouts.append({**layout, "sheet_number": len(layouts) + 1, "parts": parts, "placed_count": len(parts),
                                "component_area_mm2": sum(part["area_mm2"] for part in parts)})
        missing.difference_update(placed_elsewhere)
    excluded = [item for item in excluded if item["drawing_id"] in missing]
    summary.update(sheet_count=len(layouts), placed_count=sum(sheet["placed_count"] for sheet in layouts),
                   excluded_count=len(excluded), component_area_mm2=round(sum(
                       part["area_mm2"] for sheet in layouts for part in sheet["parts"]), 2))
    result = layouts, excluded, summary
    _use_smaller_stock(result, sizes, config)
    return result


def _use_smaller_stock(candidate, sizes, config):
    layouts, _, summary = candidate
    _, margin = manufacturing_offsets(config.get("spacing_mm", 5), config.get("kerf_mm", 0),
                                       config.get("sheet_margin_mm", 0))
    total_area = 0
    for layout in layouts:
        points = [point for part in layout["parts"] for polygon in part["geometry"] for point in polygon["outer"]]
        offset = margin + layout["geometry_tolerance_mm"]
        right, top = max(p[0] for p in points) + offset, max(p[1] for p in points) + offset
        length, width = min(((l, w) for l, w in sizes if l + 1e-7 >= right and w + 1e-7 >= top),
                            key=lambda size: size[0] * size[1],
                            default=(layout["sheet_length_mm"], layout["sheet_width_mm"]))
        area = length * width
        used = sum(part["area_mm2"] for part in layout["parts"])
        layout.update(sheet_length_mm=length, sheet_width_mm=width, component_area_mm2=round(used, 2),
                      unused_area_mm2=round(area - used, 2),
                      utilization_percent=round(100 * used / area, 2), scrap_percent=round(100 * (1 - used / area), 2))
        total_area += area
    used = summary["component_area_mm2"]
    if total_area:
        summary.update(total_area_mm2=round(total_area, 2), unused_area_mm2=round(total_area - used, 2),
                       utilization_percent=round(100 * used / total_area, 2),
                       scrap_percent=round(100 * (1 - used / total_area), 2))


def _raw_bounds(geometry):
    points = [point for part in (geometry or []) for point in part.get("outer", [])]
    if not points:
        return None
    return (
        max(point[0] for point in points) - min(point[0] for point in points),
        max(point[1] for point in points) - min(point[1] for point in points),
    )


def _update_drawing(drawing, values):
    requested_length = values.pop("length_mm", None) if "length_mm" in values else None
    requested_width = values.pop("width_mm", None) if "width_mm" in values else None
    requested_scale = values.get("scale_mm_per_unit")
    bounds = _raw_bounds(drawing.geometry)
    if (requested_length is not None or requested_width is not None) and not bounds:
        raise HTTPException(status_code=422, detail="Cannot set physical dimensions without extracted closed geometry.")
    old_scale = drawing.scale_mm_per_unit
    scale_changed = "scale_mm_per_unit" in values and requested_scale != old_scale
    length_changed = requested_length is not None and requested_length != drawing.length_mm
    width_changed = requested_width is not None and requested_width != drawing.width_mm
    scale = old_scale
    if scale_changed and requested_scale is None:
        if length_changed or width_changed:
            raise HTTPException(status_code=422, detail="Clear the scale or enter a verified dimension.")
        drawing.scale_mm_per_unit = None
        drawing.length_mm = drawing.width_mm = None
        drawing.review_confirmed = False
    elif scale_changed:
        if not bounds:
            raise HTTPException(status_code=422, detail="Cannot set scale without closed geometry.")
        scale = requested_scale
        expected_length, expected_width = bounds[0] * scale, bounds[1] * scale
        if length_changed and abs(requested_length - expected_length) > max(expected_length, 1) * 0.001:
            raise HTTPException(status_code=422, detail="Length conflicts with the specified scale.")
        if width_changed and abs(requested_width - expected_width) > max(expected_width, 1) * 0.001:
            raise HTTPException(status_code=422, detail="Width conflicts with the specified scale.")
        drawing.scale_mm_per_unit = scale
        drawing.length_mm, drawing.width_mm = expected_length, expected_width
    elif length_changed or width_changed:
        if not bounds:
            raise HTTPException(status_code=422, detail="Cannot set dimensions without closed geometry.")
        scales = []
        if length_changed and bounds[0]:
            scales.append(requested_length / bounds[0])
        if width_changed and bounds[1]:
            scales.append(requested_width / bounds[1])
        if len(scales) == 2 and abs(scales[0] - scales[1]) > max(scales) * 0.001:
            raise HTTPException(status_code=422, detail="Length and width imply different scales; non-uniform geometry distortion is not allowed.")
        scale = scales[0]
        drawing.scale_mm_per_unit = scale
        drawing.length_mm, drawing.width_mm = bounds[0] * scale, bounds[1] * scale
    elif "scale_mm_per_unit" in values:
        scale = requested_scale
        drawing.scale_mm_per_unit = scale
        if bounds and scale is not None:
            drawing.length_mm, drawing.width_mm = bounds[0] * scale, bounds[1] * scale
        elif scale is None:
            drawing.length_mm = drawing.width_mm = None
    for key, value in values.items():
        if key == "scale_mm_per_unit":
            continue
        elif value is not None or key in ("material", "part_number", "component_name", "thickness_mm", "quantity"):
            setattr(drawing, key, value.strip() if isinstance(value, str) else value)


@app.get("/", response_class=FileResponse)
def dashboard():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/jobs", status_code=202)
async def upload_job(background_tasks: BackgroundTasks, file: UploadFile = File(...), db: Session = Depends(get_db)):
    filename = file.filename or "drawings.zip"
    if Path(filename).suffix.lower() != ".zip":
        raise HTTPException(status_code=415, detail="Upload a ZIP archive.")
    job_id = str(uuid4())
    job_dir = STORAGE_DIR / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    archive_path = job_dir / "upload.zip"
    written = 0
    try:
        with archive_path.open("wb") as target:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="ZIP exceeds the configured upload size limit.")
                target.write(chunk)
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    job = Job(id=job_id, name=Path(filename).name[:255], status="queued", archive_path=str(archive_path))
    db.add(job)
    db.commit()
    background_tasks.add_task(run_local_job, process_job, job_id)
    return {**_job_json(job), "execution_mode": "local"}


@app.get("/api/jobs")
def list_jobs(db: Session = Depends(get_db)):
    jobs = db.query(Job).order_by(desc(Job.created_at)).limit(50).all()
    return [_job_json(job) for job in jobs]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, db: Session = Depends(get_db)):
    job = _get_job_or_404(db, job_id)
    current = []
    if job.status == "processing":
        current = list(db.scalars(
            select(Drawing.source_name).where(Drawing.job_id == job_id, Drawing.status == "processing")
            .order_by(Drawing.archive_index)
        ))
    return {**_job_json(job), "current_file": current[0] if current else None, "current_files": current}


@app.delete("/api/jobs/{job_id}", status_code=204)
def delete_job(job_id: str, db: Session = Depends(get_db)):
    job = _get_job_or_404(db, job_id)
    if job.status in ACTIVE_JOB_STATUSES:
        raise HTTPException(status_code=409, detail="A running job cannot be deleted.")
    jobs_dir = (STORAGE_DIR / "jobs").resolve()
    job_dir = (jobs_dir / job.id).resolve()
    if job_dir.parent != jobs_dir:
        raise HTTPException(status_code=500, detail="Job storage path is invalid.")
    try:
        if job_dir.exists():
            shutil.rmtree(job_dir)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not remove job files: {exc}") from exc
    db.delete(job)
    db.commit()
    return Response(status_code=204)


@app.get("/api/jobs/{job_id}/drawings")
def list_drawings(
    job_id: str,
    offset: int = 0,
    limit: int = 1000,
    updated_after: datetime | None = None,
    db: Session = Depends(get_db),
):
    _get_job_or_404(db, job_id)
    if offset < 0:
        raise HTTPException(status_code=422, detail="Offset must be non-negative.")
    limit = min(max(limit, 1), 1000)
    query = db.query(Drawing).filter(Drawing.job_id == job_id)
    if updated_after is not None:
        query = query.filter(Drawing.updated_at > updated_after)
        total = None
        query = query.order_by(Drawing.updated_at, Drawing.id)
    else:
        total = query.count()
        query = query.order_by(Drawing.source_name, Drawing.id)
    items = query.offset(offset).limit(limit).all()
    profile_names = db.scalars(select(Drawing.source_name).where(
        Drawing.job_id == job_id, Drawing.extension == "dxf", Drawing.status.in_(("processed", "review")),
        func.json_array_length(Drawing.geometry) > 0,
    ))
    profiles = {profile_key(name) for name in profile_names}
    rows = []
    for item in items:
        row = _drawing_json(item)
        row["reference_only"] = item.extension == "pdf" and (
            ASSEMBLY_REFERENCE_FLAG in (item.review_flags or [])
            or profile_key(item.source_name) in profiles
        )
        rows.append(row)
    return {"total": total, "offset": offset, "limit": limit, "items": rows}


@app.patch("/api/jobs/{job_id}/drawings/{drawing_id}")
def update_drawing(job_id: str, drawing_id: str, update: DrawingUpdate, db: Session = Depends(get_db)):
    drawing = db.query(Drawing).filter(Drawing.id == drawing_id, Drawing.job_id == job_id).first()
    if not drawing:
        raise HTTPException(status_code=404, detail="Drawing not found.")
    values = update.model_dump(exclude_unset=True)
    if values.get("review_confirmed") and not drawing.geometry:
        raise HTTPException(status_code=422, detail="A closed outline is required before confirming this drawing.")
    has_updates = bool(values)
    manual_exclusion = values.pop("exclude_from_nesting", None)
    try:
        quantity_changed = "quantity" in values and values["quantity"] != drawing.quantity
        _update_drawing(drawing, values)
        if "thickness_mm" in update.model_fields_set:
            drawing.review_flags = [flag for flag in (drawing.review_flags or [])
                                    if not flag.startswith((THICKNESS_SOURCE, LEGACY_THICKNESS_SOURCE))]
        if quantity_changed:
            drawing.review_flags = [flag for flag in (drawing.review_flags or [])
                                    if not flag.startswith(BOM_QUANTITY_FLAG)]
        if manual_exclusion is not None:
            flags = [flag for flag in (drawing.review_flags or []) if flag != MANUAL_REASON]
            drawing.review_flags = [*flags, MANUAL_REASON] if manual_exclusion else flags
    except HTTPException:
        raise
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if has_updates:
        db.query(NestingRun).filter(
            NestingRun.job_id == job_id,
            NestingRun.status == "complete",
        ).update({"status": "stale"}, synchronize_session=False)
    db.commit()
    db.refresh(drawing)
    return _drawing_json(drawing)


@app.get("/api/jobs/{job_id}/drawings/{drawing_id}/preview")
def drawing_preview(job_id: str, drawing_id: str, db: Session = Depends(get_db)):
    drawing = db.query(Drawing).filter(Drawing.id == drawing_id, Drawing.job_id == job_id).first()
    if not drawing:
        raise HTTPException(status_code=404, detail="Drawing not found.")
    if not drawing.preview_svg:
        raise HTTPException(status_code=404, detail="No vector preview is available for this drawing.")
    return StreamingResponse(iter([drawing.preview_svg]), media_type="image/svg+xml")


@app.post("/api/jobs/{job_id}/dxf-scale")
def set_unitless_dxf_scale(job_id: str, update: DxfScaleUpdate, db: Session = Depends(get_db)):
    job = _get_job_or_404(db, job_id)
    if job.status in ACTIVE_JOB_STATUSES:
        raise HTTPException(status_code=409, detail="Wait for drawing processing to finish before applying a scale.")
    drawings = db.query(Drawing).filter(
        Drawing.job_id == job_id, Drawing.extension == "dxf",
        Drawing.status.in_(("processed", "review")), Drawing.scale_mm_per_unit.is_(None),
    )
    updated = 0
    for drawing in drawings:
        if can_set_dxf_defaults(drawing):
            _update_drawing(drawing, {"scale_mm_per_unit": update.scale_mm_per_unit, "review_confirmed": False})
            updated += 1
    if updated:
        db.query(NestingRun).filter(NestingRun.job_id == job_id, NestingRun.status == "complete").update(
            {"status": "stale"}, synchronize_session=False,
        )
    db.commit()
    return {"updated": updated}


@app.post("/api/jobs/{job_id}/bulk-fill")
def bulk_fill_drawings(job_id: str, fill: BulkFill, db: Session = Depends(get_db)):
    """Fill blank material, thickness, quantity and PDF scale across a job.

    Only blank fields are filled; values already read from a drawing or entered by hand are kept.
    Drawings excluded by name, boss or manual choice are skipped. With ``confirm_reviewed``, a drawing
    is marked reviewed only once it has material, thickness, quantity, scale and an outline.
    """
    job = _get_job_or_404(db, job_id)
    if job.status in ACTIVE_JOB_STATUSES:
        raise HTTPException(status_code=409, detail="Wait for drawing processing to finish before filling details.")
    counts = {"material": 0, "thickness": 0, "quantity": 0, "scale": 0, "confirmed": 0,
              "skipped_excluded": 0, "still_incomplete": 0, "automatic": 0}
    drawings = db.query(Drawing).filter(Drawing.job_id == job_id, Drawing.status.in_(("processed", "review")))
    for drawing in drawings:
        if not drawing.geometry:
            continue
        if (drawing_exclusion(drawing.source_name, drawing.component_name, drawing.review_flags)
                or SECTION_STOCK_FLAG in (drawing.review_flags or [])):
            counts["skipped_excluded"] += 1
            continue
        values = {}
        if (fill.material or "").strip() and not (drawing.material or "").strip():
            values["material"] = fill.material.strip()
            counts["material"] += 1
        if fill.quantity is not None and drawing.quantity is None:
            values["quantity"] = fill.quantity
            counts["quantity"] += 1
        if drawing.scale_mm_per_unit is None:
            scale = fill.dxf_scale_mm_per_unit if drawing.extension == "dxf" else (
                fill.pdf_scale_mm_per_unit if drawing.units == "pdf_pt" else None
            )
            if scale is not None:
                values["scale_mm_per_unit"] = scale
                counts["scale"] += 1
        if fill.thickness_mm is not None and drawing.thickness_mm is None:
            values["thickness_mm"] = fill.thickness_mm
            counts["thickness"] += 1
        if values:
            _update_drawing(drawing, dict(values))
            if "thickness_mm" in values:
                drawing.review_flags = [flag for flag in (drawing.review_flags or [])
                                        if not flag.startswith((THICKNESS_SOURCE, LEGACY_THICKNESS_SOURCE))]
        complete = all((drawing.material or "").strip() and v is not None for v in (
            drawing.material, drawing.thickness_mm, drawing.quantity, drawing.scale_mm_per_unit))
        if fill.confirm_reviewed:
            if complete and not drawing.review_confirmed:
                drawing.review_confirmed = True
                counts["confirmed"] += 1
            elif not complete:
                counts["still_incomplete"] += 1
        if accepts_automatic_review(drawing):
            counts["automatic"] += 1
    if any(counts[key] for key in ("material", "thickness", "quantity", "scale", "confirmed")):
        db.query(NestingRun).filter(NestingRun.job_id == job_id, NestingRun.status == "complete").update(
            {"status": "stale"}, synchronize_session=False,
        )
    db.commit()
    return counts


@app.get("/api/jobs/{job_id}/drawings/{drawing_id}/source")
def download_source(job_id: str, drawing_id: str, db: Session = Depends(get_db)):
    job = _get_job_or_404(db, job_id)
    drawing = db.query(Drawing).filter(Drawing.id == drawing_id, Drawing.job_id == job_id).first()
    if not drawing:
        raise HTTPException(status_code=404, detail="Drawing not found.")
    archive_path = Path(job.archive_path) if job.archive_path else None
    if not archive_path or not archive_path.is_file() or drawing.archive_index is None:
        raise HTTPException(status_code=404, detail="Original ZIP source is no longer available.")
    try:
        with zipfile.ZipFile(archive_path) as archive:
            info = archive.infolist()[drawing.archive_index]
            if stat.S_ISLNK(info.external_attr >> 16):
                raise HTTPException(status_code=404, detail="Symbolic-link archive members are not downloadable.")
            source_name = drawing.source_name
    except (OSError, zipfile.BadZipFile, IndexError) as exc:
        raise HTTPException(status_code=410, detail=f"Original ZIP source could not be read: {exc}") from exc

    def stream_member(archive_file, member_index):
        with zipfile.ZipFile(archive_file) as archive:
            with archive.open(archive.infolist()[member_index], "r") as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk

    filename = Path(source_name).name or "source-drawing"
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    archive_file = archive_path
    member_index = drawing.archive_index

    return StreamingResponse(
        stream_member(archive_file, member_index),
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.post("/api/jobs/{job_id}/retry", status_code=202)
def retry_failed(job_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    job = _get_job_or_404(db, job_id)
    if job.status in ACTIVE_JOB_STATUSES:
        raise HTTPException(status_code=409, detail="Wait for the current processing attempt to finish before retrying.")
    retryable_count = len(retryable_drawings(db, job))
    if not retryable_count:
        raise HTTPException(status_code=409, detail="No failed drawings have retained source files to retry.")
    claimed = db.query(Job).filter(
        Job.id == job_id, Job.status.notin_(ACTIVE_JOB_STATUSES),
    ).update({"status": "queued", "error": None}, synchronize_session=False)
    if not claimed:
        raise HTTPException(status_code=409, detail="This job is no longer available for retry.")
    db.query(NestingRun).filter(
        NestingRun.job_id == job_id, NestingRun.status == "complete",
    ).update({"status": "stale"}, synchronize_session=False)
    db.commit()
    background_tasks.add_task(run_local_job, retry_failed_drawings, job_id)
    return {"job_id": job_id, "status": "retry_queued", "retryable_files": retryable_count, "execution_mode": "local"}


def _matching_plate_labels(drawings):
    """Collect explicit plate stock from PDF material cells, keyed by part AND revision."""
    labels = {}
    for drawing in drawings:
        if (drawing.extension != "pdf" or not drawing.material or not drawing.thickness_mm
                or ASSEMBLY_REFERENCE_FLAG in (drawing.review_flags or [])
                or SECTION_STOCK_FLAG in (drawing.review_flags or [])):
            continue
        if _stock_sizes(drawing.material) == {(drawing.thickness_mm, "plate")}:
            key = profile_key(drawing.source_name)
            labels.setdefault(key, set()).add(drawing.thickness_mm)
    return labels


@app.post("/api/jobs/{job_id}/nesting")
def create_nesting(job_id: str, config: NestingConfig, db: Session = Depends(get_db)):
    job = _get_job_or_404(db, job_id)
    if job.status in ACTIVE_JOB_STATUSES:
        raise HTTPException(status_code=409, detail="Wait for drawing processing to finish before nesting.")
    drawings = db.query(Drawing).filter(Drawing.job_id == job_id).all()
    bom_rows = load_bom(job.archive_path) if config.series_only and job.archive_path else []
    try:
        main_part_number, required = resolve_bom(bom_rows, config.main_part_number)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    dxf_profiles = {
        profile_key(item.source_name)
        for item in drawings if item.extension == "dxf" and item.geometry and item.status in ("processed", "review")
    }
    references = {}
    excluded_by_id = {}
    for item in drawings:
        if item.extension == "pdf":
            reference = (
                ASSEMBLY_REFERENCE_FLAG if ASSEMBLY_REFERENCE_FLAG in (item.review_flags or []) else
                "The matching DXF supplies the cut profile."
                if profile_key(item.source_name) in dxf_profiles else None
            )
            if reference:
                references[item.id] = {"drawing_id": item.id, "name": item.source_name, "reason": reference}
                continue
        reason = drawing_exclusion(item.source_name, item.component_name, item.review_flags)
        if not reason and SECTION_STOCK_FLAG in (item.review_flags or []):
            reason = SECTION_STOCK_FLAG
        if reason:
            excluded_by_id[item.id] = {"drawing_id": item.id, "name": item.source_name, "reason": reason}
        elif config.planning_preview and item.extension != "dxf":
            excluded_by_id[item.id] = {"drawing_id": item.id, "name": item.source_name,
                                       "reason": "The planning preview uses DXF cut profiles."}
    items = [{"id": item.id, "source_name": item.source_name, "part_number": item.part_number,
              "review_flags": item.review_flags} for item in drawings if item.status != "unsupported"]
    matched = {}
    if required:
        matched = {item["id"]: bom_key(item, required) for item in items}
        missing = required.keys() - set(matched.values())
        for key in sorted(missing):
            part, quantity = required[key]["part"], required[key]["quantity"]
            entry_id = f"bom:{part}"
            excluded_by_id[entry_id] = {
                "drawing_id": entry_id, "name": part,
                "reason": f"Listed in the bill of materials of {main_part_number}"
                          f"{f' (quantity {quantity})' if quantity else ''}, but no drawing file for this part "
                          "number was found in the ZIP."}
    if config.series_only:
        main_part_number, outside_series = series_exclusions(
            items, config.main_part_number, bom_rows, resolved=(main_part_number, required),
        )
        for item in items:
            drawing_id = item["id"]
            if drawing_id in outside_series and drawing_id not in references and drawing_id not in excluded_by_id:
                excluded_by_id[drawing_id] = {"drawing_id": drawing_id, "name": item["source_name"],
                                              "reason": outside_series[drawing_id]}
    # Only the latest revision of each drawing is nested, even when that revision is excluded for another reason.
    superseded = _superseded_revisions([
        {"id": item.id, "source_name": item.source_name, "extension": item.extension,
         "part_number": item.part_number} for item in drawings if item.status != "unsupported"
    ])
    for drawing_id, entry in superseded.items():
        if drawing_id not in references:
            excluded_by_id[drawing_id] = entry
    plate_labels = _matching_plate_labels(drawings) if required else {}
    records = []
    selected = {}
    for item in drawings:
        if item.id in references or item.id in excluded_by_id:
            continue
        key = matched.get(item.id)
        demand = required.get(key)
        if demand:
            revision = profile_key(item.source_name)[1]
            if revision and demand["revisions"] and revision not in demand["revisions"]:
                excluded_by_id[item.id] = {
                    "drawing_id": item.id, "name": item.source_name,
                    "reason": f"Drawing revision {revision} differs from the BOM revision "
                              f"{', '.join(sorted(demand['revisions']))}. Review the revision before nesting.",
                }
                continue
            # Multiple folders can supply the same profile. Prefer a file beside its BOM.
            local = any(drawing_folder(src) == drawing_folder(item.source_name) for src in demand["sources"])
            rank = (bool(item.geometry), item.extension == "dxf", item.review_confirmed,
                    bool(item.material), bool(item.scale_mm_per_unit), local, item.source_name)
            if key in selected:
                previous_rank, previous = selected[key]
                duplicate = item if rank <= previous_rank else previous
                references[duplicate.id] = {"drawing_id": duplicate.id, "name": duplicate.source_name,
                                            "reason": "Another file supplies this BOM component's cut profile."}
                if duplicate is item:
                    continue
            selected[key] = (rank, item)
    for item in drawings:
        if item.id in excluded_by_id or item.id in references:
            continue
        demand = required.get(matched.get(item.id))
        quantity, thickness = item.quantity, item.thickness_mm
        if demand:
            automatic_quantity = any(flag.startswith(BOM_QUANTITY_FLAG) for flag in item.review_flags or [])
            if automatic_quantity or (quantity is None and not item.review_confirmed):
                quantity = demand["quantity"]
            if thickness is None and not item.review_confirmed and len(demand["thicknesses"]) == 1:
                thickness = next(iter(demand["thicknesses"]))
        # A drawing that states no material grade is treated as E250.
        material = item.material or DEFAULT_GRADE
        unspecified = False
        verified_pdf = (demand and item.extension == "pdf"
                        and any(flag.startswith("Info: Full-size vector page") for flag in item.review_flags or [])
                        and all(flag.startswith("Duplicate geometry of ") for flag in blocking_flags(item.review_flags)))
        records.append({
            "id": item.id,
            "source_name": item.source_name,
            "part_number": demand["part"] if demand else item.part_number,
            "component_name": item.component_name,
            "length_mm": item.length_mm,
            "width_mm": item.width_mm,
            "thickness_mm": thickness,
            "quantity": quantity,
            "material": material,
            "grade_unspecified": unspecified,
            "scale_mm_per_unit": item.scale_mm_per_unit or (config.preview_dxf_scale if config.planning_preview else None),
            "geometry": item.geometry,
            "status": item.status,
            "review_flags": item.review_flags,
            "review_confirmed": item.review_confirmed or config.planning_preview or verified_pdf or accepts_automatic_review(
                item, quantity=quantity, thickness=thickness, material=material,
            ),
            "extraction_error": item.extraction_error,
        })
    try:
        layouts, excluded, summary = _nest_by_material_group(records, config.model_dump())
        excluded.extend(excluded_by_id.values())
        summary["excluded_count"] = len(excluded)
        if not layouts:
            raise HTTPException(
                status_code=422,
                detail={"message": (
                    "No DXF parts fit this planning preview. Check the sheet size and missing fields."
                    if config.planning_preview else
                    "No parts are ready for these production sheets. Check the missing fields below or use the planning preview."
                ), "excluded": excluded, "references": list(references.values())},
            )
        validate_layout(layouts, config.spacing_mm, config.kerf_mm, config.sheet_margin_mm)
    except NestingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    summary["excluded"] = excluded
    summary["main_part_number"] = main_part_number or None
    if required:
        summary["bom_parts"] = len(required)
        summary["bom_missing"] = len(missing)
        summary["ungraded_sheets"] = [layout["sheet_number"] for layout in layouts
                                      if "Grade unspecified" in layout.get("material", "")]
        placed = {}
        for layout in layouts:
            for part in layout["parts"]:
                key = matched.get(part["drawing_id"])
                placed[key] = placed.get(key, 0) + 1
        summary["bom_shortfalls"] = [
            {"part": entry["part"], "quantity": entry["quantity"], "placed": placed.get(key, 0),
             "drawing_id": selected[key][1].id if key in selected else None}
            for key, entry in sorted(required.items())
            if key in selected and entry["quantity"] and placed.get(key, 0) < entry["quantity"]
        ]
    summary["references"] = list(references.values())
    summary["reference_count"] = len(references)
    if config.planning_preview:
        return {"status": "preview", "layouts": layouts, "summary": summary}
    run = NestingRun(
        id=str(uuid4()),
        job_id=job_id,
        config={**config.model_dump(), "layout_version": LAYOUT_VERSION},
        layouts=layouts,
        summary=summary,
    )
    db.add(run)
    db.commit()
    return {"id": run.id, "status": run.status, "layouts": layouts, "summary": summary}


@app.get("/api/jobs/{job_id}/nesting/latest")
def latest_nesting(job_id: str, db: Session = Depends(get_db)):
    _get_job_or_404(db, job_id)
    run = db.query(NestingRun).filter(NestingRun.job_id == job_id).order_by(desc(NestingRun.created_at)).first()
    if not run:
        raise HTTPException(status_code=404, detail="No nesting run has been created.")
    if run.status != "complete":
        raise HTTPException(status_code=409, detail="Drawing data changed after the last nest; generate a fresh layout.")
    if run.config.get("layout_version") != LAYOUT_VERSION:
        raise HTTPException(status_code=409, detail="Generate production sheets to optimize this job with the updated contour placement.")
    return {"id": run.id, "status": run.status, "layouts": run.layouts, "summary": run.summary, "config": run.config}


@app.get("/api/jobs/{job_id}/nesting/{run_id}/pdf")
def combined_nesting_pdf(job_id: str, run_id: str, db: Session = Depends(get_db), actual_size: bool = False):
    run = _get_run_or_404(db, job_id, run_id)
    try:
        content = generate_nesting_pdf(run.layouts, run.summary, actual_size=actual_size)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return StreamingResponse(content, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="nesting-{job_id}{"-1to1" if actual_size else ""}.pdf"'
    })


@app.get("/api/jobs/{job_id}/nesting/{run_id}/xlsx")
def combined_nesting_excel(job_id: str, run_id: str, db: Session = Depends(get_db)):
    run = _get_run_or_404(db, job_id, run_id)
    try:
        content = generate_nesting_excel(run.layouts)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return StreamingResponse(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="nesting-{job_id}.xlsx"'})


@app.get("/api/jobs/{job_id}/nesting/{run_id}/sheets/{sheet_number}/pdf")
def sheet_nesting_pdf(job_id: str, run_id: str, sheet_number: int, db: Session = Depends(get_db), actual_size: bool = False):
    run = _get_run_or_404(db, job_id, run_id)
    try:
        content = generate_nesting_pdf(run.layouts, run.summary, sheet_number, actual_size=actual_size)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return StreamingResponse(content, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="nesting-{job_id}-sheet-{sheet_number}.pdf"'
    })


@app.get("/api/jobs/{job_id}/nesting/{run_id}")
def get_nesting(job_id: str, run_id: str, db: Session = Depends(get_db)):
    run = _get_run_or_404(db, job_id, run_id)
    return {"id": run.id, "status": run.status, "layouts": run.layouts, "summary": run.summary, "config": run.config}


@app.patch("/api/jobs/{job_id}/nesting/{run_id}/move")
def move_nested_part(job_id: str, run_id: str, move: MovePartRequest, db: Session = Depends(get_db)):
    run = _get_run_or_404(db, job_id, run_id)
    layouts = deepcopy(run.layouts)
    layout = next((item for item in layouts if item["sheet_number"] == move.sheet_number), None)
    if not layout:
        raise HTTPException(status_code=404, detail="Sheet not found in this nesting run.")
    placed = next((item for item in layout["parts"] if item.get("instance_id") == move.instance_id), None)
    if not placed:
        raise HTTPException(status_code=404, detail="Part instance not found in this nesting run.")
    drawing = db.query(Drawing).filter(Drawing.id == placed["drawing_id"], Drawing.job_id == job_id).first()
    if not drawing:
        raise HTTPException(status_code=404, detail="Source drawing for this part is unavailable.")
    record = {
        "id": drawing.id,
        "source_name": drawing.source_name,
        "geometry": drawing.geometry,
        "scale_mm_per_unit": drawing.scale_mm_per_unit,
    }
    try:
        shape = _shape_from_record(record)
        shape = affinity.rotate(shape, placed["rotation"], origin=(0, 0), use_radians=False)
        min_x, min_y, _, _ = shape.bounds
        shape = affinity.translate(shape, xoff=move.x_mm - min_x, yoff=move.y_mm - min_y)
        placed["geometry"] = _serialize_shape(shape)
        if placed.get("contour_paths"):
            dx, dy = move.x_mm - placed["x_mm"], move.y_mm - placed["y_mm"]
            for path in placed["contour_paths"]:
                for command in path:
                    for index in range(1, len(command), 2):
                        command[index] += dx
                        command[index + 1] += dy
        placed["x_mm"] = move.x_mm
        placed["y_mm"] = move.y_mm
        validate_layout(layouts, run.config["spacing_mm"], run.config.get("kerf_mm", 0),
                        run.config.get("sheet_margin_mm", 0))
    except NestingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    run.layouts = layouts
    db.commit()
    return {"id": run.id, "layouts": run.layouts, "summary": run.summary}
