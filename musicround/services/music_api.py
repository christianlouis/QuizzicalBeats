"""Versioned music API service layer (contract ``v1``).

This module is the single source of truth for the payloads that external
clients such as Quizarium consume. Both the REST blueprint
(:mod:`musicround.routes.api_v1`) and the MCP tools in
:mod:`musicround.mcp_server` call these functions, so the HTTP and MCP
surfaces can never drift apart.

Licensing rule baked into the contract: external payloads carry metadata and
streaming links only. Preview URLs and generated MP3 files are not part of the
public song shape; the snippet MP3 is served separately and only for
authenticated own use (see :func:`round_audio_path`).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from functools import lru_cache
from datetime import datetime, timezone
from typing import Any

from flask import current_app

from musicround.helpers.storage_health import (
    require_round_artifact_storage,
    round_mp3_path,
    round_pdf_path,
)
from musicround.models import Round, RoundPlaylist, Song, db
from musicround.services import automation
from musicround.services.automation import AutomationError

API_VERSION = "1.0"
"""Contract version. Bump the minor part for additive changes, the major for breaking ones."""

CATALOG_SCOPES = ("all", "sent_rounds")
CATALOG_MAX_LIMIT = 1000
CATALOG_DEFAULT_LIMIT = 500
SEARCH_MAX_LIMIT = 100
ROUND_TYPES = ("random", "genre", "decade", "tag", "manual")

_TRACK_URLS = {
    "spotify": "https://open.spotify.com/track/",
    "deezer": "https://www.deezer.com/track/",
}
_PLAYLIST_URLS = {
    "spotify": "https://open.spotify.com/playlist/",
    "deezer": "https://www.deezer.com/playlist/",
}


OPENAPI_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "contracts", "music-api-v1.openapi.json"
)


@lru_cache(maxsize=1)
def openapi_document() -> dict[str, Any]:
    """Return the OpenAPI 3.1 contract shipped with the package."""
    with open(OPENAPI_PATH, encoding="utf-8") as handle:
        return json.load(handle)


class MusicApiError(ValueError):
    """A client error in a v1 request, mapped to HTTP 4xx by the REST layer."""

    def __init__(self, message: str, *, code: str = "invalid_request", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _has_preview(song: Song) -> bool:
    return bool(
        song.preview_url
        or song.spotify_preview_url
        or song.deezer_preview_url
        or song.apple_preview_url
        or song.youtube_preview_url
    )


def _id_or_none(value: Any) -> str | None:
    """Provider IDs are always strings in v1 (Deezer stores integers internally)."""
    return None if value in (None, "") else str(value)


def track_links(song: Song) -> dict[str, str]:
    """Return public streaming links for one song (no audio, only provider pages)."""
    links = {}
    if song.spotify_id:
        links["spotify"] = _TRACK_URLS["spotify"] + str(song.spotify_id)
    if song.deezer_id:
        links["deezer"] = _TRACK_URLS["deezer"] + str(song.deezer_id)
    return links


def public_song(song: Song) -> dict[str, Any]:
    """Serialize a song in the stable v1 ``Song`` shape.

    The shape is additive-only within major version 1: fields may be added,
    never renamed or removed. ``preview_url`` is intentionally absent.
    """
    return {
        "id": song.id,
        "artist": song.artist,
        "title": song.title,
        "album": song.album_name,
        "year": song.year,
        "genre": song.genre,
        "isrc": song.isrc,
        "spotify_id": _id_or_none(song.spotify_id),
        "deezer_id": _id_or_none(song.deezer_id),
        "cover_url": song.cover_url,
        "has_preview": _has_preview(song),
        "tags": sorted(tag.name for tag in song.tags if tag.name),
        "links": track_links(song),
    }


def _bounded(value: Any, name: str, default: int, minimum: int, maximum: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise MusicApiError(f"{name} must be an integer.") from exc
    if number < minimum or number > maximum:
        raise MusicApiError(f"{name} must be between {minimum} and {maximum}.")
    return number


def search_songs(
    query: str | None = None,
    *,
    artist: str | None = None,
    title: str | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    tags: list[str] | None = None,
    limit: Any = 20,
    offset: Any = 0,
) -> dict[str, Any]:
    """Search the catalog and return v1 ``SongSearchResult``.

    Backed by :func:`automation.find_songs`, the same search the MCP
    ``find_songs`` tool uses, so ranking is identical on both surfaces.
    """
    limit = _bounded(limit, "limit", 20, 1, SEARCH_MAX_LIMIT)
    offset = _bounded(offset, "offset", 0, 0, 1_000_000)
    try:
        result = automation.find_songs(
            query=(query or "").strip() or None,
            artist=artist or None,
            title=title or None,
            year_min=year_min,
            year_max=year_max,
            tags=tags or None,
            limit=limit,
            offset=offset,
        )
    except AutomationError as exc:
        raise MusicApiError(str(exc)) from exc
    ids = [row["id"] for row in result.get("songs", [])]
    rows = Song.query.filter(Song.id.in_(ids)).all() if ids else []
    songs_by_id = {song.id: song for song in rows}
    songs = [public_song(songs_by_id[song_id]) for song_id in ids if song_id in songs_by_id]
    return {
        "api_version": API_VERSION,
        "query": (query or "").strip(),
        "total": result.get("total", len(songs)),
        "limit": limit,
        "offset": offset,
        "songs": songs,
    }


def _sent_round_song_ids() -> set[int]:
    ids: set[int] = set()
    for (raw,) in db.session.query(Round.songs).filter(Round.review_status == "sent").all():
        for part in (raw or "").split(","):
            part = part.strip()
            if part.isdigit():
                ids.add(int(part))
    return ids


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    if not str(cursor).isdigit():
        raise MusicApiError("cursor is invalid; pass the next_cursor value unchanged.")
    return int(cursor)


def catalog_page(
    scope: str = "all", cursor: str | None = None, limit: Any = None
) -> dict[str, Any]:
    """Return one page of the v1 catalog export (``CatalogPage``).

    Pages are ordered by song id and keyed by an opaque ``cursor``, so a
    client can resume an export even while songs are being added. Pass
    ``next_cursor`` back until it is ``null``.

    Args:
        scope: ``all`` for the whole catalog or ``sent_rounds`` for songs that
            appear in rounds marked as sent (the semantics of Quizarium's old
            snapshot file).
        cursor: The ``next_cursor`` from the previous page, or ``None``.
        limit: Page size, 1..1000 (default 500).
    """
    scope = (scope or "all").strip().lower()
    if scope not in CATALOG_SCOPES:
        raise MusicApiError(f"scope must be one of: {', '.join(CATALOG_SCOPES)}.")
    limit = _bounded(limit, "limit", CATALOG_DEFAULT_LIMIT, 1, CATALOG_MAX_LIMIT)
    after_id = _decode_cursor(cursor)

    query = Song.query
    if scope == "sent_rounds":
        ids = _sent_round_song_ids()
        if not ids:
            query = query.filter(db.false())
        else:
            query = query.filter(Song.id.in_(ids))
    total = query.count()
    rows = query.filter(Song.id > after_id).order_by(Song.id.asc()).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    songs = [public_song(song) for song in rows]
    return {
        "api_version": API_VERSION,
        "scope": scope,
        "total": total,
        "limit": limit,
        "cursor": cursor or None,
        "next_cursor": str(rows[-1].id) if has_more and rows else None,
        "exported_at": _iso(datetime.utcnow()),
        "rows": songs,
    }


def payload_etag(payload: dict[str, Any], *, ignore: tuple[str, ...] = ("exported_at",)) -> str:
    """Return a strong ETag over the stable parts of a payload."""
    stable = {key: value for key, value in payload.items() if key not in ignore}
    digest = hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    return f'"v1-{digest[:32]}"'


def _round_or_404(round_id: int) -> Round:
    round_obj = db.session.get(Round, round_id)
    if round_obj is None:
        raise MusicApiError("Round not found.", code="not_found", status=404)
    return round_obj


def round_playlist_links(round_obj: Round) -> list[dict[str, Any]]:
    """Return ready streaming playlists exported for a round."""
    rows = (
        RoundPlaylist.query.filter_by(round_id=round_obj.id, status="ready")
        .order_by(RoundPlaylist.id.asc())
        .all()
    )
    return [
        {"provider": row.provider, "playlist_id": row.playlist_id,
         "url": _PLAYLIST_URLS[row.provider] + row.playlist_id}
        for row in rows
        if row.playlist_id and row.provider in _PLAYLIST_URLS
    ]


def public_round(round_obj: Round) -> dict[str, Any]:
    """Serialize a round in the v1 ``MusicRound`` shape (metadata and links only)."""
    songs = automation._ordered_round_songs(round_obj)
    tracks = []
    for position, song in enumerate(songs, start=1):
        tracks.append(dict(public_song(song), position=position))
    return {
        "id": round_obj.id,
        "name": round_obj.name,
        "round_type": round_obj.round_type,
        "criteria": round_obj.round_criteria_used,
        "review_status": round_obj.review_status,
        "created_at": _iso(round_obj.created_at),
        "updated_at": _iso(round_obj.updated_at),
        "audio_available": bool(round_obj.mp3_generated)
        and os.path.exists(round_mp3_path(round_obj.id)),
        "tracks": tracks,
        "playlists": round_playlist_links(round_obj),
    }


def get_round(round_id: int) -> dict[str, Any]:
    """Return ``{"api_version", "round"}`` for one saved round."""
    return {"api_version": API_VERSION, "round": public_round(_round_or_404(round_id))}


def get_round_playlist(round_id: int) -> dict[str, Any]:
    """Return the playlist links and per-track links for a round."""
    round_obj = _round_or_404(round_id)
    data = public_round(round_obj)
    return {
        "api_version": API_VERSION,
        "round_id": round_obj.id,
        "playlists": data["playlists"],
        "tracks": [
            {"position": track["position"], "artist": track["artist"],
             "title": track["title"], "links": track["links"]}
            for track in data["tracks"]
        ],
    }


def build_round(
    *,
    name: str | None = None,
    round_type: str = "random",
    count: Any = 8,
    criteria: str | None = None,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Build and persist a music round, returning ``{"api_version", "round"}``.

    Backed by :func:`automation.create_round`, the same code path as the MCP
    ``compile_round`` tool. Rounds built through the API have no owner and
    ``private`` visibility; they appear in the Quizzical Beats UI for admins.
    """
    round_type = (round_type or "random").strip().lower()
    if round_type not in ROUND_TYPES:
        raise MusicApiError(f"round_type must be one of: {', '.join(ROUND_TYPES)}.")
    count = _bounded(count, "count", 8, 1, 50)
    if song_ids is not None:
        if not isinstance(song_ids, list) or not all(isinstance(i, int) for i in song_ids):
            raise MusicApiError("song_ids must be a list of integers.")
        round_type = "manual"
    if name is not None and not isinstance(name, str):
        raise MusicApiError("name must be a string.")
    try:
        result = automation.create_round(
            name=(name or "").strip()[:200] or None,
            round_type=round_type,
            count=count,
            criteria=criteria,
            song_ids=song_ids,
            visibility="private",
        )
    except AutomationError as exc:
        raise MusicApiError(str(exc), code="unprocessable", status=422) from exc
    return get_round(result["round"]["id"])


def round_audio_path(round_id: int) -> str:
    """Return the generated snippet MP3 path for authenticated own use.

    Raises ``MusicApiError`` (404) when the round or its MP3 does not exist.
    """
    _round_or_404(round_id)
    path = round_mp3_path(round_id)
    if not os.path.exists(path):
        with _AUDIO_LOCK:
            generating = round_id in _AUDIO_GENERATING
            failure = _AUDIO_FAILED.get(round_id)
        if generating:
            raise MusicApiError("The MP3 for this round is being generated.", code="generating",
                                status=409)
        if failure:
            raise MusicApiError(f"MP3 generation failed: {failure}", code="generation_failed",
                                status=502)
        raise MusicApiError("No MP3 has been generated for this round.", code="not_found",
                            status=404)
    return path


# MP3 generation started over the API runs in a background thread of this process, because
# rendering eight previews with announcements takes longer than a proxied request may stay open.
_AUDIO_LOCK = threading.Lock()
_AUDIO_GENERATING: dict[int, float] = {}
_AUDIO_FAILED: dict[int, str] = {}
_AUDIO_STALE_SECONDS = 15 * 60


def _run_in_background(app, work) -> None:
    """Run ``work`` in a daemon thread with an application context (patched in tests)."""
    def target():
        with app.app_context():
            work()
    threading.Thread(target=target, name="round-mp3-api", daemon=True).start()


def _mp3_producer_id() -> int:
    """Return the user whose intro/outro voice API-generated MP3s use.

    ``MUSIC_API_MP3_USER_ID`` picks the account; otherwise the first admin is used.
    """
    from musicround.models import User

    configured = current_app.config.get("MUSIC_API_MP3_USER_ID")
    if configured:
        try:
            user = db.session.get(User, int(configured))
        except (TypeError, ValueError):
            user = None
        if user is not None:
            return user.id
    admin = User.query.filter_by(is_admin=True).order_by(User.id).first()
    if admin is None:
        raise MusicApiError("No account is configured to produce MP3s.", code="no_producer",
                            status=503)
    return admin.id


def start_round_audio(round_id: int, *, force: bool = False) -> dict[str, Any]:
    """Start generating the snippet MP3 of a round unless it exists or is already running.

    Returns ``{"round_id", "status"}`` with status ``ready`` (MP3 exists) or ``generating``.
    Poll ``GET /rounds/{id}/audio``: 409 ``generating`` while it runs, 502
    ``generation_failed`` after a failure, 200 with the MP3 once done.
    """
    _round_or_404(round_id)
    path = round_mp3_path(round_id)
    if not force and os.path.exists(path):
        return {"round_id": round_id, "status": "ready"}
    now = time.time()
    with _AUDIO_LOCK:
        started = _AUDIO_GENERATING.get(round_id)
        if started and now - started < _AUDIO_STALE_SECONDS:
            return {"round_id": round_id, "status": "generating"}
    user_id = _mp3_producer_id()
    try:
        # Creates the mp3/ and pdf/ folders a fresh pod does not have yet (with the S3 backend
        # these are the render cache folders below ROUND_ARTIFACT_CACHE_DIR).
        require_round_artifact_storage(include_mp3=True, include_pdf=True, create=True)
        for kind_path in (path, round_pdf_path(round_id)):
            os.makedirs(os.path.dirname(kind_path), exist_ok=True)
    except (RuntimeError, OSError) as exc:
        raise MusicApiError("Round artifact storage is not available.", code="storage_unavailable",
                            status=503) from exc
    with _AUDIO_LOCK:
        _AUDIO_GENERATING[round_id] = now
        _AUDIO_FAILED.pop(round_id, None)

    def work():
        try:
            automation.generate_round_mp3(round_id, user_id=user_id, force_regenerate=True)
        except Exception as exc:  # noqa: BLE001 - reported to the polling client
            current_app.logger.error("API MP3 generation for round %s failed: %s", round_id, exc)
            with _AUDIO_LOCK:
                _AUDIO_FAILED[round_id] = str(exc)[:300]
        finally:
            db.session.remove()
            with _AUDIO_LOCK:
                _AUDIO_GENERATING.pop(round_id, None)

    _run_in_background(current_app._get_current_object(), work)
    return {"round_id": round_id, "status": "generating"}
