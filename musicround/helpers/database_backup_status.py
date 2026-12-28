"""Check that native PostgreSQL backups really exist in object storage.

CloudNativePG/barman writes one folder per base backup:
``<prefix>/base/<backup id>/backup.info``. The bucket and credentials are the
ones already configured for round artifacts, so no extra secret is needed.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from flask import current_app

logger = logging.getLogger(__name__)

DEFAULT_MAX_AGE_HOURS = 36
# A running or failed upload can sit on top of the newest usable backup.
MAX_BACKUPS_TO_INSPECT = 5


def _backup_s3_client():
    """Return an S3 client that gives up quickly when the storage is down."""
    from musicround.helpers.storage_health import _s3_client

    return _s3_client(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2})


def _is_completed(backup_info: str) -> bool:
    """Return whether a barman ``backup.info`` describes a finished backup."""
    return any(
        line.partition("=")[0].strip() == "status"
        and line.partition("=")[2].strip() == "DONE"
        for line in backup_info.splitlines()
    )


def _latest_completed_backup(client, bucket: str, base: str) -> tuple[str, datetime] | None:
    """Return the id and completion time of the newest finished base backup."""
    folders: list[str] = []
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=base, Delimiter="/"
    ):
        folders.extend(item["Prefix"] for item in page.get("CommonPrefixes") or [])

    # Backup ids are UTC timestamps (20261228T020001), so names sort by age.
    for folder in sorted(folders, reverse=True)[:MAX_BACKUPS_TO_INSPECT]:
        try:
            info = client.get_object(Bucket=bucket, Key=f"{folder}backup.info")
        except client.exceptions.NoSuchKey:
            continue
        if _is_completed(info["Body"].read().decode("utf-8", "replace")):
            return folder[len(base):].rstrip("/"), info["LastModified"]
    return None


def external_database_backup_status(now: datetime | None = None) -> dict[str, Any]:
    """Report whether a recent native database backup exists.

    Returns:
        Dictionary with ``configured``, ``ok``, ``latest_backup``,
        ``completed_at``, ``max_age_hours`` and, when not ok, ``error``.
        Never contains credentials.
    """
    prefix = (current_app.config.get("DATABASE_BACKUP_S3_PREFIX") or "").strip().strip("/")
    max_age = current_app.config.get("DATABASE_BACKUP_MAX_AGE_HOURS") or DEFAULT_MAX_AGE_HOURS
    result: dict[str, Any] = {
        "configured": bool(prefix),
        "ok": False,
        "latest_backup": None,
        "completed_at": None,
        "max_age_hours": max_age,
        "error": None,
    }
    if not prefix:
        return result

    bucket = (current_app.config.get("ROUND_ARTIFACT_S3_BUCKET") or "").strip()
    if not bucket:
        result["error"] = "ROUND_ARTIFACT_S3_BUCKET is not set, so backups cannot be checked."
        return result

    try:
        latest = _latest_completed_backup(_backup_s3_client(), bucket, f"{prefix}/base/")
    except Exception as exc:
        logger.warning("Database backup check failed: %s", type(exc).__name__)
        result["error"] = f"The backup storage could not be read ({type(exc).__name__})."
        return result

    if latest is None:
        result["error"] = "No completed database backup was found in the backup storage."
        return result

    backup_id, completed_at = latest
    result["latest_backup"] = backup_id
    result["completed_at"] = completed_at.isoformat(timespec="seconds")
    if (now or datetime.now(timezone.utc)) - completed_at > timedelta(hours=max_age):
        result["error"] = (
            f"The newest completed database backup ({backup_id}) is older than {max_age} hours."
        )
        return result

    result["ok"] = True
    return result
