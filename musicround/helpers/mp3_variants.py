"""Smaller-bitrate copies of a round MP3 (192 and 128 kbit/s) for mail delivery.

The round MP3 itself is always encoded at ``ROUND_MP3_BITRATE`` (320k). Mail
providers cap message size (Postmark: 10 MB after base64), so every generated
round also gets 192k and 128k copies, stored next to the original, and mails
pick the best copy that fits. Copies are built from the 320k master with
ffmpeg; a missing copy is rebuilt on demand.
"""

from __future__ import annotations

import os
import subprocess
import tempfile

from flask import current_app

from musicround.helpers.storage_health import round_artifact_store, round_mp3_dir

MASTER_KBPS = 320
VARIANT_KBPS = (192, 128)


def variant_name(round_id: int, kbps: int) -> str:
    return f"mp3-variants/round_{round_id}_{kbps}k.mp3"


def _filesystem_path(round_id: int, kbps: int) -> str:
    return os.path.join(round_mp3_dir(), "variants", f"round_{round_id}_{kbps}k.mp3")


def _store_variant(round_id: int, kbps: int, data: bytes) -> None:
    store = round_artifact_store()
    if hasattr(store, "put_custom_object"):
        store.put_custom_object(variant_name(round_id, kbps), data)
        return
    path = _filesystem_path(round_id, kbps)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _load_variant(round_id: int, kbps: int) -> bytes | None:
    store = round_artifact_store()
    if hasattr(store, "get_custom_object"):
        return store.get_custom_object(variant_name(round_id, kbps))
    path = _filesystem_path(round_id, kbps)
    if not os.path.exists(path):
        return None
    with open(path, "rb") as handle:
        return handle.read()


def _delete_variant(round_id: int, kbps: int) -> None:
    store = round_artifact_store()
    if hasattr(store, "custom_key"):
        store.client.delete_object(Bucket=store.bucket, Key=store.custom_key(variant_name(round_id, kbps)))
        return
    path = _filesystem_path(round_id, kbps)
    if os.path.exists(path):
        os.remove(path)


def transcode(master: bytes, kbps: int) -> bytes:
    """Re-encode MP3 bytes at a constant bitrate with ffmpeg/LAME."""
    with tempfile.TemporaryDirectory() as tmp:
        source = os.path.join(tmp, "in.mp3")
        target = os.path.join(tmp, "out.mp3")
        with open(source, "wb") as handle:
            handle.write(master)
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", source,
             "-codec:a", "libmp3lame", "-b:a", f"{kbps}k", "-compression_level", "0", target],
            check=True, timeout=300, capture_output=True,
        )
        with open(target, "rb") as handle:
            return handle.read()


def build_variants(round_id: int, master: bytes) -> dict[int, int]:
    """Encode and store every smaller copy; returns ``{kbps: bytes}``.

    Old copies are removed first, so a failed encode never leaves a copy of a
    previous version of the round behind.
    """
    for kbps in VARIANT_KBPS:
        try:
            _delete_variant(round_id, kbps)
        except Exception:
            current_app.logger.warning("Could not remove old %sk copy of round %s", kbps, round_id, exc_info=True)
    sizes = {}
    for kbps in VARIANT_KBPS:
        data = transcode(master, kbps)
        _store_variant(round_id, kbps, data)
        sizes[kbps] = len(data)
    return sizes


def variant_bytes(round_id: int, kbps: int, master: bytes | None = None) -> bytes:
    """Return a stored copy, building it from the master when it is missing."""
    if kbps == MASTER_KBPS:
        return master if master is not None else round_artifact_store().read_bytes("mp3", round_id)
    data = _load_variant(round_id, kbps)
    if data is None:
        if master is None:
            master = round_artifact_store().read_bytes("mp3", round_id)
        data = transcode(master, kbps)
        try:
            _store_variant(round_id, kbps, data)
        except Exception:
            current_app.logger.warning("Could not store %sk copy of round %s", kbps, round_id, exc_info=True)
    return data


def best_for_budget(round_id: int, budget_bytes: int, master: bytes | None = None):
    """Return ``(kbps, data)`` of the best copy within ``budget_bytes``.

    Falls back to the smallest copy (the mail then links it) when none fits.
    """
    last = None
    for kbps in (MASTER_KBPS, *VARIANT_KBPS):
        try:
            data = variant_bytes(round_id, kbps, master)
        except Exception:
            current_app.logger.warning("No %sk copy for round %s", kbps, round_id, exc_info=True)
            continue
        if kbps == MASTER_KBPS and master is None:
            master = data
        last = (kbps, data)
        if len(data) <= budget_bytes:
            return last
    return last
