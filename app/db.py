import os
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import STORAGE_DIR

engine = create_engine(URL.create("sqlite", database=str(STORAGE_DIR / "cad_nesting.db")))
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


@contextmanager
def lock_storage():
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    # Keep the file in place so all processes lock the same file, even after a restart.
    with (STORAGE_DIR / "server.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("This storage folder is already in use. Open the running CAD Nesting Studio server.") from exc
        yield


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
