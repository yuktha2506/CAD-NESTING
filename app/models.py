from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import relationship

from app.db import Base


def utcnow():
    return datetime.now(timezone.utc)


class Job(Base):
    __tablename__ = "jobs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name = Column(String(255), nullable=False)
    status = Column(String(32), nullable=False, default="queued")
    total_files = Column(Integer, nullable=False, default=0)
    processed_files = Column(Integer, nullable=False, default=0)
    failed_files = Column(Integer, nullable=False, default=0)
    unsupported_files = Column(Integer, nullable=False, default=0)
    pending_files = Column(Integer, nullable=False, default=0)
    archive_path = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    drawings = relationship("Drawing", back_populates="job", cascade="all, delete-orphan")
    nesting_runs = relationship("NestingRun", back_populates="job", cascade="all, delete-orphan")


class Drawing(Base):
    __tablename__ = "drawings"

    id = Column(String(36), primary_key=True)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    source_name = Column(Text, nullable=False)
    source_path = Column(Text, nullable=True)
    extension = Column(String(12), nullable=False)
    status = Column(String(24), nullable=False, default="pending")
    part_number = Column(String(255), nullable=True)
    component_name = Column(String(255), nullable=True)
    length_mm = Column(Float, nullable=True)
    width_mm = Column(Float, nullable=True)
    thickness_mm = Column(Float, nullable=True)
    quantity = Column(Integer, nullable=True)
    material = Column(String(255), nullable=True)
    units = Column(String(32), nullable=True)
    scale_mm_per_unit = Column(Float, nullable=True)
    geometry = Column(JSON, nullable=True)
    geometry_fingerprint = Column(String(64), nullable=True, index=True)
    review_flags = Column(JSON, nullable=False, default=list)
    review_confirmed = Column(Boolean, nullable=False, default=False)
    preview_svg = Column(Text, nullable=True)
    extraction_error = Column(Text, nullable=True)
    duplicate_of = Column(String(36), nullable=True)
    archive_index = Column(Integer, nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False, index=True)
    job = relationship("Job", back_populates="drawings")


class NestingRun(Base):
    __tablename__ = "nesting_runs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(24), nullable=False, default="complete")
    config = Column(JSON, nullable=False)
    layouts = Column(JSON, nullable=False)
    summary = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    job = relationship("Job", back_populates="nesting_runs")
