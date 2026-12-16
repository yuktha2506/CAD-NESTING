import json
import logging
import math
import re
import zipfile
from time import monotonic
from collections import defaultdict
from pathlib import Path, PurePosixPath

import pymupdf
from shapely.geometry import LineString, Polygon
from shapely.errors import GEOSException

from app.db import SessionLocal
from app.extraction import ASSUMED_DXF_SCALE_FLAG, _drawing_segments, _polygonize_segments
from app.title_block import POINT_MM
from app.dxf_reference import reference_material, reference_page_data, scale_from_reference_page
from app.models import Drawing, Job, NestingRun
from app.nesting_exclusions import MANUAL_REASON, blocking_flags, drawing_exclusion, non_sheet_reason


logger = logging.getLogger(__name__)
REFERENCE_SCAN_SECONDS = 120
PLATE = re.compile(r"(?<![\w./-])(\d+(?:[.,]\d+)?)\s*MM[ _-]*(?:PLATE|PLT|SHEET|SHT)\b", re.I)
PLATE_LABEL = re.compile(r"\b(?:PLATE|PLT|SHEET|SHT)\s+(\d+(?:[.,]\d+)?)\s*MM\b", re.I)
# Other ways drawings and bills of materials write a plate thickness: "20 MM THK PLATE", "20 THK", "THK 20",
# "THICKNESS: 20 MM", "T=20", "PL 20" and "PLATE 20" (no unit).
THICKNESS_WORD = r"(?:THK|THICK(?:NESS)?)\b\.?"
NUMBER = r"(\d+(?:[.,]\d+)?)"
PLATE_THK_BEFORE = re.compile(rf"(?<![\w./-]){NUMBER}\s*(?:MM)?[ _.-]*{THICKNESS_WORD}", re.I)
PLATE_THK_AFTER = re.compile(rf"(?<![\w./-]){THICKNESS_WORD}\s*[=:-]?\s*{NUMBER}\s*(?:MM)?(?![\d.]*\s*[X×])", re.I)
PLATE_T_EQUALS = re.compile(rf"(?<![\w./-])T\s*=\s*{NUMBER}\s*(?:MM)?\b", re.I)
PLATE_PL = re.compile(rf"(?<![\w./-])(?:PL|PLT|PLATE)\.?[ _-]*{NUMBER}\s*(?:MM)?(?![\d.]*\s*[X×\d])(?!\s*[-/]\s*\d)", re.I)
MAX_PLATE_THICKNESS_MM = 200
SECTION = re.compile(r"(?<![\w./-])(?:\d+(?:[.,]\d+)?\s*[X×]\s*){1,2}(\d+(?:[.,]\d+)?)\s*(?:MM)?[ _-]*(?:SHS|RHS|CHS|HFS|BOX)\b", re.I)
SECTION_STOCK_FLAG = "Box or tube stock is excluded from flat-sheet nesting."
ASSEMBLY_REFERENCE_FLAG = "Assembly PDF contains a bill of materials and is used as a reference."
THICKNESS_SOURCE = "Stock thickness read from "
LEGACY_THICKNESS_SOURCE = "Plate thickness read from "
PART = re.compile(r"[A-Z0-9]+(?:[-.][A-Z0-9]+)+", re.I)
BOM_PART = re.compile(r"(?=[A-Z0-9._-]*\d)[A-Z0-9][A-Z0-9._-]{3,}", re.I)
REVISION = re.compile(r"[-_. ]+REV(?:ISION)?[-_. ]*([A-Z0-9]+)$", re.I)
FORMAT = re.compile(r"[-_. ]+(?:DXF|PDF)(?=[-_. ]+REV|$)", re.I)


def _has_assumed_scale(drawing):
    return any(str(flag).startswith(ASSUMED_DXF_SCALE_FLAG) for flag in drawing.review_flags or [])


def drawing_identity(name):
    stem = re.sub(r"\.(pdf|dxf)$", "", PurePosixPath(name.replace("\\", "/")).name, flags=re.I)
    stem = FORMAT.sub("", stem.strip()).upper()
    revision = REVISION.search(stem)
    return (stem[:revision.start()], revision[1]) if revision else (stem, None)


def drawing_folder(name):
    return PurePosixPath(name.replace("\\", "/")).parent.as_posix().casefold()


def profile_key(name):
    part, revision = drawing_identity(name)
    return normalize_part(part), revision


def _word_rows(words):
    rows = []
    for word in sorted(words, key=lambda item: (item[1], item[0])):
        if not rows or word[1] - rows[-1][0][1] > 1.6:
            rows.append([])
        rows[-1].append(word)
    return [sorted(row, key=lambda item: item[0]) for row in rows]


def _stock_sizes(text):
    sizes = set()
    plates = [value for pattern in (PLATE, PLATE_LABEL, PLATE_THK_BEFORE, PLATE_THK_AFTER, PLATE_T_EQUALS, PLATE_PL)
              for value in pattern.findall(text)]
    for values, form in ((plates, "plate"), (SECTION.findall(text), "section")):
        for value in values:
            thickness = float(value.replace(",", "."))
            if 0 < thickness <= (MAX_PLATE_THICKNESS_MM if form == "plate" else 1000):
                sizes.add((thickness, form))
    return sizes


def _title_stock(words, page_height):
    materials = [word for word in words if word[4].upper().strip(".:") == "MATERIAL" and word[1] > page_height * .65]
    for label in sorted(materials, key=lambda word: word[0]):
        specs = [word[0] for word in materials if word[0] > label[2] and abs(word[1] - label[1]) < 3]
        if not specs:
            continue
        right = min(specs)
        cell = [word for word in words if label[0] - 2 <= word[0] < right and label[1] < word[1] < label[3] + 9]
        sizes = _stock_sizes(" ".join(word[4] for word in sorted(cell, key=lambda word: word[0])))
        if sizes:
            return sizes
    return set()


def _title_exclusion(words, page_height):
    labels = [word for word in words
              if word[4].upper().strip(".:") == "DESCRIPTION" and word[1] > page_height * .65]
    for label in labels:
        cell = [word for word in words if word[0] >= label[0] - 3
                and label[1] + 2 < word[1] <= label[3] + 14]
        for row in _word_rows(cell):
            description = " ".join(word[4] for word in row)
            reason = non_sheet_reason(description)
            if reason:
                return description, reason
    return None


def _pdf_metadata(archive, entry, filenames=None):
    if entry.file_size > 64 * 1024 * 1024:
        return set(), set(), set(), None
    bom_lines = {}
    excluded_parts = set()
    thickness = set()
    title_exclusion = None
    with pymupdf.open(stream=archive.read(entry), filetype="pdf") as document:
        for page in document:
            words = page.get_text("words")
            if not words:
                continue
            if title_exclusion is None:
                title_exclusion = _title_exclusion(words, page.rect.height)
            tokens = {word[4].upper().strip(".:") for word in words}
            if not {"ITEM", "INDEX"} & tokens or not {"QTY", "QUANTITY"} & tokens:
                thickness.update(_title_stock(words, page.rect.height))
                continue
            headers = []
            for row in _word_rows(words):
                labels = {word[4].upper().strip(".:"): word for word in row}
                qty_header = labels.get("QTY") or labels.get("QUANTITY")
                item_header = labels.get("ITEM") or labels.get("INDEX")
                part_header = labels.get("PART") or labels.get("PARTNO") or labels.get("PARTNUMBER")
                if qty_header and item_header and part_header:
                    headers.append((item_header, part_header, qty_header, labels.get("REV"), labels.get("MATERIAL"),
                                    labels.get("DESCRIPTION"), labels.get("MASS")))
                    continue
                for item, part, qty, revision, material, description, mass in headers:
                    part_words = [word for word in row if abs(word[0] - part[0]) < 36
                                  and BOM_PART.fullmatch(word[4])]
                    part_name = part_words[0][4].upper() if len(part_words) == 1 else ""
                    if filenames and normalize_part(part_name) not in filenames:
                        end = min((col[0] for col in (description, revision, material, qty, mass)
                                   if col and col[0] > part[0]), default=part[2] + 100)
                        cell = [word for word in row if max(item[2], part[0] - 12) <= word[0] < end - 1]
                        joined = "".join(word[4] for word in cell).upper()
                        if joined and normalize_part(joined) in filenames:
                            part_words, part_name = cell, joined
                    item_words = [word for word in row if item[0] - 5 <= (word[0] + word[2]) / 2 <= item[2] + 6
                                  and word[4].isdigit()]
                    qty_words = [word for word in row if qty[0] - 4 <= (word[0] + word[2]) / 2 <= qty[2] + 4
                                 and word[4].isdigit()]
                    if not part_name or len(item_words) != 1 or len(qty_words) != 1:
                        continue
                    rev = next((word[4].upper() for word in row if revision
                                and revision[0] - 4 <= (word[0] + word[2]) / 2 <= revision[2] + 4
                                and word[4].isalnum()), None)
                    stock = " ".join(word[4] for word in row if material and
                                     material[0] - 52 <= word[0] <= material[2] + 25)
                    sizes = _stock_sizes(stock)
                    part_word = part_words[-1]
                    stock_size = next(iter(sizes)) if len(sizes) == 1 else None
                    # Repeated page headers can expose the same line twice. Separate item
                    # numbers for the same part, however, both contribute to demand.
                    bom_lines[(item_words[0][4], part_name, rev, stock_size)] = int(qty_words[0][4])
                    if description:
                        end = min((column[0] for column in (qty, material, revision, mass)
                                   if column and column[0] > description[0]), default=page.rect.width)
                        text = " ".join(word[4] for word in row if part_word[2] <= word[0] < end)
                        reason = non_sheet_reason(text)
                        if reason:
                            excluded_parts.add((part_name, rev, text, reason))
    totals = defaultdict(int)
    for (_, number, rev, size), quantity in bom_lines.items():
        totals[(number, rev, size)] += quantity
    bom = {(number, rev, quantity, size) for (number, rev, size), quantity in totals.items()}
    # An assembly's title block and its component rows describe different items.
    return bom, thickness if not bom else set(), excluded_parts, title_exclusion


def _metadata_task(archive_path, index, filenames):
    """Read one PDF's metadata; runs in a worker process so every core scans the archive in parallel."""
    with zipfile.ZipFile(archive_path) as archive:
        entry = archive.infolist()[index]
        try:
            return index, _pdf_metadata(archive, entry, filenames), None
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            return index, None, str(exc)


def _scan_pdfs(archive_path, indices, filenames):
    """Metadata for each PDF index, in order. Uses worker processes for larger archives."""
    import os
    workers = min(os.cpu_count() or 1, 6, len(indices))
    if workers > 2 and len(indices) >= 40:   # process start-up (~2 s each) only pays off on big archives
        try:
            from concurrent.futures import ProcessPoolExecutor
            from multiprocessing import get_context
            with ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn")) as pool:
                return list(pool.map(_metadata_task, [archive_path] * len(indices), indices,
                                     [filenames] * len(indices), chunksize=4))
        except Exception:  # noqa: BLE001 - fall back to a single process
            logger.warning("Parallel metadata scan unavailable; scanning one drawing at a time.", exc_info=True)
    return [_metadata_task(archive_path, index, filenames) for index in indices]


def _collect_metadata(archive_path):
    parts = defaultdict(list)
    stock = defaultdict(list)
    exclusions = defaultdict(list)
    assembly_pdfs = set()
    with zipfile.ZipFile(archive_path) as archive:
        infos = archive.infolist()
        filenames = {profile_key(entry.filename)[0] for entry in infos
                     if entry.filename.lower().endswith((".pdf", ".dxf"))}
        indices = [i for i, entry in enumerate(infos) if entry.filename.lower().endswith(".pdf")]
    for index, result, error in _scan_pdfs(archive_path, indices, filenames):
        name = infos[index].filename.replace("\\", "/")
        if error is not None:
            logger.warning("Could not read drawing metadata from %s: %s", name, error)
            continue
        bom, sizes, excluded_parts, title_exclusion = result
        for part, revision, quantity, thickness in bom:
            parts[part].append((name, revision, quantity, thickness))
        if bom:
            assembly_pdfs.add(name.casefold())
        if len(sizes) == 1:
            stock[drawing_identity(name)].append((name, next(iter(sizes))))
        for part, revision, description, reason in excluded_parts:
            exclusions[part].append((revision, name, description, reason))
        if title_exclusion:
            part, revision = drawing_identity(name)
            exclusions[part].append((revision, name, *title_exclusion))
    return parts, stock, exclusions, assembly_pdfs


def bom_path(archive_path):
    return Path(archive_path).with_name("bom.json")


def write_bom(archive_path, parts):
    """Save the part numbers read from the assembly drawings' bills of materials, one row per listed part."""
    rows = [{"part": part, "revision": revision, "quantity": quantity,
             "thickness_mm": thickness[0] if thickness else None, "source": source}
            for part, listed in sorted(parts.items()) for source, revision, quantity, thickness in listed]
    try:
        bom_path(archive_path).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not save the bill of materials for %s: %s", archive_path, exc)
    return rows


def load_bom(archive_path):
    """Load cached rows, rebuilding them from the retained ZIP for older jobs."""
    try:
        return json.loads(bom_path(archive_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        # Jobs imported before BOM persistence still have their original drawings.
        if Path(archive_path).is_file():
            try:
                return write_bom(archive_path, _collect_metadata(archive_path)[0])
            except (OSError, zipfile.BadZipFile):
                logger.warning("Could not recover BOM from %s", archive_path)
        return []


def _exclusion_for(source_name, exclusions):
    part, revision = drawing_identity(source_name)
    matches = [row for row in _bom_rows(exclusions, part) if revision is None or row[0] is None or row[0] == revision]
    if matches:
        folder = drawing_folder(source_name)
        _, _, description, reason = min(matches, key=lambda row: (
            row[1].casefold() != source_name.casefold(), drawing_folder(row[1]) != folder, row[1], row[2],
        ))
        return description, reason
    return None, None


def normalize_part(value):
    """Part numbers compared without case, spaces or separators: ``tc080 008-001_015`` is ``TC080-008-001-015``."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _bom_rows(parts, part):
    rows = parts.get(part)
    if rows is None:
        key = normalize_part(part)
        rows = [row for listed, listed_rows in parts.items() if normalize_part(listed) == key for row in listed_rows]
    return rows


def _values_for(name, parts, stock):
    part, revision = drawing_identity(name)
    rows = [row for row in _bom_rows(parts, part) if revision is None or row[1] is None or row[1] == revision]
    folder = drawing_folder(name)
    local = [row for row in rows if drawing_folder(row[0]) == folder]
    assembly = PurePosixPath(folder).name.upper()
    parent = [row for row in local if drawing_identity(row[0])[0] == assembly]
    rows = parent or local or rows
    qty_values = {row[2] for row in rows if row[2] > 0}
    bom_sources = {drawing_identity(row[0])[0] for row in rows}
    qty = next(iter(qty_values)) if len(qty_values) == len(bom_sources) == 1 else None
    title_rows = stock.get((part, revision), [])
    if not title_rows:
        title_rows = [row for (number, rev), entries in stock.items()
                      if rev == revision and normalize_part(number) == normalize_part(part) for row in entries]
    own_title = [row for row in title_rows if row[0].casefold() == name.casefold()]
    local_title = [row for row in title_rows if drawing_folder(row[0]) == folder]
    sources = own_title or local_title or title_rows or [(row[0], row[3]) for row in rows if row[3] is not None]
    sizes = {row[1] for row in sources}
    size = next(iter(sizes)) if len(sizes) == 1 else None
    notes = {}
    if qty is not None:
        notes["quantity"] = (qty, min(row[0] for row in rows if row[2] == qty))
    if size:
        notes["thickness_mm"] = (size[0], min(row[0] for row in sources))
        if size[1] == "section":
            notes["stock_form"] = ("section", notes["thickness_mm"][1])
    return part, notes


def refresh_job_metadata(job_id, recheck_before=None, exclusions_only=False):
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job or not job.archive_path:
            return {}
        archive_path = job.archive_path
    parts, stock, exclusions, assembly_pdfs = _collect_metadata(archive_path)
    write_bom(archive_path, parts)
    counts = defaultdict(int)
    with SessionLocal.begin() as db:
        drawings = db.query(Drawing).filter(Drawing.job_id == job_id, Drawing.status.in_(("processed", "review")))
        for drawing in drawings:
            flags = list(drawing.review_flags or [])
            if drawing.source_name.casefold() in assembly_pdfs and ASSEMBLY_REFERENCE_FLAG not in flags:
                flags.append(ASSEMBLY_REFERENCE_FLAG)
                drawing.review_flags = flags[:]
                counts["assembly_references"] += 1
            description, sourced_reason = _exclusion_for(drawing.source_name, exclusions)
            reason = sourced_reason or drawing_exclusion(drawing.source_name, drawing.component_name, flags)
            if reason and reason not in flags:
                flags.append(reason)
                drawing.review_flags = flags[:]
                counts["nesting_exclusions"] += 1
                if not drawing.component_name and description:
                    drawing.component_name = description[:255]
            if exclusions_only:
                continue
            part, values = _values_for(drawing.source_name, parts, stock)
            if not drawing.part_number and (PART.fullmatch(part) or _bom_rows(parts, part)):
                drawing.part_number = part
                counts["part_number"] += 1
            section = values.pop("stock_form", None)
            auto_thickness = any(flag.startswith((THICKNESS_SOURCE, LEGACY_THICKNESS_SOURCE)) for flag in flags)
            recheck = recheck_before and drawing.updated_at and drawing.updated_at.isoformat() <= recheck_before
            if recheck and auto_thickness and not drawing.review_confirmed:
                if "thickness_mm" not in values or drawing.thickness_mm != values["thickness_mm"][0]:
                    drawing.thickness_mm = None
                    flags = [flag for flag in flags if not flag.startswith((THICKNESS_SOURCE, LEGACY_THICKNESS_SOURCE))]
                    counts["thickness_rechecked"] += 1
            if section and SECTION_STOCK_FLAG not in flags:
                flags.append(SECTION_STOCK_FLAG)
                counts["sections"] += 1
            for field, (value, source) in values.items():
                if getattr(drawing, field) is None:
                    setattr(drawing, field, value)
                    prefix = "Quantity per assembly read from " if field == "quantity" else THICKNESS_SOURCE
                    flags.append(f"{prefix}{PurePosixPath(source).name}.")
                    counts[field] += 1
            if flags != (drawing.review_flags or []):
                drawing.review_flags = flags
                drawing.review_confirmed = False
                drawing.status = "review" if blocking_flags(flags) else "processed"
        if any(counts.get(key) for key in (
            "thickness_mm", "quantity", "thickness_rechecked", "sections", "nesting_exclusions", "assembly_references",
        )):
            db.query(NestingRun).filter(NestingRun.job_id == job_id, NestingRun.status == "complete").update(
                {"status": "stale"}, synchronize_session=False,
            )
    if not exclusions_only:
        counts.update(refresh_pdf_profiles(job_id))
        counts.update(refresh_dxf_references(job_id))
    return dict(counts)


def _verified_profile_page(document, geometry):
    """Check a separate full-size vector page against perpendicular dimensions on page one."""
    if len(document) != 2 or len(geometry or []) != 1:
        return None
    page = document[1]
    paths = page.get_drawings()
    if sum(len(path["items"]) for path in paths) > 5000:
        return None
    lines = [LineString([(x, page.rect.height - y) for x, y in line.coords])
             for path in paths if path.get("type") in ("s", "fs") for line in _drawing_segments(path)]
    if not lines:
        return None
    faces, incomplete, _ = _polygonize_segments(lines, 1e-5)
    if incomplete or len(faces) != 1:
        return None
    stored = Polygon(geometry[0]["outer"], geometry[0].get("holes", []))
    if not stored.is_valid or not faces[0].normalize().equals_exact(stored.normalize(), .000002):
        return None
    bounds = faces[0].bounds
    spans = [(bounds[i+2] - bounds[i]) * POINT_MM for i in (0, 1)]
    first = document[0]
    words = first.get_text("words")
    measurements, _ = reference_page_data(first, words)

    def agrees(value, span):
        return abs(value - span) <= .02 or (float(value).is_integer() and math.floor(span + .500001) == value)

    for width, height in (spans, spans[::-1]):
        horizontal = [scale for axis, value, scale in measurements if axis == 0 and agrees(value, width)]
        vertical = [scale for axis, value, scale in measurements if axis == 1 and agrees(value, height)]
        if any(math.isclose(x, y, rel_tol=.015) for x in horizontal for y in vertical):
            return spans, reference_material(words, first.rect.height)
    return None


def refresh_pdf_profiles(job_id):
    """Only verify BOM components without a matching DXF. Retain unrelated review flags."""
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job or not job.archive_path:
            return {}
        archive_path = job.archive_path
        profiles = {profile_key(name) for name, in db.query(Drawing.source_name).filter_by(
            job_id=job_id, extension="dxf").filter(Drawing.geometry_fingerprint.isnot(None))}
        candidates = db.query(Drawing).filter_by(job_id=job_id, extension="pdf", review_confirmed=False)
        results = {}
        with zipfile.ZipFile(archive_path) as archive:
            members = archive.infolist()
            for drawing in candidates:
                flags = drawing.review_flags or []
                if (drawing.archive_index is None or profile_key(drawing.source_name) in profiles
                        or not drawing.geometry or not drawing.thickness_mm or not drawing.quantity
                        or drawing.scale_mm_per_unit not in (None, POINT_MM)
                        or SECTION_STOCK_FLAG in flags or ASSEMBLY_REFERENCE_FLAG in flags
                        or drawing_exclusion(drawing.source_name, drawing.component_name, flags)
                        or any(flag.startswith(("Raster-derived", "Info: Full-size vector page")) for flag in flags)):
                    continue
                try:
                    member = members[drawing.archive_index]
                    if member.file_size > 64 * 1024 * 1024:
                        continue
                    with pymupdf.open(stream=archive.read(member), filetype="pdf") as document:
                        result = _verified_profile_page(document, drawing.geometry)
                    if result:
                        results[drawing.id] = (drawing.updated_at, result)
                except (GEOSException, IndexError, OSError, RuntimeError, ValueError, zipfile.BadZipFile):
                    logger.warning("Could not verify profile page in %s", drawing.source_name, exc_info=True)
    count = 0
    with SessionLocal.begin() as db:
        for drawing_id, (updated, (spans, material)) in results.items():
            drawing = db.get(Drawing, drawing_id)
            if not drawing or drawing.updated_at != updated or drawing.review_confirmed:
                continue
            drawing.scale_mm_per_unit = POINT_MM
            drawing.length_mm, drawing.width_mm = spans
            if material and (not drawing.material or _stock_sizes(drawing.material) == {(drawing.thickness_mm, "plate")}):
                drawing.material = material
            flags = [flag for flag in drawing.review_flags or [] if not flag.startswith((
                "Page 1 has dense vector artwork", "Multiple closed outlines found", "Scale 1:1 was assumed",
            ))]
            flags.append("Info: Full-size vector page matches both overall dimensions on the first page.")
            drawing.review_flags = flags
            drawing.status = "review" if blocking_flags(flags) else "processed"
            count += 1
        if count:
            db.query(NestingRun).filter_by(job_id=job_id, status="complete").update({"status": "stale"})
    return {"verified_pdf_profiles": count}


def refresh_dxf_references(job_id, *, drawing_ids=None):
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job or not job.archive_path:
            return {}
        archive_path = job.archive_path
        drawings = db.query(Drawing).filter(
            Drawing.job_id == job_id, Drawing.status.in_(("processed", "review")),
        ).all()
        references = defaultdict(list)
        for drawing in drawings:
            if drawing.extension == "pdf" and drawing.archive_index is not None:
                key = profile_key(drawing.source_name)
                references[key].append(drawing)

    results = {}
    page_cache = {}
    started = monotonic()
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        for drawing in drawings:
            if drawing_ids is not None and drawing.id not in drawing_ids:
                continue
            if (drawing.extension != "dxf" or not drawing.geometry
                    or SECTION_STOCK_FLAG in (drawing.review_flags or [])
                    or drawing_exclusion(drawing.source_name, drawing.component_name, drawing.review_flags)):
                continue
            key = profile_key(drawing.source_name)
            matches = references.get(key, [])
            matches = [pdf for pdf in matches if drawing_folder(pdf.source_name) == drawing_folder(drawing.source_name)] or matches
            if len(matches) != 1:
                continue
            pdf = matches[0]
            source = PurePosixPath(pdf.source_name).name
            reason = drawing_exclusion(pdf.source_name, pdf.component_name, pdf.review_flags)
            if reason and reason != MANUAL_REASON:
                results[drawing.id] = (source, None, None, reason)
                continue
            assumed = _has_assumed_scale(drawing)
            # The time budget limits expensive vector analysis only. Every matching
            # title block still contributes its material specification.
            measure = ((drawing.scale_mm_per_unit is None or assumed) and len(drawing.geometry) == 1
                       and monotonic() - started <= REFERENCE_SCAN_SECONDS)
            if drawing.material and not measure:
                continue
            try:
                member = members[pdf.archive_index]
                if member.file_size > 64 * 1024 * 1024:
                    continue
                materials, scales = set(), set()
                cache = page_cache.setdefault(pdf.id, {})
                with pymupdf.open(stream=archive.read(member), filetype="pdf") as document:
                    for page in document:
                        words = page.get_text("words")
                        if not words:
                            continue
                        material = reference_material(words, page.rect.height)
                        if material:
                            materials.add(material)
                        scale = None
                        if measure:
                            if page.number not in cache:
                                cache[page.number] = reference_page_data(page, words)
                            scale = scale_from_reference_page(page, words, drawing.geometry, cache[page.number])
                        if scale:
                            scales.add(scale)
                results[drawing.id] = (
                    source,
                    materials.pop() if len(materials) == 1 else None,
                    scales.pop() if len(scales) == 1 else None,
                    None,
                )
            except (IndexError, OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                logger.warning("Could not verify DXF measurements against %s: %s", pdf.source_name, exc)

    counts = defaultdict(int)
    with SessionLocal.begin() as db:
        for drawing_id, (source, material, scale, reason) in results.items():
            drawing = db.get(Drawing, drawing_id)
            if not drawing:
                continue
            notes = list(drawing.review_flags or [])
            if reason and reason not in notes:
                notes.append(reason)
                counts["reference_exclusion"] += 1
            if not drawing.material and material:
                drawing.material = material
                notes.append(f"Info: Material specification read from {source}.")
                counts["reference_material"] += 1
            if scale and (drawing.scale_mm_per_unit is None or _has_assumed_scale(drawing)):
                drawing.scale_mm_per_unit, drawing.length_mm, drawing.width_mm = scale
                notes = [note for note in notes if not note.startswith((ASSUMED_DXF_SCALE_FLAG, "DXF drawing units are missing or unsupported;"))]
                notes.append(f"Info: DXF scale verified against two dimension lines in {source}.")
                counts["reference_scale"] += 1
            if notes != (drawing.review_flags or []):
                drawing.review_flags = notes
        if counts:
            db.query(NestingRun).filter(NestingRun.job_id == job_id, NestingRun.status == "complete").update(
                {"status": "stale"}, synchronize_session=False,
            )
    return dict(counts)


def repair_dxf_profiles(job_id, refresh_curves=False, *, drawing_ids=None):
    """Rebuild unconfirmed DXF contours from the retained upload."""
    import shutil
    import stat
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from app.extraction import VECTOR_CURVE_REVIEW, _dimension_from_geometry, extract_drawing

    topology_flags = ("Tiny endpoint gaps", "Open or invalid boundary", "Multiple separate closed outlines",
                      "Could not flatten a ", VECTOR_CURVE_REVIEW)
    repaired = 0
    with SessionLocal.begin() as db:
        job = db.get(Job, job_id)
        if not job or not job.archive_path or job.status in ("queued", "processing"):
            raise ValueError("A finished job with its original ZIP is required.")
        drawings = db.query(Drawing).filter_by(job_id=job_id, extension="dxf", review_confirmed=False)
        with zipfile.ZipFile(job.archive_path) as archive, TemporaryDirectory() as directory:
            members = archive.infolist()
            path = Path(directory) / "profile.dxf"
            for drawing in drawings:
                if drawing_ids is not None and drawing.id not in drawing_ids:
                    continue
                flags = drawing.review_flags or []
                has_topology_warning = any(flag.startswith(topology_flags[1:]) for flag in flags)
                if (drawing.archive_index is None or not drawing.geometry
                        or not (refresh_curves or has_topology_warning)):
                    continue
                member = members[drawing.archive_index]
                if stat.S_ISLNK(member.external_attr >> 16) or member.file_size > 64 * 1024 * 1024:
                    continue
                with archive.open(member) as source, path.open("wb") as target:
                    shutil.copyfileobj(source, target)
                extracted = extract_drawing(path, drawing.source_name, "dxf")
                if not extracted["geometry"]:
                    continue
                has_curve_data = any(part.get("contour_paths") for part in extracted["geometry"])
                if refresh_curves and not (has_topology_warning or has_curve_data or VECTOR_CURVE_REVIEW in extracted["review_flags"]):
                    continue
                if extracted["geometry"] == drawing.geometry:
                    continue
                drawing.geometry = extracted["geometry"]
                drawing.geometry_fingerprint = extracted["geometry_fingerprint"]
                drawing.preview_svg = extracted["preview_svg"]
                drawing.review_flags = [flag for flag in flags if not flag.startswith(topology_flags)] + [
                    flag for flag in extracted["review_flags"] if not flag.startswith(("DXF drawing units", ASSUMED_DXF_SCALE_FLAG))
                ]
                if drawing.scale_mm_per_unit is not None:
                    length, width = _dimension_from_geometry(drawing.geometry)
                    drawing.length_mm = length * drawing.scale_mm_per_unit
                    drawing.width_mm = width * drawing.scale_mm_per_unit
                repaired += 1
        if repaired:
            db.query(NestingRun).filter_by(job_id=job_id, status="complete").update(
                {"status": "stale"}, synchronize_session=False,
            )
    return {"profiles_rechecked": repaired, **refresh_dxf_references(job_id, drawing_ids=drawing_ids)}


if __name__ == "__main__":
    from argparse import ArgumentParser

    parser = ArgumentParser()
    parser.add_argument("job_id")
    parser.add_argument("recheck_before", nargs="?")
    parser.add_argument("--exclusions-only", action="store_true")
    parser.add_argument("--references-only", action="store_true")
    parser.add_argument("--repair-dxf-profiles", action="store_true")
    parser.add_argument("--refresh-dxf-curves", action="store_true")
    args = parser.parse_args()
    if args.repair_dxf_profiles or args.refresh_dxf_curves:
        from app.db import lock_storage

        with lock_storage():
            print(repair_dxf_profiles(args.job_id, refresh_curves=args.refresh_dxf_curves))
    elif args.references_only:
        print(refresh_dxf_references(args.job_id))
    else:
        print(refresh_job_metadata(args.job_id, args.recheck_before, args.exclusions_only))
