import os
from math import isfinite
from pathlib import Path
from dotenv import load_dotenv
load_dotenv()


STORAGE_DIR = Path(os.getenv("STORAGE_DIR", str(Path(__file__).resolve().parents[1] / "storage"))).resolve()
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "2048")) * 1024 * 1024
MAX_ARCHIVE_FILES = int(os.getenv("MAX_ARCHIVE_FILES", "10000"))
MAX_UNPACKED_BYTES = int(os.getenv("MAX_ARCHIVE_UNPACKED_MB", "10240")) * 1024 * 1024
MAX_NESTING_INSTANCES = int(os.getenv("MAX_NESTING_INSTANCES", "100000"))
NESTING_TIMEOUT_SECONDS = max(5, int(os.getenv("NESTING_TIMEOUT_SECONDS", "90")))
DRAWING_TIMEOUT_SECONDS = max(1, int(os.getenv("DRAWING_TIMEOUT_SECONDS", "45")))
# Extra seconds, on top of the nesting time limit, spent packing loose sheets into near-square blocks.
SQUARE_REFINE_SECONDS = max(0, int(os.getenv("SQUARE_REFINE_SECONDS", "45")))
# Seconds spent making each finished nest neat (axis-aligned rows, flush edges), and the extra stock area
# (as a fraction of the occupied block) a neater layout may use compared with the densest one found.
TIDY_SECONDS = max(0, int(os.getenv("TIDY_SECONDS", "45")))
TIDY_AREA_TOLERANCE = max(0.0, float(os.getenv("TIDY_AREA_TOLERANCE", "0.08")))
DRAWING_WORKERS = max(1, min(8, int(os.getenv("DRAWING_WORKERS", str(min(4, os.cpu_count() or 1))))))


# Material assumed for drawings whose title block does not state one (blank = do not assume).
DEFAULT_MATERIAL = os.getenv("DEFAULT_MATERIAL", "").strip()[:255]
_dxf_scale = os.getenv("DEFAULT_DXF_SCALE_MM_PER_UNIT", "").strip()
DEFAULT_DXF_SCALE_MM_PER_UNIT = float(_dxf_scale) if _dxf_scale else None
if DEFAULT_DXF_SCALE_MM_PER_UNIT is not None and (
    not isfinite(DEFAULT_DXF_SCALE_MM_PER_UNIT) or DEFAULT_DXF_SCALE_MM_PER_UNIT <= 0
):
    raise ValueError("DEFAULT_DXF_SCALE_MM_PER_UNIT must be a positive finite number.")
