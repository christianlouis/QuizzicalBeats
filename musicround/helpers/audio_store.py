"""Durable storage for generated and uploaded custom audio.

Custom intro/replay/outro audio, per-track hints and generated number
announcements are written below the application data directory. In a
Kubernetes deployment that directory is container-local: it is not shared
between replicas and it is gone after a restart or redeploy. Regenerating the
audio costs text-to-speech credits, so every such file is also copied to the
round artifact store when that store is S3. Reads restore a missing local copy
from the store before falling back to anything else.

With the filesystem backend the data directory is the durable volume, so the
helpers do nothing beyond the local file checks.
"""

from __future__ import annotations

import os

from flask import current_app

from musicround.helpers.paths import app_data_path

CUSTOM_AUDIO_PREFIX = "custom-audio"


def _object_store():
    """Return the S3 artifact store, or ``None`` when audio stays on disk."""
    if current_app.config.get("ROUND_ARTIFACT_STORAGE_BACKEND", "filesystem") != "s3":
        return None
    from musicround.helpers.storage_health import S3RoundArtifactStore

    return S3RoundArtifactStore()


def _clean_key(key: str) -> str:
    parts = [part for part in key.replace("\\", "/").split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError(f"Invalid custom audio key: {key!r}")
    return "/".join(parts)


def persist_audio_file(local_path: str, key: str) -> bool:
    """Copy ``local_path`` to the durable store under ``key``.

    Returns True when the file is durable (stored, or the backend is the
    filesystem). Failures are logged and reported as False so the caller can
    still use the freshly generated local file.
    """
    if not local_path or not os.path.exists(local_path):
        return False
    try:
        store = _object_store()
        if store is None:
            return True
        with open(local_path, "rb") as audio_file:
            store.put_custom_object(f"{CUSTOM_AUDIO_PREFIX}/{_clean_key(key)}", audio_file.read())
        return True
    except Exception as exc:
        current_app.logger.error("Could not persist custom audio %s: %s", key, exc)
        return False


def restore_audio_file(local_path: str, key: str) -> bool:
    """Make sure ``local_path`` exists, downloading it from the store if needed."""
    if not local_path:
        return False
    if os.path.exists(local_path):
        return True
    try:
        store = _object_store()
        if store is None:
            return False
        data = store.get_custom_object(f"{CUSTOM_AUDIO_PREFIX}/{_clean_key(key)}")
    except Exception as exc:
        current_app.logger.warning("Could not restore custom audio %s: %s", key, exc)
        return False
    if data is None:
        return False
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    tmp_path = f"{local_path}.part"
    with open(tmp_path, "wb") as audio_file:
        audio_file.write(data)
    os.replace(tmp_path, local_path)
    return True


def persist_data_audio(rel_path: str | None) -> bool:
    """Persist a file stored as a path relative to the data directory."""
    if not rel_path:
        return False
    return persist_audio_file(app_data_path(rel_path), f"data/{rel_path}")


def restore_data_audio(rel_path: str | None) -> str | None:
    """Return the local path of a data-relative audio file, restoring it if needed."""
    if not rel_path:
        return None
    local_path = app_data_path(rel_path)
    if restore_audio_file(local_path, f"data/{rel_path}"):
        return local_path
    return None
