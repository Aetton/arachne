"""Golden image profile registry.

Profiles are human-facing names stored in PostgreSQL. They point at a Proxmox
VM ID and optionally a default target credential. Live node/storage/disk/hardware
facts are always discovered from Proxmox.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Integer, String, inspect

from database import Base, SessionLocal, engine


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
DEFAULT_OS_TAGS = ("redos8", "redos7", "windows", "astra-1.8")
_OS_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")


def is_windows_os(tag: str) -> bool:
    """Windows tags use WinRM; all other tags retain the SSH convention."""
    return str(tag or "").strip().lower().startswith("windows")


def utcnow():
    return datetime.now(timezone.utc)


class GoldenImageProfile(Base):
    __tablename__ = "golden_image_profiles"

    id = Column(Integer, primary_key=True)
    slug = Column(String(64), unique=True, nullable=False, index=True)
    label = Column(String(128), nullable=False)
    os = Column(String(32), nullable=False, index=True)
    backend = Column(String(32), default="proxmox", nullable=False)
    vm_id = Column(Integer, nullable=False) # Legacy Proxmox ID; 0 for UUID templates.
    template_id = Column(String(64), nullable=True)
    connection = Column(String(64), nullable=True)
    credentials_ref = Column(String(64), nullable=True, index=True)
    enabled = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


def ensure_schema() -> None:
    GoldenImageProfile.__table__.create(bind=engine, checkfirst=True)
    columns = {c["name"] for c in inspect(engine).get_columns("golden_image_profiles")}
    with engine.begin() as conn:
        for name in ("credentials_ref", "connection", "template_id"):
            if name not in columns:
                conn.exec_driver_sql(f"ALTER TABLE golden_image_profiles ADD COLUMN {name} VARCHAR(64)")


def validate_profile(*, slug: str, label: str, os_name: str, vm_id, backend: str = "proxmox") -> tuple[str, str, str, int]:
    slug = str(slug or "").strip().lower()
    label = str(label or "").strip()
    os_name = str(os_name or "").strip().lower()
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError("Profile key must contain only lowercase letters, digits, '.', '_' or '-'")
    if not label:
        raise ValueError("Profile name is required")
    if not _OS_TAG_RE.fullmatch(os_name):
        raise ValueError("OS family must be a tag of 1-32 lowercase letters, digits, dots, underscores or dashes")
    if backend == "ovirt":
        from uuid import UUID
        return slug, label, os_name, str(UUID(str(vm_id)))
    if backend != "proxmox":
        raise ValueError("Unsupported backend")
    try:
        parsed_vm_id = int(vm_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Choose a Proxmox template") from exc
    if parsed_vm_id <= 0:
        raise ValueError("Choose a Proxmox template")
    return slug, label, os_name, parsed_vm_id


def list_os_tags() -> list[str]:
    """Existing OS families plus built-in suggestions, without a new tags table."""
    ensure_schema()
    with SessionLocal() as db:
        existing = {
            str(os_name).strip().lower()
            for (os_name,) in db.query(GoldenImageProfile.os).distinct().all()
            if os_name
        }
    return sorted(existing | set(DEFAULT_OS_TAGS))


def get_profile(slug: str) -> dict | None:
    ensure_schema()
    db = SessionLocal()
    try:
        row = db.query(GoldenImageProfile).filter(
            GoldenImageProfile.slug == str(slug).strip().lower(),
            GoldenImageProfile.enabled.is_(True),
        ).first()
        if not row:
            return None
        return {
            "id": row.id,
            "slug": row.slug,
            "label": row.label,
            "os": row.os,
            "backend": row.backend,
            "vm_id": row.vm_id,
            "template_id": row.template_id or str(row.vm_id),
            "connection": row.connection or "",
            "credentials_ref": row.credentials_ref or "",
            "enabled": row.enabled,
        }
    finally:
        db.close()


def list_profiles() -> list[dict]:
    ensure_schema()
    db = SessionLocal()
    try:
        rows = db.query(GoldenImageProfile).order_by(GoldenImageProfile.label, GoldenImageProfile.slug).all()
        return [
            {
                "id": row.id,
                "slug": row.slug,
                "label": row.label,
                "os": row.os,
                "backend": row.backend,
                "vm_id": row.vm_id,
            "template_id": row.template_id or str(row.vm_id),
            "connection": row.connection or "",
                "credentials_ref": row.credentials_ref or "",
                "enabled": row.enabled,
            }
            for row in rows
        ]
    finally:
        db.close()


ensure_schema()
