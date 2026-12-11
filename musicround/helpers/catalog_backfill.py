import time
from typing import Any, Dict
from flask import current_app

from musicround.models import db, Song
from musicround.helpers.metadata import get_deezer_track_metadata


def get_coverage() -> Dict[str, int]:
    """Returns coverage counts for the catalog."""
    total = Song.query.count()
    with_deezer = Song.query.filter(Song.deezer_id.isnot(None)).count()
    with_isrc = Song.query.filter(Song.isrc.isnot(None)).count()
    with_spotify = Song.query.filter(Song.spotify_id.isnot(None)).count()
    with_features = Song.query.filter(Song.danceability.isnot(None)).count()

    return {
        "total_songs": total,
        "with_deezer_id": with_deezer,
        "with_isrc": with_isrc,
        "with_spotify_id": with_spotify,
        "with_audio_features": with_features
    }


def _chunked_query(query, chunk_size, limit=None):
    """Yield chunks of songs using keyset pagination by ID."""
    last_id = 0
    processed = 0
    while True:
        if limit and processed >= limit:
            break

        current_chunk_size = chunk_size
        if limit:
            current_chunk_size = min(chunk_size, limit - processed)

        chunk = (
            query.filter(Song.id > last_id)
            .order_by(Song.id)
            .limit(current_chunk_size)
            .all()
        )
        if not chunk:
            break
        yield chunk
        processed += len(chunk)
        last_id = chunk[-1].id


def run_backfill(dry_run: bool = False, limit: int = None, chunk_size: int = 50,
                 sleep_sec: float = 0.1) -> Dict[str, Any]:
    """Backfill missing ISRCs and metadata from Deezer in batches.

    Args:
        dry_run: When true, roll back writes and report simulated coverage.
        limit: Optional maximum number of songs to process.
        chunk_size: Maximum number of songs handled per batch.
        sleep_sec: Delay between rate-limited external metadata calls.

    Returns:
        A dictionary containing coverage_before, coverage_after, and the
        processed/updated counters for stage A (Deezer ISRC and metadata).
    """
    app = current_app._get_current_object()

    coverage_before = get_coverage()

    result = {
        "coverage_before": coverage_before,
        "coverage_after": None,
        "stage_a": {"processed": 0, "updated": 0},
    }

    # --- Stage A: Deezer ISRC + missing metadata ---
    query_a = Song.query.filter(Song.deezer_id.isnot(None), Song.isrc.is_(None))
    album_cache = {}

    for chunk_idx, chunk in enumerate(_chunked_query(query_a, chunk_size, limit), 1):
        if not chunk:
            break

        updated_in_chunk = 0
        for song in chunk:
            if limit and result["stage_a"]["processed"] >= limit:
                break

            result["stage_a"]["processed"] += 1
            metadata = get_deezer_track_metadata(
                song.deezer_id,
                app=app,
                album_cache=album_cache)

            changed = False
            if metadata.get("isrc") and not song.isrc:
                song.isrc = metadata["isrc"]
                changed = True
            if metadata.get("popularity") is not None and song.popularity is None:
                song.popularity = metadata["popularity"]
                changed = True
            if metadata.get("year") and not song.year:
                try:
                    song.year = int(metadata["year"])
                    changed = True
                except (ValueError, TypeError):
                    pass
            if metadata.get("genre") and not song.genre:
                song.genre = metadata["genre"]
                changed = True

            if changed:
                updated_in_chunk += 1
                result["stage_a"]["updated"] += 1

            if sleep_sec > 0:
                time.sleep(sleep_sec)

        app.logger.info(
            f"Stage A chunk {chunk_idx} - {len(chunk)} songs, {updated_in_chunk} updated")
        if not dry_run:
            db.session.commit()
        else:
            db.session.rollback()

        if limit and result["stage_a"]["processed"] >= limit:
            break

    if dry_run:
        simulated_coverage = dict(coverage_before)
        simulated_coverage["with_isrc"] += result["stage_a"]["updated"]
        result["coverage_after"] = simulated_coverage
    else:
        result["coverage_after"] = get_coverage()

    return result
