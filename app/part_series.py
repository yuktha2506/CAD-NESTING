"""Decide which drawings belong to the same part-number series as the job's main part.

A job is normally one assembly (for example ``TC080-008-001``) whose fabricated components are numbered in
its series (``TC080-008-001-001``, ``TC080-008-001-002`` ...). Purchased or standard items in the same ZIP
(``49-03-100``, ``10.26.0063``) are not in that series and must not be nested.
"""
import re
from pathlib import PurePosixPath

from app.job_metadata import ASSEMBLY_REFERENCE_FLAG, drawing_identity

SEPARATORS = "-._ /"
NOT_IN_SERIES_REASON = "Part number is not in the series of the main part number {main}."


def _normalise(value):
    return re.sub(r"\s+", "", str(value or "")).upper()


def part_key(part_number, source_name):
    """The part number used for series matching: the edited/extracted one, else the one in the file name."""
    return _normalise(part_number) or drawing_identity(source_name)[0]


def in_series(part, main):
    """True when ``part`` is the main part number itself or a number that extends it (``MAIN-001``, ``MAIN.2``)."""
    part, main = _normalise(part), _normalise(main)
    if not part or not main:
        return False
    return part == main or (part.startswith(main) and part[len(main)] in SEPARATORS)


def detect_main_part_number(items):
    """Pick the main part number from the uploaded drawings, or None when it cannot be told.

    Candidates are the assembly drawings (PDFs with a bill of materials) and the names of the folders the
    drawings sit in. The candidate that has the most other part numbers in its series wins, and the shortest
    one wins a tie so a top-level assembly beats its sub-assemblies.
    ``items`` are dicts with ``part_number``, ``source_name`` and ``review_flags``.
    """
    candidates = set()
    for item in items:
        if ASSEMBLY_REFERENCE_FLAG in (item.get("review_flags") or []):
            candidates.add(part_key(item.get("part_number"), item["source_name"]))
        for folder in PurePosixPath(item["source_name"].replace("\\", "/")).parent.parts:
            name = drawing_identity(folder)[0]
            if name:
                candidates.add(_normalise(name))
    keys = [part_key(item.get("part_number"), item["source_name"]) for item in items]
    best = None
    for candidate in candidates:
        members = sum(1 for key in set(keys) if key != candidate and in_series(key, candidate))
        if members and (best is None or (members, -len(candidate)) > (best[0], -len(best[1]))):
            best = (members, candidate)
    return best[1] if best else None


def series_exclusions(items, main_part_number=None):
    """Return ``(main, {drawing id: reason})`` for drawings outside the main part number's series.

    With no usable main part number nothing is excluded, so a job that has no recognisable series nests
    exactly as before.
    """
    main = _normalise(main_part_number) or detect_main_part_number(items)
    if not main:
        return None, {}
    reason = NOT_IN_SERIES_REASON.format(main=main)
    return main, {
        item["id"]: reason for item in items
        if not in_series(part_key(item.get("part_number"), item["source_name"]), main)
    }
