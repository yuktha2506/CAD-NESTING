import logging
import stat
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import Lock
from uuid import uuid4

from sqlalchemy import func

from app.config import DRAWING_WORKERS, MAX_ARCHIVE_FILES, MAX_UNPACKED_BYTES, STORAGE_DIR
from app.db import SessionLocal
from app.drawing_worker import DrawingWorker
from app.extraction import unreadable_result
from app.job_metadata import refresh_job_metadata
from app.models import Drawing, Job

logger = logging.getLogger(__name__)
SUPPORTED = {".dxf", ".pdf"}
ACTIVE_JOB_STATUSES = ("queued", "processing")
INTERRUPTED = "Processing was interrupted when the app stopped."
drawing_writes = Lock()


def _archive_member_path(name):
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Unsafe or empty ZIP member path.")
    if ":" in path.parts[0]:
        raise ValueError("Drive-qualified ZIP member path is not allowed.")
    return normalized


def _refresh_counts(db, job):
    rows = db.query(Drawing.status, func.count(Drawing.id)).filter(Drawing.job_id == job.id).group_by(Drawing.status).all()
    counts = dict(rows)
    job.total_files = sum(counts.values())
    job.processed_files = counts.get("processed", 0) + counts.get("review", 0)
    job.failed_files = counts.get("failed", 0)
    job.unsupported_files = counts.get("unsupported", 0)
    job.pending_files = counts.get("pending", 0) + counts.get("processing", 0)


def _set_extraction(result, drawing):
    for key in (
        "part_number", "component_name", "length_mm", "width_mm", "thickness_mm",
        "quantity", "material", "units", "scale_mm_per_unit", "geometry",
        "geometry_fingerprint", "review_flags", "preview_svg", "status",
    ):
        setattr(drawing, key, result.get(key))
    drawing.extraction_error = None


def _finish_job_if_ready(db, job, finalize=True):
    db.flush()
    _refresh_counts(db, job)
    if finalize and not job.pending_files:
        job.status = "complete_with_errors" if job.failed_files or job.unsupported_files else "complete"
    db.commit()


def queue_job_files(job_id):
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    db = SessionLocal()
    try:
        job = db.get(Job, job_id)
        if not job:
            logger.error("Job %s was not found", job_id)
            return []
        job.status = "processing"
        job.error = None
        db.commit()
        archive_path = Path(job.archive_path) if job.archive_path else None
        if archive_path is None or not archive_path.is_file():
            raise FileNotFoundError("Uploaded ZIP archive is unavailable.")

        with zipfile.ZipFile(archive_path) as archive:
            all_members = archive.infolist()
            members = [(index, info) for index, info in enumerate(all_members) if not info.is_dir()]
            if len(members) > MAX_ARCHIVE_FILES:
                raise ValueError(f"ZIP contains {len(members)} files; the configured limit is {MAX_ARCHIVE_FILES}.")
            unpacked_bytes = sum(info.file_size for _, info in members)
            if unpacked_bytes > MAX_UNPACKED_BYTES:
                raise ValueError(f"ZIP expands to {unpacked_bytes} bytes; the configured limit is {MAX_UNPACKED_BYTES} bytes.")
            job.total_files = len(members)
            tasks = []
            for archive_index, info in members:
                original_name = info.filename.replace("\\", "/")
                extension = Path(original_name).suffix.lower()
                drawing = Drawing(
                    id=str(uuid4()),
                    job_id=job_id,
                    source_name=original_name,
                    extension=extension.lstrip(".")[:12] or "unknown",
                    status="pending",
                    archive_index=archive_index,
                    review_flags=[],
                )
                db.add(drawing)

                unix_mode = info.external_attr >> 16
                if stat.S_ISLNK(unix_mode):
                    drawing.status = "review"
                    drawing.review_flags = ["Skipped a symbolic link inside the ZIP archive; add this drawing manually if needed."]
                elif extension not in SUPPORTED:
                    drawing.status = "unsupported"
                    drawing.extraction_error = f"Unsupported file type: {extension or '(no extension)'}."
                else:
                    try:
                        _archive_member_path(info.filename)
                        target_dir = STORAGE_DIR / "jobs" / job_id / "files"
                        target_dir.mkdir(parents=True, exist_ok=True)
                        target = target_dir / f"{drawing.id}{extension}"
                        drawing.source_path = str(target)
                        tasks.append((drawing.id, archive_index))
                    except (OSError, ValueError) as exc:
                        drawing.status = "review"
                        drawing.review_flags = [f"Could not unpack this drawing from the ZIP archive ({exc}). Add it manually if needed."]
            db.flush()
            _refresh_counts(db, job)
            if not tasks:
                job.status = "complete_with_errors" if job.failed_files or job.unsupported_files else "complete"
            db.commit()
            return tasks
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        db.rollback()
        job = db.get(Job, job_id)
        if job:
            job.status = "failed"
            job.error = str(exc)
            db.commit()
        logger.exception("Job-level processing failed for %s", job_id)
    except Exception as exc:
        db.rollback()
        job = db.get(Job, job_id)
        if job:
            job.status = "failed"
            job.error = f"Unexpected processing failure: {exc}"
            db.commit()
        logger.exception("Unexpected job-level processing failure for %s", job_id)
    finally:
        db.close()
    return []


def _process_drawing(job_id, drawing_id, worker, archive=None):
    with SessionLocal() as db:
        with drawing_writes:
            job = db.get(Job, job_id)
            drawing = db.query(Drawing).filter(Drawing.id == drawing_id, Drawing.job_id == job_id).first()
            if not job or not drawing or drawing.status not in ("pending", "processing"):
                return
            target = Path(drawing.source_path) if drawing.source_path else (
                STORAGE_DIR / "jobs" / job_id / "files" / f"{drawing.id}.{drawing.extension}"
            )
            drawing.source_path = str(target)
            drawing.status = "processing"
            db.commit()
        error = None
        result = None
        try:
            if archive is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                info = archive.infolist()[drawing.archive_index]
                written = 0
                with archive.open(info, "r") as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.file_size or written > MAX_UNPACKED_BYTES:
                            raise ValueError("ZIP entry exceeded its declared or configured uncompressed size.")
                        output.write(chunk)
            try:
                result = worker.extract(target, drawing.source_name, drawing.extension)
            except TimeoutError:
                logger.warning("%s timed out; retrying once with a longer limit", drawing.source_name)
                with DrawingWorker(timeout=worker.timeout * 4) as slow_worker:
                    result = slow_worker.extract(target, drawing.source_name, drawing.extension)
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            logger.exception("Could not process %s from job %s", drawing.source_name, job_id)
            # Never lose a drawing: list it for manual review with the reason.
            result = unreadable_result(drawing.source_name, error)
        with drawing_writes:
            if result is not None:
                _set_extraction(result, drawing)
            else:
                drawing.status = "failed"
                drawing.extraction_error = error
            if result and drawing.geometry_fingerprint:
                duplicate = (
                    db.query(Drawing)
                    .filter(
                        Drawing.job_id == job_id,
                        Drawing.geometry_fingerprint == drawing.geometry_fingerprint,
                        Drawing.id != drawing.id,
                    )
                    .first()
                )
                if duplicate:
                    drawing.duplicate_of = duplicate.id
                    drawing.review_flags = list(drawing.review_flags or []) + [
                        f"Duplicate geometry of {duplicate.part_number or duplicate.source_name}."
                    ]
                    drawing.status = "review"
            if drawing.status != "failed":
                try:
                    target.unlink(missing_ok=True)
                    drawing.source_path = None
                except OSError:
                    logger.warning("Could not remove temporary drawing %s", target, exc_info=True)
            db.refresh(job)
            _finish_job_if_ready(db, job, finalize=False)


def _process_drawings(job_id, tasks, archive_path):
    if not tasks:
        return
    pending = iter(tasks)
    dispatch_lock = Lock()

    def process_next():
        with DrawingWorker() as worker:
            while True:
                with dispatch_lock:
                    task = next(pending, None)
                if task is None:
                    return
                drawing_id, from_archive = task
                _process_drawing(job_id, drawing_id, worker, archive if from_archive else None)

    workers = min(DRAWING_WORKERS, len(tasks))
    archive = zipfile.ZipFile(archive_path) if archive_path else None
    try:
        if workers == 1:
            process_next()
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(process_next) for _ in range(workers)]
                for future in futures:
                    future.result()
    finally:
        if archive is not None:
            archive.close()
    try:
        refresh_job_metadata(job_id)
    except (OSError, zipfile.BadZipFile):
        logger.exception("Could not scan the source archive for drawing metadata in job %s", job_id)
    with SessionLocal() as db:
        _finish_job_if_ready(db, db.get(Job, job_id))


def _fail_interrupted_job(db, job, error):
    pending = db.query(Drawing).filter(
        Drawing.job_id == job.id, Drawing.status.in_(("pending", "processing")),
    ).all()
    for drawing in pending:
        drawing.status = "failed"
        drawing.extraction_error = INTERRUPTED
    db.flush()
    _refresh_counts(db, job)
    job.status = "complete_with_errors" if job.total_files else "failed"
    job.error = error


def recover_interrupted_jobs():
    with SessionLocal.begin() as db:
        for job in db.query(Job).filter(Job.status.in_(ACTIVE_JOB_STATUSES)):
            _fail_interrupted_job(db, job, INTERRUPTED)


def run_local_job(operation, job_id):
    try:
        operation(job_id)
    except Exception as exc:
        logger.exception("Background processing failed for %s", job_id)
        with SessionLocal.begin() as db:
            job = db.get(Job, job_id)
            if job:
                _fail_interrupted_job(db, job, f"Processing stopped: {exc}")


def process_job(job_id):
    tasks = queue_job_files(job_id)
    if not tasks:
        return
    with SessionLocal() as db:
        archive_path = db.get(Job, job_id).archive_path
    _process_drawings(job_id, [(drawing_id, True) for drawing_id, _ in tasks], archive_path)


def retryable_drawings(db, job):
    archive_available = bool(job.archive_path and Path(job.archive_path).is_file())
    return [
        drawing for drawing in db.query(Drawing).filter(Drawing.job_id == job.id, Drawing.status == "failed")
        if drawing.source_path and (
            Path(drawing.source_path).is_file() or (archive_available and drawing.archive_index is not None)
        )
    ]


def retry_failed_drawings(job_id):
    db = SessionLocal()
    try:
        job = db.get(Job, job_id)
        if not job:
            raise ValueError(f"Job {job_id} was not found.")
        archive_path = job.archive_path if job.archive_path and Path(job.archive_path).is_file() else None
        retryable = retryable_drawings(db, job)
        if not retryable:
            raise ValueError("There are no failed drawings with retained source files to retry.")
        job.status = "processing"
        job.error = None
        from_archive = {
            drawing.id for drawing in retryable
            if archive_path and drawing.archive_index is not None and (
                drawing.extraction_error == INTERRUPTED or not Path(drawing.source_path).is_file()
            )
        }
        for drawing in retryable:
            drawing.status = "pending"
            drawing.extraction_error = None
        _finish_job_if_ready(db, job)
        tasks = [(drawing.id, drawing.id in from_archive) for drawing in retryable]
        _process_drawings(job_id, tasks, archive_path if from_archive else None)
        return len(retryable)
    finally:
        db.close()
