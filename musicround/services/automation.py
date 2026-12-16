"""Automation services used by the MCP server and agent workflows."""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse
import csv
import json
import math
import secrets
import tempfile
import hashlib
from html import unescape
from io import StringIO
from copy import deepcopy
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import RLock
from time import monotonic, sleep
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from werkzeug.utils import secure_filename
from flask import current_app, has_app_context, has_request_context, url_for
from flask_login import login_user, logout_user
from pydub import AudioSegment
from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload

from musicround import db
from musicround.helpers.database_config import (
    bool_from_config,
    database_cutover_plan,
    database_summary,
    database_uri_overrides_postgres_env,
    is_legacy_data_sqlite_uri,
    managed_database_requirement_error,
    postgres_env_readiness,
)
from musicround.helpers.email_helper import send_email
from musicround.helpers.import_helper import ImportHelper
from musicround.helpers import lastfm_charts
from musicround.helpers import setlistfm
from musicround.helpers.metadata import get_deezer_track_metadata, normalize_deezer_rank
from musicround.helpers.omdb import OmdbError, omdb_catalog_status, search_omdb_catalog
from musicround.helpers.round_notifications import send_round_blocked_notification
from musicround.helpers.paths import app_data_path
from musicround.helpers.audio_store import restore_data_audio
from musicround.helpers.storage_health import (
    check_round_artifact_storage,
    require_round_artifact_storage,
    round_artifact_store,
    round_mp3_path,
    round_pdf_path,
)
from musicround.helpers.service_health import (
    artifact_storage_service_health,
    dropbox_service_health,
    email_service_health,
    spotify_service_health,
)
from musicround.helpers.utils import generate_tts_mp3, get_mp3_path
from musicround import models as datastore_models
from musicround.models import (
    ImportJobRecord,
    PlannedQuizRound,
    Round,
    RoundAccessEvent,
    RoundAudioScript,
    RoundExport,
    RoundShare,
    SeedSource,
    SeedSourceCandidate,
    SeedSourceRun,
    Song,
    SystemSetting,
    Tag,
    User,
)


class AutomationError(ValueError):
    """Raised when an automation request cannot be completed."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


@dataclass(frozen=True)
class AdditionalSongSuggestionOptions:
    """Filters and preview policy for catalog suggestions."""

    limit: int = 10
    query: str | None = None
    require_deezer_id: bool = True
    verify_previews: bool = False
    min_preview_seconds: float = 20.0


AUTOMATION_STORAGE_ERROR = "Round artifact storage is unhealthy."
AUTOMATION_PDF_INSPECTION_ERROR = "PDF inspection failed."
AUTOMATION_MP3_INSPECTION_ERROR = "MP3 inspection failed."
AUTOMATION_MP3_GENERATION_ERROR = "MP3 generation failed. Check the server logs."
AUTOMATION_SCHEDULED_EMAIL_ERROR = "Scheduled round email failed. Check the server logs."
AUTOMATION_SEED_SOURCE_FETCH_ERROR = "Seed source fetch failed. Check the server logs."
SEARCH_CACHE_TTL_SECONDS = 60.0
SEARCH_CACHE_MAX_ENTRIES = 128
SEARCH_RELEVANCE_CANDIDATE_LIMIT = 1000
ISRC_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")
DEEZER_ENRICHMENT_REQUEST_DELAY_SECONDS = 0.1

ROUND_REVIEW_STATUSES = {"draft", "reviewed", "approved", "blocked", "rejected", "sent"}
ROUND_MANUAL_REVIEW_STATUSES = {"draft", "reviewed", "approved", "blocked", "rejected"}
DEFAULT_USER_TIMEZONE = "Europe/Berlin"
DEFAULT_MP3_DURATION_TOLERANCE_SECONDS = 30.0
MIN_MP3_DURATION_MISMATCH_BLOCK_SECONDS = 40.0
ROUND_SHARE_ADMIN_ROLES = {"admin"}
ROUND_COMMENT_ROLES = {"comment", "editor", "producer", "admin"}
ROUND_EDIT_ROLES = {"editor", "producer", "admin"}
ROUND_SHARE_ROLES = {"viewer", "comment", "editor", "producer", "admin"}
ROUND_PRESENCE_ACTION = "presence_seen"
MP3_DURATION_MISSING_SLOT_FACTOR = 0.75
_FIND_SONGS_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_FIND_SONGS_CACHE_LOCK = RLock()
DEFAULT_SEED_SOURCE_DEFINITIONS = [
    {
        "name": "Billboard Hot 100",
        "source_type": "chart",
        "provider": "billboard",
        "url": "https://www.billboard.com/charts/hot-100/",
        "cadence": "weekly",
        "priority": 10,
        "notes": "US mainstream singles chart for broad recognizability.",
        "active": False,
    },
    {
        "name": "Billboard 200",
        "source_type": "chart",
        "provider": "billboard",
        "url": "https://www.billboard.com/charts/billboard-200/",
        "cadence": "weekly",
        "priority": 20,
        "notes": "US albums chart for artist and album-era research.",
        "active": False,
    },
    {
        "name": "Official Singles Chart",
        "source_type": "chart",
        "provider": "official-charts",
        "url": "https://www.officialcharts.com/charts/singles-chart/",
        "cadence": "weekly",
        "priority": 30,
        "notes": "UK singles chart for quiz-friendly mainstream picks.",
    },
    {
        "name": "Official Albums Chart",
        "source_type": "chart",
        "provider": "official-charts",
        "url": "https://www.officialcharts.com/charts/albums-chart/",
        "cadence": "weekly",
        "priority": 40,
        "notes": "UK albums chart for recurring artist and album context.",
        "active": False,
    },
    {
        "name": "Offizielle Deutsche Charts Singles",
        "source_type": "chart",
        "provider": "germany-official-charts",
        "url": "https://www.offiziellecharts.de/charts/single",
        "cadence": "weekly",
        "priority": 50,
        "notes": "German singles chart for local mainstream coverage.",
        "active": False,
    },
    {
        "name": "Spotify Charts",
        "source_type": "chart",
        "provider": "spotify",
        "url": "https://charts.spotify.com/",
        "cadence": "weekly",
        "priority": 60,
        "notes": "Streaming chart entry point for current-popularity research.",
        "active": False,
    },
    {
        "name": "Spotify Top 10,000 Songs by Popularity",
        "source_type": "chart",
        "provider": "spotify-annas-archive",
        "url": "https://annas-archive.pk/blog/spotify/spotify-top-10k-songs-table.html",
        "cadence": "snapshot",
        "priority": 70,
        "notes": (
            "Large popularity-ranked Spotify snapshot for mainstream candidate "
            "discovery. Review candidates before importing."
        ),
    },
    {
        "name": "Deezer Top Tracks",
        "source_type": "chart",
        "provider": "deezer-chart",
        "url": "https://api.deezer.com/chart/0/tracks?limit=100",
        "cadence": "hourly",
        "priority": 75,
        "notes": "Structured global Deezer chart with stable Deezer track IDs and rank.",
    },
    *[
        {
            "name": f"Apple Music Top Songs {label}",
            "source_type": "chart",
            "provider": "apple-music-chart",
            "url": (
                "https://rss.marketingtools.apple.com/api/v2/"
                f"{storefront}/music/most-played/100/songs.json"
            ),
            "cadence": "daily",
            "priority": priority,
            "notes": (
                f"Most-played Apple Music songs for storefront '{storefront}' from Apple's "
                "public chart feed (no credentials). Apple song IDs; ISRC via resolution."
            ),
        }
        for storefront, label, priority in (("de", "DE", 52), ("gb", "UK", 54), ("us", "US", 56))
    ],
    {
        "name": "NDR 2 Airplay",
        "source_type": "airplay",
        "provider": "ndr-airplay",
        "url": "https://www.ndr.de/ndr2/programm/ndr2-playlist,radioplaylist-ndr2-100.html",
        "cadence": "daily",
        "priority": 76,
        "notes": "Recently played NDR 2 tracks for German mainstream airplay discovery.",
    },
    {
        "name": "ListenBrainz Weekly Recordings",
        "source_type": "chart",
        "provider": "listenbrainz",
        "url": "https://api.listenbrainz.org/1/stats/sitewide/recordings?range=week&count=100",
        "cadence": "weekly",
        "priority": 77,
        "notes": "Structured weekly listens with MusicBrainz recording IDs and listen counts.",
    },
    {
        "name": "RADIO BOB! Airplay",
        "source_type": "airplay",
        "provider": "radio-bob",
        "url": "https://www.radiobob.de/musik/playlist",
        "cadence": "manual",
        "priority": 78,
        "notes": "Research only until a stable, permitted playlist endpoint is verified.",
        "active": False,
    },
    {
        "name": "setlist.fm Concert Setlists",
        "source_type": "setlist",
        "provider": "setlist-fm",
        "url": "https://api.setlist.fm/docs/1.0/index.html",
        "cadence": "manual",
        "priority": 79,
        "notes": (
            "Research entry only. Live staples are read per artist: add a 'setlistfm' source "
            "with https://api.setlist.fm/rest/1.0/artist/<mbid>/setlists?pages=3 and set "
            "SETLISTFM_API_KEY."
        ),
        "active": False,
    },
    {
        "name": "Last.fm Global Top Tracks",
        "source_type": "chart",
        "provider": "lastfm",
        "url": "https://ws.audioscrobbler.com/2.0/?method=chart.gettoptracks&limit=100",
        "cadence": "weekly",
        "priority": 81,
        "notes": (
            "Listener and playcount signal from the official Last.fm API. Listener counts "
            "stay a raw source score; requires LASTFM_API_KEY and recording resolution."
        ),
        "active": False,
    },
    *[
        {
            "name": f"Last.fm Top Tracks: {tag}",
            "source_type": "chart",
            "provider": "lastfm",
            "url": (
                "https://ws.audioscrobbler.com/2.0/"
                f"?method=tag.gettoptracks&tag={tag}&limit=100"
            ),
            "cadence": "weekly",
            "priority": 82,
            "notes": (
                f"Curated Last.fm tag chart for '{tag}' themes. Rank is within the tag chart; "
                "requires LASTFM_API_KEY and recording resolution."
            ),
            "active": False,
        }
        for tag in ("80s", "90s", "rock", "metal", "schlager")
    ],
    {
        "name": "OMDB Lite Catalog",
        "source_type": "curated",
        "provider": "omdb",
        "cadence": "snapshot",
        "priority": 80,
        "notes": (
            "Optional local Openmusic Database mirror for high-view candidate discovery. "
            "Candidates must be resolved through Deezer/MusicBrainz/Spotify before import."
        ),
        "active": False,
    },
    {
        "name": "Wacken Open Air Line-Up",
        "source_type": "festival",
        "provider": "wacken",
        "url": "https://www.wacken.com/en/program/",
        "cadence": "annual",
        "priority": 110,
        "notes": "Metal and hard-rock festival source for headliner research.",
        "active": False,
    },
    {
        "name": "Graspop Metal Meeting Line-Up",
        "source_type": "festival",
        "provider": "graspop",
        "url": "https://www.graspop.be/en/line-up/",
        "cadence": "annual",
        "priority": 120,
        "notes": "Metal festival source for European headliner research.",
        "active": False,
    },
    {
        "name": "Download Festival Line-Up",
        "source_type": "festival",
        "provider": "download",
        "url": "https://downloadfestival.co.uk/line-up/",
        "cadence": "annual",
        "priority": 130,
        "notes": "UK rock and metal festival source for headliner research.",
        "active": False,
    },
    {
        "name": "Rock am Ring Line-Up",
        "source_type": "festival",
        "provider": "rock-am-ring",
        "url": "https://www.rock-am-ring.com/en/lineup/",
        "cadence": "annual",
        "priority": 140,
        "notes": "German rock festival source for local and international headliners.",
        "active": False,
    },
]

VERIFIED_SEED_SOURCE_PROVIDERS = {
    "apple-music-chart": "Structured Apple Music chart feed with Apple song IDs",
    "deezer-chart": "Structured chart API with Deezer track IDs",
    "listenbrainz": "Structured weekly listen chart with MusicBrainz recording IDs",
    "ndr-airplay": "Verified NDR 2 airplay page adapter",
    "official-charts": "Verified track chart adapter",
    "spotify-annas-archive": "Verified Spotify snapshot adapter with identifiers",
}


def seed_source_capability(provider: str | None, url: str | None = None) -> dict[str, Any]:
    """Return an operator-facing capability without implying generic HTML support."""
    normalized = (provider or "").strip().casefold()
    if normalized == "official-charts" and "/albums-chart/" in (url or ""):
        return {
            "refreshable": False,
            "status": "research_only",
            "detail": "Research only: albums need a separate track-selection step",
        }
    if normalized == "apple-music-chart" and not _apple_music_storefront(url):
        return {
            "refreshable": False,
            "status": "unsupported",
            "detail": "Apple Music charts need an Apple most-played songs feed URL",
        }
    if normalized in VERIFIED_SEED_SOURCE_PROVIDERS:
        return {"refreshable": True, "status": "verified", "detail": VERIFIED_SEED_SOURCE_PROVIDERS[normalized]}
    if normalized == "omdb":
        return {"refreshable": False, "status": "query_only", "detail": "Available only through a specific catalog search"}
    if normalized == "lastfm":
        return _lastfm_capability(url)
    if normalized == "setlistfm":
        return _setlistfm_capability(url)
    return {"refreshable": False, "status": "unsupported", "detail": "No verified parser for the current source page"}


def _lastfm_capability(url: str | None) -> dict[str, Any]:
    """Report whether a Last.fm source is a valid chart and has an API key configured."""
    try:
        chart = lastfm_charts.parse_lastfm_source_url(url)
    except lastfm_charts.LastfmChartError as exc:
        return {"refreshable": False, "status": "unsupported", "detail": str(exc).rstrip(".")}
    if not has_app_context() or not current_app.config.get("LASTFM_API_KEY"):
        return {
            "refreshable": False,
            "status": "needs_credentials",
            "detail": "Requires LASTFM_API_KEY before Last.fm charts can be read",
        }
    scope = f"tag '{chart['tag']}'" if chart["tag"] else "global chart"
    return {
        "refreshable": True,
        "status": "verified",
        "detail": f"Official Last.fm API ({scope}), one cached call per read",
    }


def _setlistfm_capability(url: str | None) -> dict[str, Any]:
    """Report whether a setlist.fm source names one artist and has an API key configured."""
    try:
        source = setlistfm.parse_setlistfm_source_url(url)
    except setlistfm.SetlistfmError as exc:
        return {"refreshable": False, "status": "unsupported", "detail": str(exc).rstrip(".")}
    if not has_app_context() or not current_app.config.get("SETLISTFM_API_KEY"):
        return {
            "refreshable": False,
            "status": "needs_credentials",
            "detail": "Requires SETLISTFM_API_KEY before setlist.fm setlists can be read",
        }
    return {
        "refreshable": True,
        "status": "verified",
        "detail": (
            f"Official setlist.fm API (artist {source['artist_mbid']}), "
            f"up to {source['pages']} cached page(s) per read"
        ),
    }


def _round_song_ids(round_obj: Round) -> list[int]:
    return [int(song_id) for song_id in round_obj.songs.split(",") if song_id]


def _ordered_round_songs(round_obj: Round) -> list[Song]:
    ids = _round_song_ids(round_obj)
    songs = Song.query.filter(Song.id.in_(ids)).all()
    songs_by_id = {song.id: song for song in songs}
    return [songs_by_id[song_id] for song_id in ids if song_id in songs_by_id]


def _playlist_position_map(
    song_ids: list[int],
    expected_count: int | None = None,
    source_positions: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    limit = expected_count if expected_count is not None else len(song_ids)
    if source_positions:
        positions = []
        selected = source_positions[:limit]
        for index, source in enumerate(selected):
            song_id = source.get("song_id")
            try:
                song_id = int(song_id) if song_id is not None else None
            except (TypeError, ValueError):
                song_id = None
            status = source.get("status") or ("resolved" if song_id else "failed")
            positions.append({
                "position": source.get("position") or index + 1,
                "song_id": song_id,
                "resolved": bool(song_id) and status == "resolved",
                "status": status,
                "spotify_track_id": source.get("spotify_track_id"),
                "artist": source.get("artist"),
                "title": source.get("title"),
                "reason": source.get("reason"),
            })
        for index in range(len(selected), limit):
            positions.append({
                "position": index + 1,
                "song_id": None,
                "resolved": False,
                "status": "missing",
                "spotify_track_id": None,
                "artist": None,
                "title": None,
                "reason": "no_playlist_position",
            })
        return positions

    positions = []
    for index, song_id in enumerate(song_ids[:limit]):
        positions.append({
            "position": index + 1,
            "song_id": song_id,
            "resolved": True,
            "status": "resolved",
            "spotify_track_id": None,
            "artist": None,
            "title": None,
            "reason": None,
        })
    for index in range(len(song_ids), limit):
        positions.append({
            "position": index + 1,
            "song_id": None,
            "resolved": False,
            "status": "missing",
            "spotify_track_id": None,
            "artist": None,
            "title": None,
            "reason": "not_resolved",
        })
    return positions


def _song_summary(song: Song) -> dict[str, Any]:
    data = song.to_dict()
    preview_url = (
        song.preview_url
        or song.spotify_preview_url
        or song.deezer_preview_url
        or song.apple_preview_url
        or song.youtube_preview_url
    )
    return {
        "id": data["id"],
        "title": data["title"],
        "artist": data["artist"],
        "genre": data["genre"],
        "year": data["year"],
        "source": song.source,
        "preview_url": preview_url,
        "spotify_id": data["spotify_id"],
        "deezer_id": data["deezer_id"],
        "isrc": data["isrc"],
        "used_count": data["used_count"] or 0,
        "usage_frequency": data["used_count"] or 0,
        "last_used": data["last_used"],
        "tags": data["tags"],
    }


def _song_tag_names(song: Song) -> list[str]:
    return [tag.name for tag in song.tags if tag.name]


def _song_search_text(song: Song) -> str:
    parts = [
        song.title,
        song.artist,
        song.genre,
        song.album_name,
        *(_song_tag_names(song)),
    ]
    return " ".join(part for part in parts if part).casefold()


def _song_decade(year: int | None) -> int | None:
    if not year:
        return None
    return int(year // 10 * 10)


def _parse_decade(value: int | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return _song_decade(value)
    match = re.search(r"(\d{2,4})", value)
    if not match:
        return None
    raw = int(match.group(1))
    if raw < 100:
        raw += 1900 if raw >= 30 else 2000
    return _song_decade(raw)


def _candidate_preview_payload(
    song: Song,
    *,
    min_preview_seconds: float,
    verified_duration_seconds: float | None = None,
    issue_code: str | None = None,
) -> dict[str, Any]:
    preview_url = (
        song.preview_url
        or song.spotify_preview_url
        or song.deezer_preview_url
        or song.apple_preview_url
        or song.youtube_preview_url
    )
    return {
        "available": bool(preview_url),
        "url": preview_url,
        "duration_seconds": verified_duration_seconds,
        "min_required_seconds": min_preview_seconds,
        "issue_code": issue_code,
    }


def _candidate_platform_ids(song: Song) -> dict[str, Any]:
    return {
        "spotify": song.spotify_id,
        "deezer": song.deezer_id,
        "isrc": song.isrc,
    }


def _normalize_provider_isrc(value: Any) -> str | None:
    if value is None:
        return None
    normalized = re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()
    if ISRC_PATTERN.fullmatch(normalized):
        return normalized
    return None


def _song_missing_isrc_condition() -> Any:
    return or_(Song.isrc.is_(None), db.func.trim(Song.isrc) == "")


def isrc_catalog_status(limit_examples: int = 10) -> dict[str, Any]:
    """Return ISRC coverage and example rows for catalog maintenance."""
    if limit_examples < 0 or limit_examples > 100:
        raise AutomationError("limit_examples must be between 0 and 100.")

    missing_condition = _song_missing_isrc_condition()
    total = Song.query.count()
    missing = Song.query.filter(missing_condition).count()
    with_isrc = total - missing
    missing_with_spotify = (
        Song.query
        .filter(missing_condition, Song.spotify_id.isnot(None))
        .count()
    )
    missing_with_deezer = (
        Song.query
        .filter(missing_condition, Song.deezer_id.isnot(None))
        .count()
    )
    missing_without_provider_id = (
        Song.query
        .filter(
            missing_condition,
            Song.spotify_id.is_(None),
            Song.deezer_id.is_(None),
        )
        .count()
    )
    examples = (
        Song.query
        .filter(missing_condition)
        .order_by(Song.id.asc())
        .limit(limit_examples)
        .all()
    )
    return {
        "total": total,
        "with_isrc": with_isrc,
        "missing_isrc": missing,
        "coverage_percent": round((with_isrc / total * 100), 2) if total else 100.0,
        "missing_with_spotify_id": missing_with_spotify,
        "missing_with_deezer_id": missing_with_deezer,
        "missing_without_provider_id": missing_without_provider_id,
        "examples": [_song_summary(song) for song in examples],
        "hints": [
            "Run backfill_song_isrc with dry_run=true first.",
            "Use provider='deezer' when most missing rows have Deezer IDs.",
            "Use export_song_isrc_catalog to audit or hand off the catalog state.",
        ],
    }


def _extract_deezer_isrc(song: Song) -> tuple[str | None, str]:
    if not song.deezer_id:
        return None, "missing_deezer_id"
    deezer_client = current_app.config.get("deezer")
    if not deezer_client:
        return None, "deezer_client_missing"
    try:
        if hasattr(deezer_client, "get_track"):
            track = deezer_client.get_track(song.deezer_id)
        else:
            track = deezer_client._make_request(f"track/{song.deezer_id}")
    except Exception:
        current_app.logger.warning(
            "Deezer ISRC lookup failed for song %s.",
            song.id,
            exc_info=True,
        )
        return None, "deezer_lookup_failed"
    if not track or track.get("error"):
        return None, "deezer_track_not_found"
    isrc = _normalize_provider_isrc(track.get("isrc"))
    if not isrc:
        return None, "deezer_isrc_missing_or_invalid"
    return isrc, "resolved"


def _extract_spotify_isrc(song: Song) -> tuple[str | None, str]:
    if not song.spotify_id:
        return None, "missing_spotify_id"
    token = ImportHelper._resolve_spotify_auth_token()
    access_token = token.get("access_token") if token else None
    if not access_token:
        return None, "spotify_token_missing"
    try:
        response = requests.get(
            f"https://api.spotify.com/v1/tracks/{song.spotify_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
    except requests.RequestException:
        current_app.logger.warning(
            "Spotify ISRC lookup failed for song %s.",
            song.id,
            exc_info=True,
        )
        return None, "spotify_lookup_failed"
    if response.status_code == 404:
        return None, "spotify_track_not_found"
    if response.status_code >= 400:
        current_app.logger.warning(
            "Spotify ISRC lookup for song %s returned HTTP %s.",
            song.id,
            response.status_code,
        )
        return None, f"spotify_http_{response.status_code}"
    try:
        track = response.json()
    except ValueError:
        return None, "spotify_invalid_json"
    isrc = _normalize_provider_isrc((track.get("external_ids") or {}).get("isrc"))
    if not isrc:
        return None, "spotify_isrc_missing_or_invalid"
    return isrc, "resolved"


def backfill_song_isrc(
    provider: str = "auto",
    limit: int = 100,
    dry_run: bool = True,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Backfill missing Song.isrc values from provider track metadata."""
    normalized_provider = (provider or "auto").strip().lower()
    if normalized_provider not in {"auto", "deezer", "spotify"}:
        raise AutomationError("provider must be one of: auto, deezer, spotify.")
    if limit < 1 or limit > 5000:
        raise AutomationError("limit must be between 1 and 5000.")

    missing_condition = _song_missing_isrc_condition()
    query = Song.query.filter(missing_condition)
    if song_ids:
        clean_ids = []
        for song_id in song_ids:
            try:
                clean_ids.append(int(song_id))
            except (TypeError, ValueError):
                raise AutomationError("song_ids must contain integer IDs.") from None
        query = query.filter(Song.id.in_(clean_ids))

    songs = query.order_by(Song.id.asc()).limit(limit).all()
    results: list[dict[str, Any]] = []
    updated_count = 0
    resolved_count = 0
    skipped_count = 0

    for song in songs:
        providers = [normalized_provider]
        if normalized_provider == "auto":
            providers = []
            if song.deezer_id:
                providers.append("deezer")
            if song.spotify_id:
                providers.append("spotify")
            if not providers:
                providers = ["deezer", "spotify"]

        attempts: list[dict[str, Any]] = []
        resolved_isrc = None
        resolved_provider = None
        for provider_name in providers:
            if provider_name == "deezer":
                isrc, status = _extract_deezer_isrc(song)
            else:
                isrc, status = _extract_spotify_isrc(song)
            attempts.append({
                "provider": provider_name,
                "status": status,
                "isrc": isrc,
            })
            if isrc:
                resolved_isrc = isrc
                resolved_provider = provider_name
                break

        if resolved_isrc:
            resolved_count += 1
            status = "resolved"
            if not dry_run:
                song.isrc = resolved_isrc
                updated_count += 1
                status = "updated"
        else:
            skipped_count += 1
            status = "unresolved"

        results.append({
            "song": _song_summary(song),
            "status": status,
            "resolved_isrc": resolved_isrc,
            "resolved_provider": resolved_provider,
            "attempts": attempts,
        })

    if not dry_run and updated_count:
        db.session.commit()

    return {
        "dry_run": dry_run,
        "provider": normalized_provider,
        "limit": limit,
        "processed_count": len(songs),
        "resolved_count": resolved_count,
        "updated_count": updated_count,
        "skipped_count": skipped_count,
        "results": results,
        "remaining_missing_isrc": Song.query.filter(missing_condition).count(),
        "hints": [
            (
                "Repeat with a higher limit until remaining_missing_isrc "
                "reaches zero or providers stop resolving."
            ),
            "Keep dry_run=true for inspection; set dry_run=false to write resolved ISRCs.",
        ],
    }


def _song_needs_deezer_enrichment_condition() -> Any:
    return or_(
        _song_missing_isrc_condition(),
        Song.genre.is_(None),
        db.func.trim(Song.genre) == "",
        Song.year.is_(None),
        Song.preview_url.is_(None),
        db.func.trim(Song.preview_url) == "",
        Song.cover_url.is_(None),
        db.func.trim(Song.cover_url) == "",
        Song.popularity.is_(None),
        Song.popularity < 0,
        Song.popularity > 100,
    )


def _song_metadata_sources(song: Song) -> set[str]:
    return {
        source.strip()
        for source in (song.metadata_sources or "").split(",")
        if source.strip()
    }


def _apply_deezer_metadata(song: Song, metadata: dict[str, Any], *, overwrite: bool) -> list[str]:
    """Apply Deezer metadata, retaining curated values unless overwrite is requested."""
    changed_fields: list[str] = []
    add_genre_tags = bool(metadata.get("genre")) and (overwrite or not song.genre)
    fields = {
        "isrc": metadata.get("isrc"),
        "genre": metadata.get("genre"),
        "year": metadata.get("year"),
        "preview_url": metadata.get("preview_url"),
        "cover_url": metadata.get("cover_url"),
        "deezer_preview_url": metadata.get("deezer_preview_url"),
        "deezer_cover_url": metadata.get("deezer_cover_url"),
    }
    for field_name, value in fields.items():
        if value in (None, ""):
            continue
        current_value = getattr(song, field_name)
        if overwrite or current_value in (None, ""):
            if field_name == "year":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    continue
            if current_value != value:
                setattr(song, field_name, value)
                changed_fields.append(field_name)

    popularity = metadata.get("popularity")
    if popularity is not None and (overwrite or song.popularity is None or not 0 <= song.popularity <= 100):
        if song.popularity != popularity:
            song.popularity = popularity
            changed_fields.append("popularity")

    if metadata.get("deezer_id") and str(song.deezer_id) != str(metadata["deezer_id"]):
        song.deezer_id = metadata["deezer_id"]
        changed_fields.append("deezer_id")

    sources = _song_metadata_sources(song)
    sources.add("deezer")
    metadata_sources = ",".join(sorted(sources))
    if song.metadata_sources != metadata_sources:
        song.metadata_sources = metadata_sources
        changed_fields.append("metadata_sources")

    if add_genre_tags:
        ImportHelper.create_tags_from_genre(song, metadata["genre"])
    return changed_fields


def normalize_catalog_popularity(
    limit: int = 5000,
    dry_run: bool = True,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Repair legacy popularity values outside the catalog's 0-100 contract.

    Rows with a Deezer identity are interpreted as previously stored Deezer raw
    ranks.  All other invalid values are clamped to the supported range.
    """
    if limit < 1 or limit > 50000:
        raise AutomationError("limit must be between 1 and 50000.")
    query = Song.query.filter(or_(Song.popularity < 0, Song.popularity > 100))
    if song_ids:
        try:
            query = query.filter(Song.id.in_([int(song_id) for song_id in song_ids]))
        except (TypeError, ValueError):
            raise AutomationError("song_ids must contain integer IDs.") from None
    songs = query.order_by(Song.id.asc()).limit(limit).all()
    results = []
    for song in songs:
        normalized = (
            normalize_deezer_rank(song.popularity)
            if song.deezer_id else max(0, min(100, int(song.popularity)))
        )
        results.append({
            "song": _song_summary(song),
            "previous_popularity": song.popularity,
            "normalized_popularity": normalized,
            "strategy": "deezer_rank" if song.deezer_id else "clamp",
        })
        if not dry_run:
            song.popularity = normalized
    if not dry_run and songs:
        db.session.commit()
    return {
        "dry_run": dry_run,
        "processed_count": len(songs),
        "updated_count": 0 if dry_run else len(songs),
        "remaining_invalid_popularity": Song.query.filter(
            or_(Song.popularity < 0, Song.popularity > 100)
        ).count() if dry_run else max(0, Song.query.filter(or_(Song.popularity < 0, Song.popularity > 100)).count()),
        "results": results,
        "hints": [
            "Deezer raw ranks are converted against the documented 1,000,000 maximum.",
            "Use dry_run=true to review the repair, then dry_run=false to write it.",
        ],
    }


def enrich_songs_from_deezer(
    limit: int = 100,
    dry_run: bool = True,
    overwrite: bool = False,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Enrich incomplete catalog rows from Deezer without calling paid providers."""
    if limit < 1 or limit > 1000:
        raise AutomationError("limit must be between 1 and 1000.")
    query = Song.query.filter(Song.deezer_id.isnot(None))
    if song_ids:
        try:
            query = query.filter(Song.id.in_([int(song_id) for song_id in song_ids]))
        except (TypeError, ValueError):
            raise AutomationError("song_ids must contain integer IDs.") from None
    elif not overwrite:
        query = query.filter(_song_needs_deezer_enrichment_condition())

    songs = query.order_by(Song.id.asc()).limit(limit).all()
    album_cache: dict[Any, Any] = {}
    results: list[dict[str, Any]] = []
    updated_count = 0
    skipped_count = 0
    for index, song in enumerate(songs):
        metadata = get_deezer_track_metadata(song.deezer_id, current_app, album_cache)
        if not metadata.get("deezer_id"):
            results.append({"song": _song_summary(song), "status": "not_found", "changed_fields": []})
            skipped_count += 1
            continue
        if dry_run:
            changed_fields = _apply_deezer_metadata_preview(song, metadata, overwrite=overwrite)
        else:
            changed_fields = _apply_deezer_metadata(song, metadata, overwrite=overwrite)
            if changed_fields:
                updated_count += 1
        results.append({
            "song": _song_summary(song),
            "status": "would_update" if dry_run and changed_fields else ("updated" if changed_fields else "unchanged"),
            "changed_fields": changed_fields,
            "provider": "deezer",
        })
        if index < len(songs) - 1:
            sleep(DEEZER_ENRICHMENT_REQUEST_DELAY_SECONDS)
    if not dry_run and updated_count:
        db.session.commit()
    return {
        "dry_run": dry_run,
        "provider": "deezer",
        "processed_count": len(songs),
        "updated_count": 0 if dry_run else updated_count,
        "skipped_count": skipped_count,
        "results": results,
        "hints": [
            "This only calls Deezer; it does not call Spotify, ACRCloud, Last.fm, or AI providers.",
            "Use overwrite=true only when Deezer should replace existing curated metadata.",
        ],
    }


def _apply_deezer_metadata_preview(song: Song, metadata: dict[str, Any], *, overwrite: bool) -> list[str]:
    """Calculate a Deezer enrichment diff without mutating the session."""
    changed_fields = []
    for field_name in (
        "isrc", "genre", "year", "preview_url", "cover_url", "deezer_preview_url", "deezer_cover_url"
    ):
        value = metadata.get(field_name)
        if value not in (None, "") and (overwrite or getattr(song, field_name) in (None, "")):
            if getattr(song, field_name) != value:
                changed_fields.append(field_name)
    popularity = metadata.get("popularity")
    if popularity is not None and (overwrite or song.popularity is None or not 0 <= song.popularity <= 100):
        if song.popularity != popularity:
            changed_fields.append("popularity")
    if "deezer" not in _song_metadata_sources(song):
        changed_fields.append("metadata_sources")
    return changed_fields


def export_song_isrc_catalog(
    missing_only: bool = False,
    limit: int = 50000,
    include_provider_ids: bool = True,
) -> dict[str, Any]:
    """Return a CSV export of catalog ISRC/provider identifiers."""
    if limit < 1 or limit > 100000:
        raise AutomationError("limit must be between 1 and 100000.")

    query = Song.query
    if missing_only:
        query = query.filter(_song_missing_isrc_condition())
    total = query.count()
    songs = (
        query
        .order_by(Song.artist.asc(), Song.title.asc(), Song.id.asc())
        .limit(limit + 1)
        .all()
    )
    truncated = len(songs) > limit
    songs = songs[:limit]

    output = StringIO()
    fieldnames = ["id", "artist", "title", "album_name", "year", "isrc", "source"]
    if include_provider_ids:
        fieldnames.extend(["spotify_id", "deezer_id"])
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for song in songs:
        row = {
            "id": song.id,
            "artist": song.artist,
            "title": song.title,
            "album_name": song.album_name,
            "year": song.year,
            "isrc": song.isrc,
            "source": song.source,
        }
        if include_provider_ids:
            row["spotify_id"] = song.spotify_id
            row["deezer_id"] = song.deezer_id
        writer.writerow(row)

    return {
        "row_count": len(songs),
        "total_matching_rows": total,
        "truncated": truncated,
        "missing_only": missing_only,
        "include_provider_ids": include_provider_ids,
        "csv": output.getvalue(),
    }


def _candidate_usage_history(song: Song) -> dict[str, Any]:
    return {
        "used_count": song.used_count or 0,
        "usage_frequency": song.used_count or 0,
        "last_used": _datetime_payload(song.last_used),
    }


def _user_summary(user: User | None) -> dict[str, Any] | None:
    if not user:
        return None
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "name": " ".join(part for part in (user.first_name, user.last_name) if part) or None,
    }


def _public_user_summary(user: User | None) -> dict[str, Any] | None:
    if not user:
        return None
    return {
        "id": user.id,
        "username": user.username,
        "name": " ".join(part for part in (user.first_name, user.last_name) if part) or None,
    }


def _round_share_summary(share: RoundShare) -> dict[str, Any]:
    return {
        "id": share.id,
        "round_id": share.round_id,
        "user_id": share.user_id,
        "role": share.role,
        "created_at": _datetime_payload(share.created_at),
        "user": _user_summary(share.user),
    }


def _round_access_event_summary(event: RoundAccessEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "round_id": event.round_id,
        "action": event.action,
        "role": event.role,
        "details": event.details,
        "created_at": _datetime_payload(event.created_at),
        "actor_user_id": event.actor_user_id,
        "actor": _user_summary(event.actor),
        "target_user_id": event.target_user_id,
        "target_user": _user_summary(event.target_user),
    }


def _round_comment_summary(event: RoundAccessEvent) -> dict[str, Any]:
    try:
        details = json.loads(event.details or "{}")
    except (TypeError, json.JSONDecodeError):
        details = {}
    return {
        "id": event.id,
        "round_id": event.round_id,
        "comment": (details.get("comment") or "").strip(),
        "created_at": _datetime_payload(event.created_at),
        "actor_user_id": event.actor_user_id,
        "actor": _user_summary(event.actor),
    }


def _round_presence_summary(event: RoundAccessEvent) -> dict[str, Any]:
    try:
        details = json.loads(event.details or "{}")
    except (TypeError, json.JSONDecodeError):
        details = {}
    return {
        "round_id": event.round_id,
        "user_id": event.actor_user_id,
        "user": _user_summary(event.actor),
        "seen_at": _datetime_payload(event.created_at),
        "source": details.get("source") or "unknown",
    }


def database_configuration_summary() -> dict[str, Any]:
    """Return credential-safe database readiness details for agent workflows."""
    db_uri = current_app.config.get("SQLALCHEMY_DATABASE_URI")
    summary = database_summary(db_uri)
    managed_required = bool_from_config(current_app.config.get("DATABASE_REQUIRE_MANAGED"))
    postgres_readiness = postgres_env_readiness(os.environ)
    managed_error = managed_database_requirement_error(db_uri, managed_required)
    issues: list[dict[str, Any]] = []

    if managed_error:
        issues.append(
            {
                "code": "managed_database_requirement_failed",
                "message": managed_error,
                "severity": "error",
            }
        )
    elif is_legacy_data_sqlite_uri(db_uri):
        issues.append(
            {
                "code": "legacy_sqlite_data_store",
                "message": "Database is still configured to use the legacy /data SQLite file.",
                "severity": "warning",
                "hint": (
                    "Configure a managed SQL URI or complete PG* credentials via "
                    "secrets, then enable DATABASE_REQUIRE_MANAGED=true."
                ),
            }
        )
    if database_uri_overrides_postgres_env(os.environ):
        issues.append(
            {
                "code": "database_uri_overrides_postgres_env",
                "message": (
                    "SQLALCHEMY_DATABASE_URI is overriding complete split "
                    "PostgreSQL configuration."
                ),
                "severity": "warning",
                "hint": (
                    "Remove or blank SQLALCHEMY_DATABASE_URI before relying on "
                    "PG* managed database secrets during cutover."
                ),
            }
        )

    status = "ok"
    if any(issue["severity"] == "error" for issue in issues):
        status = "error"
    elif issues:
        status = "warning"

    return {
        "ok": status != "error",
        "status": status,
        "managed_required": managed_required,
        "database": summary,
        "postgres_env": postgres_readiness,
        "issues": issues,
    }


def database_cutover_plan_summary() -> dict[str, Any]:
    """Return a credential-safe managed database cutover plan for agents."""
    return database_cutover_plan(database_configuration_summary())


def _record_round_access_event(
    round_obj: Round,
    action: str,
    *,
    actor_user_id: int | None = None,
    target_user_id: int | None = None,
    role: str | None = None,
    details: str | None = None,
) -> RoundAccessEvent:
    event = RoundAccessEvent(
        round_id=round_obj.id,
        actor_user_id=actor_user_id,
        target_user_id=target_user_id,
        action=action,
        role=role,
        details=details,
    )
    db.session.add(event)
    return event


def _validate_round_access_actor(actor_user_id: int | None) -> int | None:
    if actor_user_id is None:
        return None
    return _find_user(actor_user_id).id


def _validate_round_access_requester(round_obj: Round, requester_user_id: int | None) -> None:
    if requester_user_id is None:
        return
    requester = _find_user(requester_user_id)
    if requester.is_admin or round_obj.user_id == requester.id:
        return
    share = RoundShare.query.filter_by(round_id=round_obj.id, user_id=requester.id).first()
    if share and share.role in ROUND_SHARE_ADMIN_ROLES:
        return
    raise AutomationError("Only the round owner or an admin can view round access events.")


def _validate_round_manager(round_obj: Round, actor_user_id: int | None) -> int | None:
    actor_id = _validate_round_access_actor(actor_user_id)
    if actor_id is None:
        return None
    actor = db.session.get(User, actor_id)
    if actor and (actor.is_admin or round_obj.user_id == actor.id):
        return actor.id
    share = RoundShare.query.filter_by(round_id=round_obj.id, user_id=actor_id).first()
    if share and share.role in ROUND_SHARE_ADMIN_ROLES:
        return actor_id
    raise AutomationError("Only the round owner or an admin can manage public links.")


def _validate_round_comment_reader(round_obj: Round, requester_user_id: int | None) -> None:
    if requester_user_id is None:
        return
    requester = _find_user(requester_user_id)
    if requester.is_admin or round_obj.user_id in (None, requester.id):
        return
    if round_obj.visibility == "public":
        return
    share = RoundShare.query.filter_by(round_id=round_obj.id, user_id=requester.id).first()
    if share:
        return
    raise AutomationError("Only visible collaborators can view round comments.")


def _validate_round_commenter(round_obj: Round, actor_user_id: int | None) -> int | None:
    actor_id = _validate_round_access_actor(actor_user_id)
    if actor_id is None:
        return None
    actor = db.session.get(User, actor_id)
    if actor and (actor.is_admin or round_obj.user_id in (None, actor.id)):
        return actor.id
    share = RoundShare.query.filter_by(round_id=round_obj.id, user_id=actor_id).first()
    if share and share.role in ROUND_COMMENT_ROLES:
        return actor_id
    raise AutomationError("Only round commenters can add comments.")


def _validate_round_editor(round_obj: Round, actor_user_id: int | None) -> int | None:
    actor_id = _validate_round_access_actor(actor_user_id)
    if actor_id is None:
        return None
    actor = db.session.get(User, actor_id)
    if actor and (actor.is_admin or round_obj.user_id in (None, actor.id)):
        return actor.id
    share = RoundShare.query.filter_by(round_id=round_obj.id, user_id=actor_id).first()
    if share and share.role in ROUND_EDIT_ROLES:
        return actor_id
    raise AutomationError("Only round editors can update this round.")


def _public_round_links_enabled() -> bool:
    return SystemSetting.get("enable_public_rounds", "false") == "true"


def _new_public_round_token() -> str:
    while True:
        token = secrets.token_urlsafe(24)
        if not Round.query.filter_by(public_token=token).first():
            return token


def _parse_public_link_expires_at(value: datetime | str | None) -> datetime | None:
    """Normalize optional public-link expiration to a naive UTC datetime."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        expires_at = value
    elif isinstance(value, str):
        raw_value = value.strip()
        if not raw_value:
            return None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_value):
            raw_value = f"{raw_value}T23:59:59"
        if raw_value.endswith("Z"):
            raw_value = f"{raw_value[:-1]}+00:00"
        try:
            expires_at = datetime.fromisoformat(raw_value)
        except ValueError as exc:
            raise AutomationError("expires_at must be an ISO datetime or YYYY-MM-DD date.") from exc
    else:
        raise AutomationError("expires_at must be an ISO datetime or YYYY-MM-DD date.")

    if expires_at.tzinfo:
        expires_at = expires_at.astimezone(timezone.utc).replace(tzinfo=None)
    if expires_at <= datetime.utcnow():
        raise AutomationError("expires_at must be in the future.")
    return expires_at


def _public_round_link_expired(round_obj: Round, now: datetime | None = None) -> bool:
    return bool(
        round_obj.public_token_expires_at
        and round_obj.public_token_expires_at <= (now or datetime.utcnow())
    )


def _round_summary(round_obj: Round) -> dict[str, Any]:
    ids = _round_song_ids(round_obj)
    ordered = _ordered_round_songs(round_obj)
    return {
        "id": round_obj.id,
        "name": round_obj.name,
        "owner_user_id": round_obj.user_id,
        "owner": _user_summary(round_obj.owner),
        "visibility": round_obj.visibility,
        "public_link_enabled": (
            bool(round_obj.public_token) and not _public_round_link_expired(round_obj)
        ),
        "public_token_created_at": _datetime_payload(round_obj.public_token_created_at),
        "public_token_expires_at": _datetime_payload(round_obj.public_token_expires_at),
        "public_link_expired": _public_round_link_expired(round_obj),
        "round_type": round_obj.round_type,
        "criteria": round_obj.round_criteria_used,
        "song_ids": ids,
        "songs": [_song_summary(song) for song in ordered],
        "shares": [
            _round_share_summary(share)
            for share in round_obj.shares.order_by(RoundShare.id.asc()).all()
        ],
        "mp3_generated": round_obj.mp3_generated,
        "pdf_generated": round_obj.pdf_generated,
        "last_generated_at": (
            round_obj.last_generated_at.isoformat() if round_obj.last_generated_at else None
        ),
        "review_status": round_obj.review_status,
        "review_notes": round_obj.review_notes,
        "approved_at": _datetime_payload(round_obj.approved_at),
        "approved_by_id": round_obj.approved_by_id,
        "approved_by": _user_summary(round_obj.approved_by),
    }


def _validate_round_review_status(status: str, *, allow_system_status: bool = True) -> str:
    normalized = (status or "").strip().lower()
    allowed_statuses = ROUND_REVIEW_STATUSES if allow_system_status else ROUND_MANUAL_REVIEW_STATUSES
    if normalized not in allowed_statuses:
        allowed_label = ", ".join(sorted(allowed_statuses))
        raise AutomationError(
            f"review_status must be one of: {allowed_label}."
        )
    return normalized


def _require_round_delivery_review(
    round_obj: Round,
    admin_override_user_id: int | None = None,
    override_reason: str | None = None,
) -> dict[str, Any]:
    """Rounds need no editorial approval any more; only the package quality gate blocks.

    The override arguments are accepted for API compatibility and ignored.
    """
    return {"allowed": True, "status": round_obj.review_status or "draft", "override": False}


def _mark_round_blocked(round_obj: Round, notes: str | None = None) -> None:
    round_obj.review_status = "blocked"
    if notes:
        round_obj.review_notes = notes
    round_obj.approved_at = None
    round_obj.approved_by_id = None
    round_obj.updated_at = datetime.utcnow()


def _mark_round_sent(round_obj: Round) -> None:
    round_obj.review_status = "sent"
    round_obj.updated_at = datetime.utcnow()


def _round_preview_status(song: Song) -> dict[str, Any]:
    preview_url = (
        song.preview_url
        or song.spotify_preview_url
        or song.deezer_preview_url
        or song.apple_preview_url
        or song.youtube_preview_url
    )
    return {
        "has_preview": bool(preview_url),
        "preview_url": preview_url,
        "sources": {
            "primary": bool(song.preview_url),
            "spotify": bool(song.spotify_preview_url),
            "deezer": bool(song.deezer_preview_url),
            "apple": bool(song.apple_preview_url),
            "youtube": bool(song.youtube_preview_url),
        },
    }


def _public_round_summary(round_obj: Round) -> dict[str, Any]:
    return {
        "id": round_obj.id,
        "name": round_obj.name,
        "round_type": round_obj.round_type,
        "criteria": round_obj.round_criteria_used,
        "created_at": _datetime_payload(round_obj.created_at),
        "public_token_expires_at": _datetime_payload(round_obj.public_token_expires_at),
        "song_count": len(_round_song_ids(round_obj)),
        "songs": [_song_summary(song) for song in _ordered_round_songs(round_obj)],
        "owner": _public_user_summary(round_obj.owner),
    }


def _planned_quiz_round_summary(plan: PlannedQuizRound) -> dict[str, Any]:
    deliverable_status = _planned_quiz_deliverable_status(plan)
    return {
        "id": plan.id,
        "quiz_date": _datetime_payload(plan.quiz_date),
        "quizmaster_id": plan.quizmaster_id,
        "quizmaster": _user_summary(plan.quizmaster),
        "theme": plan.theme,
        "brief": plan.brief,
        "source_playlist_url": plan.source_playlist_url,
        "due_at": _datetime_payload(plan.due_at),
        "status": plan.status,
        "round_id": plan.round_id,
        "round": _round_summary(plan.round) if plan.round else None,
        "export_id": plan.export_id,
        "export": _round_export_summary(plan.export) if plan.export else None,
        "deliverable_status": deliverable_status,
        "missing_deliverables": deliverable_status["missing"],
        "due_warning": deliverable_status["due_warning"],
        "blocked_close_to_due": deliverable_status["blocked_close_to_due"],
        "created_at": _datetime_payload(plan.created_at),
        "updated_at": _datetime_payload(plan.updated_at),
    }


def _seed_source_run_summary(run: SeedSourceRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "seed_source_id": run.seed_source_id,
        "status": run.status,
        "started_at": _datetime_payload(run.started_at),
        "completed_at": _datetime_payload(run.completed_at),
        "songs_seen": run.songs_seen,
        "songs_imported": run.songs_imported,
        "error_message": run.error_message,
        "notes": run.notes,
    }


def _seed_source_summary(source: SeedSource, include_runs: bool = False) -> dict[str, Any]:
    """Summarize a seed source and optionally include recent run history.

    Args:
        source: Seed source model to serialize.
        include_runs: When true, include up to 20 recent runs and derive
            latest_run from that fetched list. When false, only latest_run is
            queried.

    Returns:
        Dictionary payload suitable for MCP and automation responses.
    """
    ordered_runs = source.runs.order_by(SeedSourceRun.started_at.desc(), SeedSourceRun.id.desc())
    if include_runs:
        runs = ordered_runs.limit(20).all()
        latest_run = runs[0] if runs else None
    else:
        runs = []
        latest_run = ordered_runs.first()
    payload = {
        "id": source.id,
        "name": source.name,
        "source_type": source.source_type,
        "provider": source.provider,
        "url": source.url,
        "cadence": source.cadence,
        "active": source.active,
        "priority": source.priority,
        "notes": source.notes,
        "created_at": _datetime_payload(source.created_at),
        "updated_at": _datetime_payload(source.updated_at),
        "latest_run": _seed_source_run_summary(latest_run) if latest_run else None,
    }
    if include_runs:
        payload["runs"] = [_seed_source_run_summary(run) for run in runs]
    return payload


def _find_user(user_id: int | None = None) -> User:
    if user_id is not None:
        user = db.session.get(User, user_id)
        if not user:
            raise AutomationError(f"User {user_id} was not found.")
        return user

    users = User.query.order_by(User.id).limit(2).all()
    if len(users) == 1:
        return users[0]
    if not users:
        raise AutomationError(
            "No users exist yet. Create a user before generating user-owned assets."
        )
    raise AutomationError(
        "Multiple users exist. Pass user_id so the action uses the right account."
    )


def _find_user_by_query(user_query: str) -> User:
    normalized_query = (user_query or "").strip()
    if not normalized_query:
        raise AutomationError("Enter a username or email address to share with.")
    lowered_query = normalized_query.lower()
    user = User.query.filter(
        or_(
            func.lower(User.username) == lowered_query,
            func.lower(User.email) == lowered_query,
        )
    ).first()
    if not user:
        raise AutomationError("No quizmaster found for that username or email address.")
    return user


def _parse_external_id(service_name: str, item_type: str, value: str) -> str:
    service = service_name.lower()
    item = item_type.lower()
    stripped = value.strip()
    if service == "spotify":
        match = re.search(rf"spotify\.com/{item}/([A-Za-z0-9]+)", stripped)
        if match:
            return match.group(1)
        match = re.search(rf"spotify:{item}:([A-Za-z0-9]+)", stripped)
        if match:
            return match.group(1)
    if service == "deezer":
        match = re.search(r"deezer\.page\.link/([A-Za-z0-9]+)", stripped)
        if match:
            return match.group(1)
        match = re.search(rf"deezer\.com/(?:[a-z]{{2}}/)?{item}/(\d+)", stripped)
        if match:
            return match.group(1)
    return stripped.split("?")[0].rstrip("/")


def _attach_tags(song: Song, tag_names: Iterable[str] | None) -> None:
    for raw_name in tag_names or []:
        tag_name = raw_name.strip()
        if not tag_name:
            continue
        tag = Tag.query.filter(Tag.name.ilike(tag_name)).first()
        if not tag:
            tag = Tag(name=tag_name)
            db.session.add(tag)
            db.session.flush()
        if tag not in song.tags:
            song.tags.append(tag)


def _snake_case(value: str) -> str:
    value = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return value.lower()


def _model_registry() -> dict[str, type[db.Model]]:
    registry: dict[str, type[db.Model]] = {}
    for value in vars(datastore_models).values():
        if not isinstance(value, type):
            continue
        if value is db.Model or not issubclass(value, db.Model):
            continue
        mapper = sa_inspect(value, raiseerr=False)
        if mapper is None or getattr(value, "__table__", None) is None:
            continue
        canonical = _snake_case(value.__name__)
        registry[canonical] = value
        registry[value.__name__] = value
        registry[value.__name__.lower()] = value
        registry[value.__tablename__] = value
    return registry


def _canonical_model_key(model: type[db.Model]) -> str:
    return _snake_case(model.__name__)


def _get_model(object_type: str) -> type[db.Model]:
    if not object_type:
        raise AutomationError("object_type is required.")
    model = _model_registry().get(object_type)
    if not model:
        allowed = sorted({_canonical_model_key(model) for model in _model_registry().values()})
        raise AutomationError(f"Unknown object_type '{object_type}'. Allowed values: {allowed}")
    return model


def _column_map(model: type[db.Model]) -> dict[str, Any]:
    return {column.key: column for column in sa_inspect(model).columns}


def _primary_key_columns(model: type[db.Model]) -> list[Any]:
    return list(sa_inspect(model).primary_key)


def _is_sensitive_field(field_name: str) -> bool:
    lowered = field_name.lower()
    return any(marker in lowered for marker in ("password", "token", "secret"))


def _json_value(value: Any, *, sensitive: bool = False, include_sensitive: bool = False) -> Any:
    if sensitive and value is not None and not include_sensitive:
        return "[redacted]"
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _serialize_model(instance: db.Model, *, include_sensitive: bool = False) -> dict[str, Any]:
    data = {}
    for column in sa_inspect(instance.__class__).columns:
        value = getattr(instance, column.key)
        data[column.key] = _json_value(
            value,
            sensitive=_is_sensitive_field(column.key),
            include_sensitive=include_sensitive,
        )
    return data


def _coerce_column_value(column: Any, value: Any) -> Any:
    if value is None:
        return None
    try:
        python_type = column.type.python_type
    except NotImplementedError:
        return value

    if python_type is datetime:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            normalized = value.replace("Z", "+00:00")
            return datetime.fromisoformat(normalized)
        raise AutomationError(f"{column.key} must be an ISO datetime string.")
    if python_type is bool and isinstance(value, str):
        lowered = value.lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    if python_type in {int, float, str, bool} and not isinstance(value, python_type):
        return python_type(value)
    return value


def _identity_for_object(model: type[db.Model], object_id: Any) -> Any:
    primary_key = _primary_key_columns(model)
    if not primary_key:
        raise AutomationError(f"{_canonical_model_key(model)} does not have a primary key.")

    if isinstance(object_id, dict):
        missing = [column.key for column in primary_key if column.key not in object_id]
        if missing:
            raise AutomationError(f"Missing primary key field(s): {missing}")
        values = [_coerce_column_value(column, object_id[column.key]) for column in primary_key]
    elif len(primary_key) == 1:
        values = [_coerce_column_value(primary_key[0], object_id)]
    elif isinstance(object_id, list):
        if len(object_id) != len(primary_key):
            raise AutomationError(
                f"Composite primary key requires {len(primary_key)} values in order."
            )
        values = [
            _coerce_column_value(column, object_id[index])
            for index, column in enumerate(primary_key)
        ]
    else:
        names = [column.key for column in primary_key]
        raise AutomationError(f"Composite primary key requires an object with keys {names}.")

    return values[0] if len(values) == 1 else tuple(values)


def _get_datastore_instance(model: type[db.Model], object_id: Any) -> db.Model:
    instance = db.session.get(model, _identity_for_object(model, object_id))
    if not instance:
        raise AutomationError(f"{_canonical_model_key(model)} {object_id} was not found.")
    return instance


def _apply_datastore_filters(query: Any, model: type[db.Model], filters: dict[str, Any] | None) -> Any:
    columns = _column_map(model)
    for field_name, raw_value in (filters or {}).items():
        column = columns.get(field_name)
        if column is None:
            raise AutomationError(f"Unknown filter field '{field_name}'.")
        query = query.filter(getattr(model, field_name) == _coerce_column_value(column, raw_value))
    return query


def _assign_datastore_fields(instance: db.Model, fields: dict[str, Any], *, creating: bool) -> None:
    if not fields:
        raise AutomationError("fields must not be empty.")

    model = instance.__class__
    columns = _column_map(model)
    primary_keys = {column.key for column in _primary_key_columns(model)}
    for field_name, raw_value in fields.items():
        column = columns.get(field_name)
        if column is None:
            raise AutomationError(f"Unknown field '{field_name}'.")
        if not creating and field_name in primary_keys:
            raise AutomationError("Primary key fields cannot be updated.")
        setattr(instance, field_name, _coerce_column_value(column, raw_value))


def datastore_schema() -> dict[str, Any]:
    """Describe datastore objects available through generic MCP CRUD tools."""
    models_by_key = {
        _canonical_model_key(model): model for model in _model_registry().values()
    }
    objects = []
    for object_type, model in sorted(models_by_key.items()):
        mapper = sa_inspect(model)
        objects.append(
            {
                "object_type": object_type,
                "table": model.__tablename__,
                "primary_key": [column.key for column in mapper.primary_key],
                "columns": [
                    {
                        "name": column.key,
                        "type": str(column.type),
                        "nullable": column.nullable,
                        "primary_key": column.primary_key,
                        "sensitive": _is_sensitive_field(column.key),
                    }
                    for column in mapper.columns
                ],
            }
        )
    return {"object_types": [item["object_type"] for item in objects], "objects": objects}


def list_datastore_objects(
    object_type: str,
    filters: dict[str, Any] | None = None,
    limit: int = 50,
    offset: int = 0,
    order_by: str | None = None,
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """List persisted rows for a mapped datastore object."""
    if limit < 1 or limit > 500:
        raise AutomationError("limit must be between 1 and 500.")
    if offset < 0:
        raise AutomationError("offset must not be negative.")

    model = _get_model(object_type)
    query = _apply_datastore_filters(model.query, model, filters)
    total = query.count()

    if order_by:
        descending = order_by.startswith("-")
        field_name = order_by[1:] if descending else order_by
        if field_name not in _column_map(model):
            raise AutomationError(f"Unknown order_by field '{field_name}'.")
        column = getattr(model, field_name)
        query = query.order_by(column.desc() if descending else column.asc())
    else:
        primary_key = _primary_key_columns(model)
        if primary_key:
            query = query.order_by(*[getattr(model, column.key).asc() for column in primary_key])

    rows = query.offset(offset).limit(limit).all()
    return {
        "object_type": _canonical_model_key(model),
        "count": len(rows),
        "total": total,
        "limit": limit,
        "offset": offset,
        "objects": [_serialize_model(row, include_sensitive=include_sensitive) for row in rows],
    }


def get_datastore_object(
    object_type: str,
    object_id: Any,
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """Fetch a single persisted datastore object by primary key."""
    model = _get_model(object_type)
    instance = _get_datastore_instance(model, object_id)
    return {
        "object_type": _canonical_model_key(model),
        "object": _serialize_model(instance, include_sensitive=include_sensitive),
    }


def create_datastore_object(
    object_type: str,
    fields: dict[str, Any],
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """Create a persisted datastore object from scalar column fields."""
    model = _get_model(object_type)
    instance = model()
    _assign_datastore_fields(instance, fields, creating=True)
    db.session.add(instance)
    db.session.commit()
    return {
        "created": True,
        "object_type": _canonical_model_key(model),
        "object": _serialize_model(instance, include_sensitive=include_sensitive),
    }


def update_datastore_object(
    object_type: str,
    object_id: Any,
    fields: dict[str, Any],
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """Update scalar column fields for a persisted datastore object."""
    model = _get_model(object_type)
    instance = _get_datastore_instance(model, object_id)
    _assign_datastore_fields(instance, fields, creating=False)
    db.session.commit()
    return {
        "updated": True,
        "object_type": _canonical_model_key(model),
        "object": _serialize_model(instance, include_sensitive=include_sensitive),
    }


def delete_datastore_object(object_type: str, object_id: Any) -> dict[str, Any]:
    """Delete a persisted datastore object by primary key."""
    model = _get_model(object_type)
    instance = _get_datastore_instance(model, object_id)
    serialized = _serialize_model(instance)
    db.session.delete(instance)
    db.session.commit()
    return {
        "deleted": True,
        "object_type": _canonical_model_key(model),
        "object": serialized,
    }


def add_song(
    title: str,
    artist: str,
    album_name: str | None = None,
    genre: str | None = None,
    year: int | None = None,
    preview_url: str | None = None,
    cover_url: str | None = None,
    spotify_id: str | None = None,
    deezer_id: str | None = None,
    isrc: str | None = None,
    tags: list[str] | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    """Add or update a song in the local catalog."""
    if not title or not artist:
        raise AutomationError("Both title and artist are required.")

    existing = None
    if isrc:
        existing = Song.query.filter_by(isrc=isrc).first()
    if not existing and spotify_id:
        existing = Song.query.filter_by(spotify_id=spotify_id).first()
    if not existing and deezer_id:
        existing = Song.query.filter_by(deezer_id=str(deezer_id)).first()

    song = existing or Song(title=title.strip(), artist=artist.strip())
    song.title = title.strip()
    song.artist = artist.strip()
    song.album_name = album_name or song.album_name
    song.genre = genre or song.genre
    song.year = year or song.year
    song.preview_url = preview_url or song.preview_url
    song.cover_url = cover_url or song.cover_url
    song.spotify_id = spotify_id or song.spotify_id
    song.deezer_id = str(deezer_id) if deezer_id else song.deezer_id
    song.isrc = isrc or song.isrc
    song.source = source or song.source or "manual"
    _attach_tags(song, tags)

    if not existing:
        db.session.add(song)
    db.session.commit()
    return {"created": existing is None, "song": _song_summary(song)}


def _find_songs_cache_key(**kwargs: Any) -> tuple[Any, ...]:
    """Build a stable cache key from normalized search arguments."""
    normalized = []
    for key in sorted(kwargs):
        value = kwargs[key]
        if isinstance(value, list):
            value = tuple(value)
        normalized.append((key, value))
    return tuple(normalized)


def _cache_get(cache_key: tuple[Any, ...]) -> dict[str, Any] | None:
    """Return a cached search payload when it exists and is still fresh."""
    with _FIND_SONGS_CACHE_LOCK:
        cached = _FIND_SONGS_CACHE.get(cache_key)
        if not cached:
            return None
        cached_at, payload = cached
        if monotonic() - cached_at > SEARCH_CACHE_TTL_SECONDS:
            _FIND_SONGS_CACHE.pop(cache_key, None)
            return None
        result = deepcopy(payload)
    result["cache"] = {
        "hit": True,
        "ttl_seconds": SEARCH_CACHE_TTL_SECONDS,
        "scope": "process",
    }
    return result


def _cache_set(cache_key: tuple[Any, ...], payload: dict[str, Any]) -> None:
    """Store a search payload while bounding the process-local cache size."""
    with _FIND_SONGS_CACHE_LOCK:
        if len(_FIND_SONGS_CACHE) >= SEARCH_CACHE_MAX_ENTRIES:
            oldest_key = min(_FIND_SONGS_CACHE, key=lambda key: _FIND_SONGS_CACHE[key][0])
            _FIND_SONGS_CACHE.pop(oldest_key, None)
        _FIND_SONGS_CACHE[cache_key] = (monotonic(), deepcopy(payload))


def _normalized_search_terms(*values: str | None) -> list[str]:
    """Split user-supplied search fields into lowercase relevance terms."""
    terms: list[str] = []
    for value in values:
        if value:
            terms.extend(re.findall(r"[\w'-]+", value.casefold()))
    return [term for term in terms if len(term) > 1]


def _preview_available(song: Song) -> bool:
    """Return whether a song has any playable preview URL."""
    return bool(
        song.preview_url
        or song.spotify_preview_url
        or song.deezer_preview_url
        or song.apple_preview_url
        or song.youtube_preview_url
    )


def _song_relevance(song: Song, terms: list[str]) -> tuple[int, list[str]]:
    """Score a song against search terms and describe matched fields."""
    if not terms:
        return 0, []
    title = (song.title or "").casefold()
    artist = (song.artist or "").casefold()
    album = (song.album_name or "").casefold()
    genre = (song.genre or "").casefold()
    tags = [tag.name.casefold() for tag in song.tags if tag.name]
    score = 0
    reasons: list[str] = []

    for term in terms:
        if title == term:
            score += 100
            reasons.append("exact title")
        elif title.startswith(term):
            score += 60
            reasons.append("title prefix")
        elif term in title:
            score += 35
            reasons.append("title match")

        if artist == term:
            score += 80
            reasons.append("exact artist")
        elif artist.startswith(term):
            score += 45
            reasons.append("artist prefix")
        elif term in artist:
            score += 25
            reasons.append("artist match")

        if genre and term in genre:
            score += 20
            reasons.append("genre match")
        if album and term in album:
            score += 10
            reasons.append("album match")
        if any(term in tag for tag in tags):
            score += 25
            reasons.append("tag match")
        if song.year and term == str(song.year):
            score += 10
            reasons.append("year match")

    if _preview_available(song):
        score += 5
    if not song.used_count:
        score += 5
    return score, sorted(set(reasons))


def _song_summary_with_search(song: Song, terms: list[str]) -> dict[str, Any]:
    """Return a song summary enriched with relevance score and reasons."""
    score, reasons = _song_relevance(song, terms)
    summary = _song_summary(song)
    summary["search_score"] = score
    summary["match_reasons"] = reasons
    return summary


def _facet_counts(songs: Sequence[Song]) -> dict[str, list[dict[str, Any]]]:
    """Aggregate genre, decade, tag, and preview facets for search results."""
    genres: dict[str, int] = {}
    decades: dict[str, int] = {}
    tags: dict[str, int] = {}
    preview = {"with_preview": 0, "without_preview": 0}
    for song in songs:
        if song.genre:
            genres[song.genre] = genres.get(song.genre, 0) + 1
        decade = _song_decade(song.year)
        if decade is not None:
            label = f"{decade}s"
            decades[label] = decades.get(label, 0) + 1
        for tag in song.tags:
            if tag.name:
                tags[tag.name] = tags.get(tag.name, 0) + 1
        preview["with_preview" if _preview_available(song) else "without_preview"] += 1

    def top_items(values: dict[str, int], limit: int = 20) -> list[dict[str, Any]]:
        ordered = sorted(values.items(), key=lambda item: (-item[1], item[0].casefold()))
        return [{"value": value, "count": count} for value, count in ordered[:limit]]

    return {
        "genres": top_items(genres),
        "decades": top_items(decades),
        "tags": top_items(tags),
        "preview": [{"value": key, "count": count} for key, count in preview.items()],
    }


def _autocomplete_suggestions(songs: Sequence[Song], query: str | None) -> list[dict[str, Any]]:
    """Build prefix suggestions from the candidate song set."""
    prefix = (query or "").strip().casefold()
    if len(prefix) < 2:
        return []
    buckets: dict[tuple[str, str], int] = {}
    for song in songs:
        candidates = (
            ("title", song.title),
            ("artist", song.artist),
            ("genre", song.genre),
            *[("tag", tag.name) for tag in song.tags if tag.name],
        )
        for kind, value in candidates:
            if value and value.casefold().startswith(prefix):
                key = (kind, value)
                buckets[key] = buckets.get(key, 0) + 1
    ordered = sorted(buckets.items(), key=lambda item: (-item[1], item[0][1].casefold()))
    return [
        {"type": kind, "value": value, "count": count}
        for (kind, value), count in ordered[:10]
    ]


def find_songs(
    query: str | None = None,
    title: str | None = None,
    artist: str | None = None,
    genre: str | None = None,
    tag: str | None = None,
    tags: list[str] | None = None,
    year: int | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    tempo_min: float | None = None,
    tempo_max: float | None = None,
    has_preview: bool | None = None,
    unused_only: bool = False,
    offset: int = 0,
    order_by: str = "artist",
    spotify_id: str | None = None,
    deezer_id: str | None = None,
    isrc: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Search the local catalog before adding or importing tracks.

    Supports text, tag, year, tempo, preview, usage, and external-ID filters.
    The response includes matching songs plus facets, suggestions, analytics,
    and process-local cache metadata.
    """
    if limit < 1 or limit > 100:
        raise AutomationError("limit must be between 1 and 100.")
    if offset < 0:
        raise AutomationError("offset must not be negative.")
    normalized_tags = [item.strip() for item in (tags or []) if item and item.strip()]
    if tag and tag.strip():
        normalized_tags.append(tag.strip())
    if tempo_min is not None and tempo_max is not None and float(tempo_min) > float(tempo_max):
        raise AutomationError("tempo_min must be less than or equal to tempo_max.")
    cache_key = _find_songs_cache_key(
        database_uri=current_app.config.get("SQLALCHEMY_DATABASE_URI"),
        query=query,
        title=title,
        artist=artist,
        genre=genre,
        tags=normalized_tags,
        year=year,
        year_min=year_min,
        year_max=year_max,
        tempo_min=tempo_min,
        tempo_max=tempo_max,
        has_preview=has_preview,
        unused_only=unused_only,
        offset=offset,
        order_by=order_by,
        spotify_id=spotify_id,
        deezer_id=deezer_id,
        isrc=isrc,
        limit=limit,
    )
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    started_at = monotonic()

    filters = []
    if query:
        pattern = f"%{query.strip()}%"
        filters.append(or_(
            Song.title.ilike(pattern),
            Song.artist.ilike(pattern),
            Song.genre.ilike(pattern),
            Song.album_name.ilike(pattern),
            Song.tags.any(Tag.name.ilike(pattern)),
        ))
    if title:
        filters.append(Song.title.ilike(f"%{title.strip()}%"))
    if artist:
        filters.append(Song.artist.ilike(f"%{artist.strip()}%"))
    if genre:
        filters.append(Song.genre.ilike(genre.strip()))
    if normalized_tags:
        for tag_name in normalized_tags:
            filters.append(Song.tags.any(Tag.name.ilike(f"%{tag_name}%")))
    if year is not None:
        filters.append(Song.year == int(year))
    if year_min is not None:
        filters.append(Song.year >= int(year_min))
    if year_max is not None:
        filters.append(Song.year <= int(year_max))
    if tempo_min is not None:
        filters.append(Song.tempo >= float(tempo_min))
    if tempo_max is not None:
        filters.append(Song.tempo <= float(tempo_max))
    if has_preview is True:
        filters.append(or_(
            Song.preview_url.isnot(None),
            Song.spotify_preview_url.isnot(None),
            Song.deezer_preview_url.isnot(None),
            Song.apple_preview_url.isnot(None),
            Song.youtube_preview_url.isnot(None),
        ))
    elif has_preview is False:
        filters.extend([
            Song.preview_url.is_(None),
            Song.spotify_preview_url.is_(None),
            Song.deezer_preview_url.is_(None),
            Song.apple_preview_url.is_(None),
            Song.youtube_preview_url.is_(None),
        ])
    if unused_only:
        filters.append(or_(Song.used_count == 0, Song.used_count.is_(None)))
    if spotify_id:
        filters.append(Song.spotify_id == spotify_id)
    if deezer_id:
        filters.append(Song.deezer_id == str(deezer_id))
    if isrc:
        filters.append(Song.isrc == isrc)

    song_query = Song.query.options(selectinload(Song.tags))
    for condition in filters:
        song_query = song_query.filter(condition)
    total = song_query.count()

    descending = order_by.startswith("-")
    field_name = order_by[1:] if descending else order_by
    if field_name == "artist" and query:
        field_name = "relevance"
        descending = True
    allowed_order = {
        "relevance": None,
        "artist": Song.artist,
        "title": Song.title,
        "genre": Song.genre,
        "year": Song.year,
        "used_count": Song.used_count,
        "last_used": Song.last_used,
        "id": Song.id,
    }
    column = allowed_order.get(field_name)
    if field_name not in allowed_order:
        raise AutomationError(
            "order_by must be one of relevance, artist, title, genre, year, used_count, last_used, id."
        )
    terms = _normalized_search_terms(query, title, artist, genre, *normalized_tags)
    facet_candidates = (
        song_query
        .order_by(Song.artist.asc(), Song.title.asc(), Song.id.asc())
        .limit(SEARCH_RELEVANCE_CANDIDATE_LIMIT)
        .all()
    )

    if field_name == "relevance":
        candidates = facet_candidates
        candidates.sort(
            key=lambda song: (
                -_song_relevance(song, terms)[0],
                song.used_count or 0,
                (song.artist or "").casefold(),
                (song.title or "").casefold(),
            ),
        )
        songs = candidates[offset:offset + limit]
    else:
        assert column is not None
        song_query = song_query.order_by(column.desc() if descending else column.asc())
        if field_name not in {"artist", "title"}:
            song_query = song_query.order_by(Song.artist.asc(), Song.title.asc())
        songs = song_query.offset(offset).limit(limit).all()

    elapsed_ms = (monotonic() - started_at) * 1000
    result = {
        "count": len(songs),
        "total": total,
        "limit": limit,
        "offset": offset,
        "filters": {
            "query": query,
            "title": title,
            "artist": artist,
            "genre": genre,
            "tags": normalized_tags,
            "year": year,
            "year_min": year_min,
            "year_max": year_max,
            "tempo_min": tempo_min,
            "tempo_max": tempo_max,
            "has_preview": has_preview,
            "unused_only": unused_only,
            "spotify_id": spotify_id,
            "deezer_id": deezer_id,
            "isrc": isrc,
            "order_by": order_by,
            "effective_order_by": "relevance" if field_name == "relevance" else order_by,
        },
        "facets": _facet_counts(facet_candidates),
        "suggestions": _autocomplete_suggestions(facet_candidates, query),
        "analytics": {
            "ranking": "relevance" if field_name == "relevance" else "field",
            "candidate_count": len(facet_candidates),
            "facet_sample_limit": SEARCH_RELEVANCE_CANDIDATE_LIMIT,
            "duration_ms": round(elapsed_ms, 3),
        },
        "cache": {
            "hit": False,
            "ttl_seconds": SEARCH_CACHE_TTL_SECONDS,
            "scope": "process",
        },
        "songs": [_song_summary_with_search(song, terms) for song in songs],
    }
    _cache_set(cache_key, result)
    return result


def import_catalog_item(
    service_name: str,
    item_type: str,
    item_id_or_url: str,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Import a track, album, or playlist from Spotify or Deezer."""
    service = service_name.lower()
    item = item_type.lower()
    external_id = _parse_external_id(service, item, item_id_or_url)
    if service == "spotify":
        user = _find_user(user_id)
        with current_app.test_request_context():
            login_user(user)
            try:
                result = ImportHelper.import_item(service, item, external_id)
            finally:
                logout_user()
    else:
        result = ImportHelper.import_item(service, item, external_id)

    if result.get("error_count", 0) > 0:
        current_app.logger.warning("Import completed with errors: %s", result.get("errors", []))
    return {"service_name": service, "item_type": item, "item_id": external_id, "result": result}


def _songs_for_round(
    round_type: str,
    count: int,
    criteria: str | None = None,
    song_ids: list[int] | None = None,
) -> tuple[str, str, list[Song]]:
    from musicround.routes.generate import (
        get_random_songs,
        get_random_songs_from_decade,
        get_random_songs_from_genre,
        get_random_songs_from_least_used_decade,
        get_random_songs_from_least_used_genre,
        get_songs_by_tag,
    )

    normalized = round_type.lower().strip()
    if song_ids:
        songs_by_id = {song.id: song for song in Song.query.filter(Song.id.in_(song_ids)).all()}
        songs = [songs_by_id[song_id] for song_id in song_ids if song_id in songs_by_id]
        if len(songs) != len(song_ids):
            missing = sorted(set(song_ids) - set(songs_by_id))
            raise AutomationError(f"Unknown song IDs: {missing}")
        return "Manual", "Explicit song selection", songs[:count]

    if normalized == "random":
        return "Random", "Random Selection", get_random_songs(count)
    if normalized == "genre":
        if criteria:
            return "Genre", criteria, get_random_songs_from_genre(criteria, x=count)
        songs, chosen = get_random_songs_from_least_used_genre(count)
        return "Genre", chosen or "Least Used Genre", songs
    if normalized == "decade":
        if criteria:
            return "Decade", criteria, get_random_songs_from_decade(criteria, x=count)
        songs, chosen = get_random_songs_from_least_used_decade(count)
        return "Decade", chosen or "Least Used Decade", songs
    if normalized == "tag":
        if not criteria:
            raise AutomationError("Tag rounds require criteria with the tag name.")
        return "Tag", criteria, get_songs_by_tag(criteria, count)
    raise AutomationError("round_type must be one of random, genre, decade, tag, or manual.")


def create_round(
    name: str | None = None,
    round_type: str = "random",
    count: int = 8,
    criteria: str | None = None,
    song_ids: list[int] | None = None,
    user_id: int | None = None,
    visibility: str = "private",
) -> dict[str, Any]:
    """Create and persist a quiz round."""
    if count < 1:
        raise AutomationError("count must be at least 1.")
    if visibility not in {"private", "shared", "public"}:
        raise AutomationError("visibility must be private, shared, or public.")

    resolved_type, resolved_criteria, songs = _songs_for_round(
        round_type, count, criteria, song_ids
    )
    if not songs:
        raise AutomationError("No songs matched the requested round criteria.")

    owner = _find_user(user_id) if user_id is not None else None
    round_obj = Round(
        name=name,
        user_id=owner.id if owner else None,
        visibility=visibility,
        round_type=resolved_type,
        round_criteria_used=resolved_criteria,
        songs=",".join(str(song.id) for song in songs),
        created_at=datetime.utcnow(),
    )
    db.session.add(round_obj)
    for song in songs:
        song.used_count = (song.used_count or 0) + 1
        song.last_used = datetime.utcnow()
    db.session.commit()
    return {"round": _round_summary(round_obj)}


def rename_round(
    round_id: int,
    name: str | None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Rename a persisted round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    actor_id = _validate_round_editor(round_obj, actor_user_id)
    previous_name = round_obj.name
    next_name = name.strip() if name and name.strip() else None
    round_obj.name = next_name
    if previous_name != next_name:
        _record_round_access_event(
            round_obj,
            "round_name_updated",
            actor_user_id=actor_id,
            details=json.dumps({
                "previous_name": previous_name,
                "new_name": next_name,
            }, sort_keys=True),
        )
    db.session.commit()
    return {"round": _round_summary(round_obj)}


def round_review_payload(
    round_id: int,
    user_id: int | None = None,
    months: int = 3,
) -> dict[str, Any]:
    """Return a complete review packet before a round is scheduled or sent."""
    if months < 1 or months > 24:
        raise AutomationError("months must be between 1 and 24.")

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    user = _find_user(user_id) if user_id is not None else None
    window_start = datetime.utcnow() - timedelta(days=months * 31)
    songs = []
    for position, song in enumerate(_ordered_round_songs(round_obj), start=1):
        songs.append({
            "position": position,
            "song": _song_summary(song),
            "preview_status": _round_preview_status(song),
            "usage_warning": _song_usage_warning(song, window_start, user_id=user.id if user else None),
        })

    mp3_path = round_mp3_path(round_id)
    pdf_path = round_pdf_path(round_id)
    quality = None
    quality_error = None
    try:
        quality = round_repair_report(round_id=round_id, user_id=user.id if user else None)
    except AutomationError as exc:
        quality_error = str(exc)

    review_gate = {
        # No approval step: a round is deliverable whenever the quality check passes.
        "deliverable": bool(quality and quality.get("ok")),
        "status": round_obj.review_status or "draft",
        "requires_approval": False,
    }
    return {
        "round": _round_summary(round_obj),
        "review_gate": review_gate,
        "songs": songs,
        "audio_scripts": [
            _audio_script_summary(script)
            for script in RoundAudioScript.query.filter_by(round_id=round_id)
            .order_by(RoundAudioScript.created_at.desc(), RoundAudioScript.id.desc())
            .limit(25)
            .all()
        ],
        "assets": {
            "mp3": {
                "generated": bool(round_obj.mp3_generated),
                "exists": os.path.exists(mp3_path),
            },
            "pdf": {
                "generated": bool(round_obj.pdf_generated),
                "exists": os.path.exists(pdf_path),
            },
            "last_generated_at": _datetime_payload(round_obj.last_generated_at),
        },
        "quality": quality,
        "quality_error": quality_error,
        "repair_hints": [] if not quality else quality.get("hints", []),
        "usage_window_months": months,
    }


def assert_round_ready_for_delivery(
    round_id: int,
    admin_override_user_id: int | None = None,
    review_override_reason: str | None = None,
) -> dict[str, Any]:
    """Confirm the round exists; delivery no longer needs an approval step."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    return _require_round_delivery_review(
        round_obj,
        admin_override_user_id=admin_override_user_id,
        override_reason=review_override_reason,
    )


def set_round_owner(
    round_id: int,
    user_id: int | None,
    visibility: str | None = None,
) -> dict[str, Any]:
    """Assign or clear a round owner and optionally update visibility."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    owner = _find_user(user_id) if user_id is not None else None
    if visibility is not None and visibility not in {"private", "shared", "public"}:
        raise AutomationError("visibility must be private, shared, or public.")

    round_obj.user_id = owner.id if owner else None
    if visibility is not None:
        round_obj.visibility = visibility
    round_obj.updated_at = datetime.utcnow()
    db.session.commit()
    return {"round": _round_summary(round_obj)}


def share_round(
    round_id: int,
    user_id: int,
    role: str = "viewer",
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Grant a user access to a round for future collaboration workflows."""
    if role not in ROUND_SHARE_ROLES:
        raise AutomationError("role must be viewer, comment, editor, producer, or admin.")

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    user = _find_user(user_id)
    actor_user_id = _validate_round_access_actor(actor_user_id)
    if round_obj.user_id == user.id:
        raise AutomationError("The owner already has access to this round.")

    share = RoundShare.query.filter_by(round_id=round_id, user_id=user.id).first()
    created = share is None
    if not share:
        share = RoundShare(round_id=round_id, user_id=user.id)
        db.session.add(share)
    share.role = role
    round_obj.visibility = "shared"
    round_obj.updated_at = datetime.utcnow()
    event = _record_round_access_event(
        round_obj,
        "share_created" if created else "share_updated",
        actor_user_id=actor_user_id,
        target_user_id=user.id,
        role=role,
    )
    db.session.commit()
    return {
        "created": created,
        "share": _round_share_summary(share),
        "access_event": _round_access_event_summary(event),
        "round": _round_summary(round_obj),
    }


def invite_round_collaborator(
    round_id: int,
    user_query: str,
    role: str = "viewer",
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Grant a round share by resolving an existing quizmaster username or email."""
    user = _find_user_by_query(user_query)
    result = share_round(
        round_id,
        user.id,
        role=role,
        actor_user_id=actor_user_id,
    )
    result["matched_user"] = _user_summary(user)
    return result


def list_round_shares(round_id: int) -> dict[str, Any]:
    """List owner and explicit share grants for a round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    shares = round_obj.shares.order_by(RoundShare.id.asc()).all()
    return {
        "round_id": round_id,
        "visibility": round_obj.visibility,
        "owner": _user_summary(round_obj.owner),
        "count": len(shares),
        "shares": [_round_share_summary(share) for share in shares],
    }


def revoke_round_share(
    round_id: int,
    user_id: int,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Remove a user's explicit share grant from a round."""
    actor_user_id = _validate_round_access_actor(actor_user_id)
    share = RoundShare.query.filter_by(round_id=round_id, user_id=user_id).first()
    if not share:
        raise AutomationError(f"Round {round_id} is not shared with user {user_id}.")
    removed = _round_share_summary(share)
    round_obj = db.session.get(Round, round_id)
    db.session.delete(share)
    db.session.flush()
    event = None
    if round_obj:
        event = _record_round_access_event(
            round_obj,
            "share_revoked",
            actor_user_id=actor_user_id,
            target_user_id=user_id,
            role=removed.get("role"),
        )
    if round_obj and round_obj.visibility == "shared" and round_obj.shares.count() == 0:
        round_obj.visibility = "private"
        round_obj.updated_at = datetime.utcnow()
    db.session.commit()
    return {
        "revoked": True,
        "share": removed,
        "access_event": _round_access_event_summary(event) if event else None,
        "round": _round_summary(round_obj) if round_obj else None,
    }


def list_round_access_events(
    round_id: int,
    limit: int = 50,
    requester_user_id: int | None = None,
) -> dict[str, Any]:
    """List recent ownership and sharing audit events for a round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    _validate_round_access_requester(round_obj, requester_user_id)
    try:
        requested_limit = int(limit or 50)
    except (TypeError, ValueError) as exc:
        raise AutomationError("limit must be an integer.") from exc
    normalized_limit = max(1, min(requested_limit, 200))
    events = (
        RoundAccessEvent.query.filter_by(round_id=round_id)
        .filter(RoundAccessEvent.action != ROUND_PRESENCE_ACTION)
        .order_by(RoundAccessEvent.created_at.desc(), RoundAccessEvent.id.desc())
        .limit(normalized_limit)
        .all()
    )
    return {
        "round_id": round_id,
        "count": len(events),
        "events": [_round_access_event_summary(event) for event in events],
    }


def record_round_presence(
    round_id: int,
    user_id: int,
    source: str = "mcp",
) -> dict[str, Any]:
    """Record that a visible quizmaster recently viewed a round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    user = _find_user(user_id)
    _validate_round_comment_reader(round_obj, user.id)
    normalized_source = (source or "mcp").strip()[:40] or "mcp"
    event = (
        RoundAccessEvent.query.filter_by(
            round_id=round_id,
            actor_user_id=user.id,
            action=ROUND_PRESENCE_ACTION,
        )
        .order_by(RoundAccessEvent.created_at.desc(), RoundAccessEvent.id.desc())
        .first()
    )
    if event:
        event.created_at = datetime.utcnow()
        event.details = json.dumps({"source": normalized_source}, sort_keys=True)
    else:
        event = RoundAccessEvent(
            round_id=round_id,
            actor_user_id=user.id,
            action=ROUND_PRESENCE_ACTION,
            details=json.dumps({"source": normalized_source}, sort_keys=True),
        )
        db.session.add(event)
    db.session.commit()
    return {"presence": _round_presence_summary(event)}


def list_round_presence(
    round_id: int,
    requester_user_id: int | None,
    active_within_minutes: int = 5,
    limit: int = 20,
) -> dict[str, Any]:
    """List quizmasters recently active on a visible round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    _validate_round_comment_reader(round_obj, requester_user_id)
    try:
        minutes = int(active_within_minutes or 5)
        requested_limit = int(limit or 20)
    except (TypeError, ValueError) as exc:
        raise AutomationError("active_within_minutes and limit must be integers.") from exc
    normalized_minutes = max(1, min(minutes, 1440))
    normalized_limit = max(1, min(requested_limit, 100))
    since = datetime.utcnow() - timedelta(minutes=normalized_minutes)
    events = (
        RoundAccessEvent.query.filter_by(round_id=round_id, action=ROUND_PRESENCE_ACTION)
        .filter(RoundAccessEvent.created_at >= since)
        .options(joinedload(RoundAccessEvent.actor))
        .order_by(RoundAccessEvent.created_at.desc(), RoundAccessEvent.id.desc())
        .limit(normalized_limit)
        .all()
    )
    return {
        "round_id": round_id,
        "active_within_minutes": normalized_minutes,
        "count": len(events),
        "presence": [_round_presence_summary(event) for event in events],
    }


def add_round_comment(
    round_id: int,
    comment: str,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Add a lightweight collaborator comment to a round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    actor_id = _validate_round_commenter(round_obj, actor_user_id)
    normalized_comment = (comment or "").strip()
    if not normalized_comment:
        raise AutomationError("Comment text is required.")
    if len(normalized_comment) > 2000:
        raise AutomationError("Comment text must be 2000 characters or fewer.")
    event = _record_round_access_event(
        round_obj,
        "comment_added",
        actor_user_id=actor_id,
        details=json.dumps({"comment": normalized_comment}, sort_keys=True),
    )
    db.session.commit()
    return {
        "created": True,
        "comment": _round_comment_summary(event),
    }


def list_round_comments(
    round_id: int,
    limit: int = 50,
    requester_user_id: int | None = None,
) -> dict[str, Any]:
    """List collaborator comments for a round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    _validate_round_comment_reader(round_obj, requester_user_id)
    try:
        requested_limit = int(limit or 50)
    except (TypeError, ValueError) as exc:
        raise AutomationError("limit must be an integer.") from exc
    normalized_limit = max(1, min(requested_limit, 200))
    events = (
        RoundAccessEvent.query.filter_by(round_id=round_id, action="comment_added")
        .options(joinedload(RoundAccessEvent.actor))
        .order_by(RoundAccessEvent.created_at.desc(), RoundAccessEvent.id.desc())
        .limit(normalized_limit)
        .all()
    )
    comments = [_round_comment_summary(event) for event in events]
    return {
        "round_id": round_id,
        "count": len(comments),
        "comments": comments,
    }


def enable_round_public_link(
    round_id: int,
    actor_user_id: int | None = None,
    expires_at: datetime | str | None = None,
) -> dict[str, Any]:
    """Enable a token-based read-only public link for a round."""
    if not _public_round_links_enabled():
        raise AutomationError("Public round links are disabled in system settings.")
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    actor_id = _validate_round_manager(round_obj, actor_user_id)
    created = not bool(round_obj.public_token)
    if not round_obj.public_token:
        round_obj.public_token = _new_public_round_token()
        round_obj.public_token_created_at = datetime.utcnow()
    round_obj.public_token_expires_at = _parse_public_link_expires_at(expires_at)
    round_obj.updated_at = datetime.utcnow()
    event = _record_round_access_event(
        round_obj,
        "public_link_enabled" if created else "public_link_refreshed",
        actor_user_id=actor_id,
        details=json.dumps({"expires_at": _datetime_payload(round_obj.public_token_expires_at)}),
    )
    db.session.commit()
    return {
        "created": created,
        "public_token": round_obj.public_token,
        "public_url_path": f"/rounds/public/{round_obj.public_token}",
        "public_token_created_at": _datetime_payload(round_obj.public_token_created_at),
        "public_token_expires_at": _datetime_payload(round_obj.public_token_expires_at),
        "access_event": _round_access_event_summary(event),
        "round": _round_summary(round_obj),
    }


def disable_round_public_link(
    round_id: int,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Disable a token-based read-only public link for a round."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    actor_id = _validate_round_manager(round_obj, actor_user_id)
    had_public_link = bool(round_obj.public_token)
    round_obj.public_token = None
    round_obj.public_token_created_at = None
    round_obj.public_token_expires_at = None
    round_obj.updated_at = datetime.utcnow()
    event = _record_round_access_event(
        round_obj,
        "public_link_disabled",
        actor_user_id=actor_id,
    )
    db.session.commit()
    return {
        "disabled": had_public_link,
        "access_event": _round_access_event_summary(event),
        "round": _round_summary(round_obj),
    }


def get_public_round(public_token: str) -> dict[str, Any]:
    """Return read-only round data for an active public token."""
    token = (public_token or "").strip()
    if not token:
        raise AutomationError("public_token is required.")
    round_obj = Round.query.filter_by(public_token=token).first()
    if not round_obj or _public_round_link_expired(round_obj):
        raise AutomationError("Public round link was not found.")
    return {"round": _public_round_summary(round_obj)}


def register_seed_source(
    name: str,
    source_type: str,
    provider: str | None = None,
    url: str | None = None,
    cadence: str | None = None,
    priority: int = 100,
    active: bool = True,
    notes: str | None = None,
) -> dict[str, Any]:
    """Create or update a catalog seed source for chart/festival ingestion."""
    normalized_name = (name or "").strip()
    normalized_type = (source_type or "").strip().lower()
    normalized_provider = (provider or "").strip() or None
    if not normalized_name:
        raise AutomationError("name must not be empty.")
    allowed_source_types = {
        "airplay", "chart", "editorial", "festival", "curated", "playlist", "setlist",
    }
    if normalized_type not in allowed_source_types:
        raise AutomationError(
            "source_type must be airplay, chart, editorial, festival, curated, playlist, or setlist."
        )
    if priority < 0 or priority > 1000:
        raise AutomationError("priority must be between 0 and 1000.")

    source = SeedSource.query.filter_by(
        name=normalized_name,
        provider=normalized_provider,
    ).first()
    created = source is None
    if source is None:
        source = SeedSource(name=normalized_name, provider=normalized_provider)
        db.session.add(source)

    source.source_type = normalized_type
    source.url = (url or "").strip() or None
    source.cadence = (cadence or "").strip() or None
    source.priority = priority
    source.active = bool(active)
    source.notes = (notes or "").strip() or None
    source.updated_at = datetime.utcnow()
    db.session.commit()

    return {"created": created, "seed_source": _seed_source_summary(source, include_runs=True)}


def list_seed_sources(
    source_type: str | None = None,
    active: bool | None = True,
    include_runs: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """List configured chart/festival seed sources for agent planning."""
    if limit < 1 or limit > 500:
        raise AutomationError("limit must be between 1 and 500.")
    query = SeedSource.query
    if source_type:
        query = query.filter(SeedSource.source_type == source_type.strip().lower())
    if active is not None:
        query = query.filter(SeedSource.active.is_(bool(active)))
    sources = (
        query
        .order_by(SeedSource.priority.asc(), SeedSource.name.asc(), SeedSource.id.asc())
        .limit(limit)
        .all()
    )
    return {
        "count": len(sources),
        "sources": [_seed_source_summary(source, include_runs=include_runs) for source in sources],
    }


def seed_default_seed_sources() -> dict[str, Any]:
    """Create or update default chart and festival source registry entries."""
    seeded = []
    created_count = 0
    for definition in DEFAULT_SEED_SOURCE_DEFINITIONS:
        result = register_seed_source(**definition)
        created_count += 1 if result["created"] else 0
        seeded.append(result["seed_source"])

    return {
        "ok": True,
        "count": len(seeded),
        "created_count": created_count,
        "updated_count": len(seeded) - created_count,
        "sources": seeded,
        "hints": [
            "Default sources are registry metadata only; no songs are imported.",
            "Use fetch_seed_source_candidates for read-only source review before building provider-specific importers.",
        ],
    }


AUTO_ADDED_DEFAULT_SEED_PROVIDERS = frozenset({"apple-music-chart"})


def add_missing_default_seed_sources(
    providers: frozenset[str] = AUTO_ADDED_DEFAULT_SEED_PROVIDERS,
) -> dict[str, Any]:
    """Create missing default sources of the given providers, leaving existing rows untouched.

    Unlike :func:`seed_default_seed_sources` this never overwrites operator edits
    (active flag, priority, notes), so it is safe to run before every scheduled refresh.
    It is limited to an allowlist of providers so that other default sources an operator
    deleted on purpose are not recreated.
    """
    created = []
    for definition in DEFAULT_SEED_SOURCE_DEFINITIONS:
        if definition.get("provider") not in providers:
            continue
        name = definition["name"].strip()
        provider = (definition.get("provider") or "").strip() or None
        if SeedSource.query.filter_by(name=name, provider=provider).first() is not None:
            continue
        created.append(register_seed_source(**definition)["seed_source"])
    return {"created_count": len(created), "sources": created}


SETLISTFM_CURATED_SETTING = "setlistfm_curated_artists_synced_at"
SETLISTFM_CURATED_INTERVAL = timedelta(days=7)
SETLISTFM_CURATED_LOOKUPS_PER_RUN = 60
SETLISTFM_CURATED_PAGES = 3
SETLISTFM_CURATED_PRIORITY = 70


def sync_setlistfm_curated_artist_sources(
    now: datetime | None = None,
    max_lookups: int = SETLISTFM_CURATED_LOOKUPS_PER_RUN,
    force: bool = False,
) -> dict[str, Any]:
    """Create weekly setlist.fm sources for the curated evergreen artist list (create-only).

    The list lives in :mod:`musicround.helpers.setlistfm_artists`. Each artist without a
    source is looked up on MusicBrainz (exact name, narrowed by type and country); only
    an unambiguous match gets a source. Existing sources, including ones an operator
    paused or edited, are never touched. At most ``max_lookups`` MusicBrainz calls run
    per invocation (MusicBrainz allows one per second); the weekly timestamp is only set
    once every artist was tried, so a large list finishes over a few hourly runs.
    """
    from musicround.helpers.setlistfm_artists import curated_artists

    current_time = now or datetime.utcnow()
    if not current_app.config.get("SETLISTFM_API_KEY"):
        return {"status": "skipped", "reason": "SETLISTFM_API_KEY is not configured",
                "created_count": 0}
    if not force:
        last = SystemSetting.get(SETLISTFM_CURATED_SETTING)
        try:
            last_time = datetime.fromisoformat(last) if last else None
        except ValueError:
            last_time = None
        if last_time and current_time - last_time < SETLISTFM_CURATED_INTERVAL:
            return {"status": "skipped", "reason": "not_due", "created_count": 0}

    existing_names = {
        name for (name,) in db.session.query(SeedSource.name).filter(
            SeedSource.provider == "setlistfm"
        )
    }
    existing_urls = {
        url for (url,) in db.session.query(SeedSource.url).filter(
            SeedSource.provider == "setlistfm"
        )
    }
    created, unresolved = [], []
    lookups = 0
    complete = True
    for artist in curated_artists():
        name = f"setlist.fm live staples: {artist['name']}"
        if name in existing_names:
            continue
        if lookups >= max_lookups:
            complete = False
            break
        lookups += 1
        mbid = lastfm_charts.musicbrainz_find_artist(
            str(artist["name"]), artist_type=artist["type"], country=artist["country"]
        )
        if not mbid:
            unresolved.append(artist["name"])
            continue
        url = (
            f"https://api.setlist.fm/rest/1.0/artist/{mbid}/setlists"
            f"?pages={SETLISTFM_CURATED_PAGES}"
        )
        if url in existing_urls:
            continue
        register_seed_source(
            name=name,
            source_type="setlist",
            provider="setlistfm",
            url=url,
            cadence="weekly",
            priority=SETLISTFM_CURATED_PRIORITY,
            active=True,
            notes=f"Curated evergreen artist list ({artist['lists']}).",
        )
        existing_names.add(name)
        existing_urls.add(url)
        created.append(artist["name"])
    if complete:
        SystemSetting.set(SETLISTFM_CURATED_SETTING, current_time.isoformat())
    db.session.commit()
    return {
        "status": "synced" if complete else "partial",
        "lookups": lookups,
        "created_count": len(created),
        "created": created,
        "unresolved": unresolved,
    }


def record_seed_source_run(
    seed_source_id: int,
    status: str,
    songs_seen: int = 0,
    songs_imported: int = 0,
    error_message: str | None = None,
    notes: str | None = None,
    completed: bool = True,
) -> dict[str, Any]:
    """Record an import/read attempt for a seed source."""
    source = db.session.get(SeedSource, seed_source_id)
    if not source:
        raise AutomationError(f"Seed source {seed_source_id} was not found.")
    normalized_status = (status or "").strip().lower()
    if normalized_status not in {"planned", "running", "success", "partial", "failed"}:
        raise AutomationError("status must be planned, running, success, partial, or failed.")
    if songs_seen < 0 or songs_imported < 0:
        raise AutomationError("song counts must not be negative.")

    run = SeedSourceRun(
        seed_source_id=source.id,
        status=normalized_status,
        songs_seen=songs_seen,
        songs_imported=songs_imported,
        error_message=(error_message or "").strip() or None,
        notes=(notes or "").strip() or None,
        completed_at=datetime.utcnow() if completed else None,
    )
    db.session.add(run)
    source.updated_at = datetime.utcnow()
    db.session.commit()
    return {
        "recorded": True,
        "seed_source": _seed_source_summary(source),
        "run": _seed_source_run_summary(run),
    }


SEED_SOURCE_CANDIDATE_KEY_MAX_LENGTH = 128
SEED_SOURCE_CANDIDATE_TEXT_MAX_LENGTH = 300


def _seed_source_candidate_key(candidate: Mapping[str, Any]) -> str:
    """Build a stable source-local identity without trusting display text alone."""
    for name in (
        'isrc', 'spotify_id', 'deezer_id', 'apple_song_id', 'recording_mbid', 'omdb_track_id',
        'setlistfm_song_key',
    ):
        value = str(candidate.get(name) or '').strip()
        if value:
            key = f'{name}:{value.casefold()}'
            if len(key) > SEED_SOURCE_CANDIDATE_KEY_MAX_LENGTH:
                # setlist.fm medleys join dozens of song names; keep the key stable but bounded.
                digest = hashlib.sha256(value.casefold().encode('utf-8')).hexdigest()
                key = f'{name}:sha256:{digest}'
            return key
    identity = {
        'title': str(candidate.get('title') or '').strip().casefold(),
        'artist': str(candidate.get('artist') or '').strip().casefold(),
        'album_name': str(candidate.get('album_name') or '').strip().casefold(),
        'year': candidate.get('year'),
    }
    encoded = json.dumps(identity, sort_keys=True, ensure_ascii=True).encode('utf-8')
    return f'text:{hashlib.sha256(encoded).hexdigest()}'


def _seed_source_candidate_summary(candidate: SeedSourceCandidate) -> dict[str, Any]:
    return {
        'id': candidate.id,
        'seed_source_id': candidate.seed_source_id,
        'seed_source_run_id': candidate.seed_source_run_id,
        'title': candidate.title,
        'artist': candidate.artist,
        'album_name': candidate.album_name,
        'year': candidate.year,
        'duration_seconds': candidate.duration_seconds,
        'spotify_id': candidate.spotify_id,
        'deezer_id': candidate.deezer_id,
        'isrc': candidate.isrc,
        'recording_mbid': candidate.recording_mbid,
        'source_rank': candidate.source_rank,
        'source_score': candidate.source_score,
        'popularity': candidate.popularity,
        'needs_review': candidate.needs_review,
        'review_status': candidate.review_status,
        'review_notes': candidate.review_notes,
        'first_seen_at': _datetime_payload(candidate.first_seen_at),
        'last_seen_at': _datetime_payload(candidate.last_seen_at),
        'reviewed_at': _datetime_payload(candidate.reviewed_at),
    }


def persist_seed_source_candidates(
    source: SeedSource,
    run_id: int | None,
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Upsert a bounded review queue without importing catalog songs."""
    created_count = 0
    updated_count = 0
    stored: list[SeedSourceCandidate] = []
    now = datetime.utcnow()
    fields = (
        'title', 'artist', 'album_name', 'year', 'duration_seconds', 'spotify_id',
        'deezer_id', 'isrc', 'recording_mbid', 'source_rank', 'source_score',
        'popularity',
    )
    for payload in candidates:
        external_key = _seed_source_candidate_key(payload)
        candidate = SeedSourceCandidate.query.filter_by(
            seed_source_id=source.id,
            external_key=external_key,
        ).first()
        if candidate is None:
            candidate = SeedSourceCandidate(
                seed_source_id=source.id,
                external_key=external_key,
                title=(
                    str(payload.get('title') or '').strip() or 'Untitled candidate'
                )[:SEED_SOURCE_CANDIDATE_TEXT_MAX_LENGTH],
                first_seen_at=now,
                needs_review=bool(payload.get('needs_review')),
                review_status='pending',
            )
            db.session.add(candidate)
            created_count += 1
        else:
            updated_count += 1
        for field in fields:
            value = payload.get(field)
            if field in {
                'title', 'artist', 'album_name', 'spotify_id', 'deezer_id',
                'isrc', 'recording_mbid',
            }:
                value = str(value).strip() if value is not None else None
            if field in {'title', 'artist', 'album_name'} and value:
                value = value[:SEED_SOURCE_CANDIDATE_TEXT_MAX_LENGTH]
            if field == 'title' and not value:
                continue
            setattr(candidate, field, value)
        candidate.seed_source_run_id = run_id
        candidate.raw_metadata = json.dumps(dict(payload), sort_keys=True, ensure_ascii=True)
        candidate.last_seen_at = now
        if candidate.review_status == 'pending':
            candidate.needs_review = bool(payload.get('needs_review'))
        stored.append(candidate)
    db.session.commit()
    return {
        'created_count': created_count,
        'updated_count': updated_count,
        'candidates': [_seed_source_candidate_summary(candidate) for candidate in stored],
    }


def _seed_source_candidate_from_mapping(
    row: dict[str, Any],
    line_number: int,
) -> dict[str, Any] | None:
    title_keys = ("title", "song", "song_title", "track", "track_title", "name")
    artist_keys = ("artist", "artists", "artist_name", "performer", "act")
    normalized = {str(key).strip().casefold().replace(" ", "_"): value for key, value in row.items()}
    title = next((normalized[key] for key in title_keys if normalized.get(key)), None)
    artist = next((normalized[key] for key in artist_keys if normalized.get(key)), None)
    raw = json.dumps(row, sort_keys=True, ensure_ascii=True)
    return _playlist_candidate(line_number, raw, str(title or ""), str(artist or ""))


def _seed_source_candidates_from_json_payload(
    payload: Any,
    limit: int,
) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        for key in ("candidates", "tracks", "songs", "items", "results", "entries"):
            value = payload.get(key)
            if isinstance(value, list):
                payload = value
                break
        else:
            payload = [payload]
    if not isinstance(payload, list):
        return []

    candidates: list[dict[str, Any]] = []
    for line_number, row in enumerate(payload, start=1):
        if len(candidates) >= limit:
            break
        if isinstance(row, dict):
            candidate = _seed_source_candidate_from_mapping(row, line_number)
        elif isinstance(row, str):
            title, artist, confidence, issues = _split_playlist_line(row)
            candidate = _playlist_candidate(line_number, row, title, artist, confidence, issues)
        else:
            candidate = None
        if candidate:
            candidates.append(candidate)
    return candidates


def _strip_html_fragment(value: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", value, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _seed_source_candidates_from_spotify_top_html(
    text: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Parse Anna's Archive Spotify popularity table into reviewable rows."""
    if "track-name" not in text or "artist-names" not in text:
        return []

    candidates: list[dict[str, Any]] = []
    row_pattern = re.compile(r"<tr\b[^>]*>(.*?)</tr>", flags=re.IGNORECASE | re.DOTALL)
    cell_pattern = re.compile(
        r'<td\b[^>]*class="([^"]*)"[^>]*>(.*?)</td>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    for row_index, row_match in enumerate(row_pattern.finditer(text), start=1):
        if len(candidates) >= limit:
            break
        cells = {
            class_name: cell_html
            for class_name, cell_html in cell_pattern.findall(row_match.group(1))
        }
        track_html = cells.get("track-name")
        artist_html = cells.get("artist-names")
        if not track_html or not artist_html:
            continue

        spotify_id_match = re.search(r'<span[^>]*class="id-text"[^>]*>([^<\s]+)', track_html)
        title = _strip_html_fragment(re.split(r"<br\s*/?>", track_html, maxsplit=1, flags=re.IGNORECASE)[0])
        artist_parts = re.split(r"<br\s*/?>", artist_html, flags=re.IGNORECASE)
        artists = [
            _strip_html_fragment(part)
            for part in artist_parts
            if "id-text" not in part and _strip_html_fragment(part)
        ]
        candidate = _playlist_candidate(
            row_index,
            _strip_html_fragment(f"{' / '.join(artists)} - {title}"),
            title,
            " / ".join(artists),
        )
        if not candidate:
            continue

        rank = _strip_html_fragment(cells.get("rank", ""))
        popularity = _strip_html_fragment(cells.get("popularity", ""))
        isrc = _normalize_provider_isrc(_strip_html_fragment(cells.get("isrc", "")))
        album_name = _strip_html_fragment(
            re.split(
                r"<br\s*/?>",
                cells.get("album-name", ""),
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
        )
        candidate.update(
            {
                "source_rank": int(rank) if rank.isdigit() else None,
                "spotify_id": spotify_id_match.group(1) if spotify_id_match else None,
                "isrc": isrc,
                "popularity": int(popularity) if popularity.isdigit() else None,
                "album_name": album_name or None,
            }
        )
        candidates.append(candidate)
    return candidates


def _seed_source_candidates_from_official_charts_html(
    text: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Parse Official Charts track rows while ignoring navigation and page copy."""
    title_pattern = re.compile(
        r'<a\b[^>]*class="[^"]*\bchart-name\b[^"]*"[^>]*>(.*?)</a>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    artist_pattern = re.compile(
        r'class="chart-artist[^\"]*"[^>]*>.*?<span[^>]*>(.*?)</span>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    titles = []
    for anchor_html in title_pattern.findall(text):
        span_values = [
            _strip_html_fragment(value)
            for value in re.findall(r'<span[^>]*>(.*?)</span>', anchor_html, flags=re.IGNORECASE | re.DOTALL)
        ]
        titles.append(next((value for value in reversed(span_values) if value), ""))
    artists = [_strip_html_fragment(value) for value in artist_pattern.findall(text)]
    candidates = []
    for rank, (title, artist) in enumerate(zip(titles, artists), start=1):
        if len(candidates) >= limit:
            break
        candidate = _playlist_candidate(
            rank,
            f"{artist} - {title}",
            title,
            artist,
            issues=["provider_identity_requires_resolution"],
        )
        if candidate:
            candidate["source_rank"] = rank
            candidates.append(candidate)
    return candidates


def _seed_source_candidates_from_ndr_airplay_html(
    text: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Parse NDR playlist entries that are rendered in the server response."""
    row_pattern = re.compile(
        r'<li\b[^>]*class="[^"]*\btitlelistentry\b[^"]*"[^>]*>(.*?)</li>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    candidates = []
    for row_number, row_html in enumerate(row_pattern.findall(text), start=1):
        if len(candidates) >= limit:
            break
        artist_match = re.search(
            r'<span\b[^>]*class="artist"[^>]*>(.*?)</span>',
            row_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        title_match = re.search(
            r'<span\b[^>]*class="title"[^>]*>(.*?)</span>',
            row_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not artist_match or not title_match:
            continue
        artist = _strip_html_fragment(artist_match.group(1))
        title = _strip_html_fragment(title_match.group(1))
        candidate = _playlist_candidate(
            row_number,
            f"{artist} - {title}",
            title,
            artist,
            issues=["provider_identity_requires_resolution"],
        )
        if candidate:
            candidate["source_rank"] = row_number
            candidates.append(candidate)
    return candidates


def _seed_source_candidates_from_deezer_chart(
    payload: Any,
    limit: int,
) -> list[dict[str, Any]]:
    """Parse Deezer's structured chart response with stable track identifiers."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    candidates = []
    for row_number, row in enumerate(rows, start=1):
        if len(candidates) >= limit:
            break
        if not isinstance(row, dict):
            continue
        artist = row.get("artist") if isinstance(row.get("artist"), dict) else {}
        album = row.get("album") if isinstance(row.get("album"), dict) else {}
        title = str(row.get("title") or "").strip()
        artist_name = str(artist.get("name") or "").strip()
        candidate = _playlist_candidate(
            row_number,
            f"{artist_name} - {title}",
            title,
            artist_name,
            issues=["isrc_requires_resolution"],
        )
        if candidate:
            candidate.update({
                "deezer_id": str(row.get("id")) if row.get("id") is not None else None,
                "source_rank": int(row.get("position") or row_number),
                "popularity": normalize_deezer_rank(row.get("rank")),
                "duration_seconds": row.get("duration"),
                "album_name": str(album.get("title") or "").strip() or None,
                "source_score": row.get("rank"),
            })
            candidates.append(candidate)
    return candidates


APPLE_MUSIC_CHART_HOSTS = {"rss.marketingtools.apple.com", "rss.applemarketingtools.com"}


def _apple_music_storefront(url: str | None) -> str | None:
    """Return the storefront code of an Apple Music chart feed URL, if it is one."""
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or (parsed.hostname or "").casefold() not in APPLE_MUSIC_CHART_HOSTS:
        return None
    match = re.match(r"^/api/v2/([a-z]{2})/music/most-played/\d{1,3}/songs\.json$", parsed.path)
    return match.group(1) if match else None


def _seed_source_candidates_from_apple_music_chart(
    payload: Any,
    limit: int,
) -> list[dict[str, Any]]:
    """Parse Apple's public most-played songs feed into review-only candidates.

    Fails closed on schema drift: anything that is not a ``feed.results`` list of
    ``kind == "songs"`` entries raises instead of falling back to generic parsing.
    """
    feed = payload.get("feed") if isinstance(payload, dict) else None
    rows = feed.get("results") if isinstance(feed, dict) else None
    if not isinstance(rows, list):
        raise AutomationError("Apple Music chart schema drift: feed.results is missing.")
    storefront = str(feed.get("country") or "").strip().casefold() or None
    chart_updated = str(feed.get("updated") or "").strip() or None
    candidates = []
    for row_number, row in enumerate(rows, start=1):
        if len(candidates) >= limit:
            break
        if not isinstance(row, dict) or row.get("kind") not in (None, "songs"):
            continue
        title = str(row.get("name") or "").strip()
        artist = str(row.get("artistName") or "").strip()
        apple_id = str(row.get("id") or "").strip()
        if not apple_id.isdigit():
            continue
        candidate = _playlist_candidate(
            row_number,
            f"{artist} - {title}",
            title,
            artist,
            issues=["isrc_requires_resolution"],
        )
        if not candidate:
            continue
        release_date = str(row.get("releaseDate") or "").strip()
        year = int(release_date[:4]) if re.match(r"^\d{4}", release_date) else None
        genres = [
            str(genre.get("name")).strip()
            for genre in row.get("genres") or []
            if isinstance(genre, dict) and genre.get("name")
        ]
        band = "top-10" if row_number <= 10 else ("top-40" if row_number <= 40 else "top-100")
        candidate.update({
            "apple_song_id": apple_id,
            "source_rank": row_number,
            "year": year,
            "release_date": release_date or None,
            "genres": genres,
            "apple_url": str(row.get("url") or "").strip() or None,
            "apple_artwork_url": str(row.get("artworkUrl100") or "").strip() or None,
            "storefront": storefront,
            "chart_updated": chart_updated,
            "evidence_tags": [
                tag for tag in (
                    "source:apple-music-chart",
                    f"country:{storefront}" if storefront else None,
                    f"chart:{band}",
                ) if tag
            ],
        })
        candidates.append(candidate)
    if rows and not candidates:
        raise AutomationError("Apple Music chart schema drift: no song entries found.")
    return candidates


def _seed_source_candidates_from_listenbrainz(
    payload: Any,
    limit: int,
) -> list[dict[str, Any]]:
    """Parse ListenBrainz site-wide recording statistics."""
    body = payload.get("payload") if isinstance(payload, dict) else None
    rows = body.get("recordings") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return []
    candidates = []
    for row_number, row in enumerate(rows, start=1):
        if len(candidates) >= limit:
            break
        if not isinstance(row, dict):
            continue
        title = str(row.get("track_name") or "").strip()
        artist = str(row.get("artist_name") or "").strip()
        candidate = _playlist_candidate(
            row_number,
            f"{artist} - {title}",
            title,
            artist,
            issues=["provider_identity_requires_resolution"],
        )
        if candidate:
            candidate.update({
                "recording_mbid": str(row.get("recording_mbid") or "").strip() or None,
                "source_rank": row_number,
                "album_name": str(row.get("release_name") or "").strip() or None,
                "source_score": row.get("listen_count"),
            })
            candidates.append(candidate)
    return candidates


def _seed_source_candidates_from_lastfm(
    payload: Any,
    limit: int,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    """Parse Last.fm top tracks into review-only candidates with listener evidence.

    Listener counts become the raw ``source_score``; ``popularity`` stays empty until a
    provider (Deezer/Spotify) resolution supplies the catalog's own 0-100 score.
    """
    try:
        parsed = lastfm_charts.parse_lastfm_tracks(payload, limit, tag=tag)
    except lastfm_charts.LastfmChartError as exc:
        raise AutomationError(f"Last.fm {exc.kind}: {exc}") from exc
    chart_tag = parsed["tag"] if parsed["tag_allowed"] else None
    candidates = []
    for row in parsed["rows"]:
        issues = ["provider_identity_requires_resolution"]
        if not row["track_mbid"]:
            issues.append("missing_mbid")
        if parsed["tag"]:
            issues.append("lastfm_tag_signal" if chart_tag else "lastfm_tag_not_allowlisted")
        candidate = _playlist_candidate(
            row["rank"],
            f"{row['artist']} - {row['title']}",
            row["title"],
            row["artist"],
            issues=issues,
        )
        if not candidate:
            continue
        candidate.update({
            "recording_mbid": row["track_mbid"],
            "source_rank": row["rank"],
            "source_score": row["listeners"],
            "popularity": None,
            "duration_seconds": row["duration_seconds"],
            "lastfm_chart": "tag" if parsed["tag"] else "global",
            "lastfm_tag": chart_tag,
            "lastfm_listeners": row["listeners"],
            "lastfm_playcount": row["playcount"],
            "lastfm_url": row["url"],
            "lastfm_artist_mbid": row["artist_mbid"],
            "lastfm_artist_url": row["artist_url"],
            "resolution_state": "pending",
        })
        candidates.append(candidate)
    return candidates


def _lastfm_candidates(source: SeedSource, limit: int, timeout_seconds: float) -> dict[str, Any]:
    """Read one configured Last.fm chart through the official API."""
    try:
        chart = lastfm_charts.parse_lastfm_source_url(source.url)
        payload = lastfm_charts.fetch_lastfm_chart(
            current_app.config.get("LASTFM_API_KEY"),
            chart["method"],
            tag=chart["tag"],
            limit=min(limit, chart["limit"]),
            timeout_seconds=timeout_seconds,
        )
    except lastfm_charts.LastfmChartError as exc:
        raise AutomationError(f"Last.fm {exc.kind}: {exc}") from exc
    candidates = _seed_source_candidates_from_lastfm(payload, limit, tag=chart["tag"])
    return {
        "count": len(candidates),
        "candidates": candidates,
        "low_confidence_count": len(candidates),
        "low_confidence": candidates,
        "ready_for_import": False,
        "hints": [
            "Last.fm listener counts are a raw source score, not QB popularity.",
            "Resolve each candidate to a Deezer/Spotify recording before approval.",
        ],
    }


def _seed_source_candidates_from_setlistfm(
    payloads: Any,
    limit: int,
    artist_mbid: str | None = None,
) -> list[dict[str, Any]]:
    """Turn setlist.fm pages into review-only "live staple" candidates.

    Songs are aggregated across setlists. The play count (number of setlists the song
    appeared in) becomes the raw ``source_score``; ``popularity`` stays empty until a
    Deezer resolution supplies the catalog's own 0-100 score. Covers keep the original
    artist and are flagged ``setlist_cover``; medleys and snippets are flagged
    ``setlist_medley`` and are never resolved, so they can never be approved.
    """
    try:
        parsed = setlistfm.parse_setlists(payloads, artist_mbid=artist_mbid)
    except setlistfm.SetlistfmError as exc:
        raise AutomationError(f"setlist.fm {exc.kind}: {exc}") from exc
    candidates = []
    for row in parsed["rows"]:
        if len(candidates) >= limit:
            break
        issues = ["recording_requires_resolution"]
        if row["is_cover"]:
            issues.append("setlist_cover")
        if row["is_medley"]:
            issues.append("setlist_medley")
        if not row["artist_mbid"]:
            issues.append("missing_artist_mbid")
        candidate = _playlist_candidate(
            row["rank"],
            f"{row['artist']} - {row['title']}",
            row["title"],
            row["artist"],
            issues=issues,
        )
        if not candidate:
            continue
        candidate.update({
            "setlistfm_song_key": row["song_key"],
            "source_rank": row["rank"],
            "source_score": row["play_count"],
            "popularity": None,
            "setlist_count": row["play_count"],
            "setlists_scanned": parsed["setlists_scanned"],
            "last_played": row["last_played"],
            "artist_mbid": row["artist_mbid"],
            "setlist_performer": row["performer"] or None,
            "setlist_performer_mbid": row["performer_mbid"],
            "setlist_cover": row["is_cover"],
            "setlist_medley": row["is_medley"],
            "example_setlists": row["example_setlists"],
            "countries": row["countries"],
            "evidence_tags": ["source:setlist-fm", "live-staple"],
            "resolution_state": "not_resolvable" if row["is_medley"] else "pending",
        })
        candidates.append(candidate)
    return candidates


def _setlistfm_result(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "count": len(candidates),
        "candidates": candidates,
        "low_confidence_count": len(candidates),
        "low_confidence": candidates,
        "ready_for_import": False,
        "hints": [
            "setlist.fm play counts are a raw live-staple signal, not QB popularity.",
            "Resolve each song to an exact Deezer recording before approval; "
            "medleys and snippets cannot be approved.",
        ],
    }


def _setlistfm_candidates(source: SeedSource, limit: int, timeout_seconds: float) -> dict[str, Any]:
    """Read one artist's recent setlists through the official setlist.fm API."""
    try:
        config = setlistfm.parse_setlistfm_source_url(source.url)
        payloads = setlistfm.fetch_artist_setlists(
            current_app.config.get("SETLISTFM_API_KEY"),
            config["artist_mbid"],
            pages=config["pages"],
            timeout_seconds=timeout_seconds,
        )
    except setlistfm.SetlistfmError as exc:
        raise AutomationError(f"setlist.fm {exc.kind}: {exc}") from exc
    return _setlistfm_result(
        _seed_source_candidates_from_setlistfm(payloads, limit, config["artist_mbid"])
    )


def _parse_seed_source_payload(
    text: str,
    content_type: str | None,
    limit: int,
    provider: str | None = None,
) -> dict[str, Any]:
    content_type = (content_type or "").casefold()
    normalized_provider = (provider or "").strip().casefold()
    if "json" in content_type or text.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(text)
            if normalized_provider == "deezer-chart":
                candidates = _seed_source_candidates_from_deezer_chart(payload, limit)
            elif normalized_provider == "apple-music-chart":
                candidates = _seed_source_candidates_from_apple_music_chart(payload, limit)
            elif normalized_provider == "listenbrainz":
                candidates = _seed_source_candidates_from_listenbrainz(payload, limit)
            elif normalized_provider == "lastfm":
                candidates = _seed_source_candidates_from_lastfm(payload, limit)
                return {
                    "count": len(candidates),
                    "candidates": candidates,
                    "low_confidence_count": len(candidates),
                    "low_confidence": candidates,
                    "ready_for_import": False,
                    "hints": ["Last.fm listener counts are a raw source score, not QB popularity."],
                }
            elif normalized_provider == "setlistfm":
                return _setlistfm_result(_seed_source_candidates_from_setlistfm(payload, limit))
            else:
                candidates = _seed_source_candidates_from_json_payload(payload, limit)
        except json.JSONDecodeError:
            candidates = []
        if candidates:
            low_confidence = [candidate for candidate in candidates if candidate["needs_review"]]
            return {
                "count": len(candidates),
                "candidates": candidates,
                "low_confidence_count": len(low_confidence),
                "low_confidence": low_confidence,
                "ready_for_import": bool(candidates) and not low_confidence,
                "hints": ["Review source candidates before importing songs."],
            }
    if "html" in content_type or "<html" in text.casefold() or "<table" in text.casefold():
        if normalized_provider == "spotify-annas-archive":
            candidates = _seed_source_candidates_from_spotify_top_html(text, limit)
        elif normalized_provider == "official-charts":
            candidates = _seed_source_candidates_from_official_charts_html(text, limit)
        elif normalized_provider == "ndr-airplay":
            candidates = _seed_source_candidates_from_ndr_airplay_html(text, limit)
        else:
            raise AutomationError("This source does not have a verified HTML parser.")
        if candidates:
            low_confidence = [candidate for candidate in candidates if candidate["needs_review"]]
            return {
                "count": len(candidates),
                "candidates": candidates,
                "low_confidence_count": len(low_confidence),
                "low_confidence": low_confidence,
                "ready_for_import": not low_confidence,
                "hints": [
                    "Review source candidates before importing songs.",
                    "Spotify IDs and ISRCs are source hints; provider import still verifies metadata.",
                ],
            }
        raise AutomationError("The verified source parser found no track rows.")
    return parse_text_playlist(text, limit=limit)


def _omdb_candidates(query: str, limit: int) -> dict[str, Any]:
    rows = search_omdb_catalog(current_app, query, limit)
    candidates = []
    for line_number, row in enumerate(rows, start=1):
        candidate = _playlist_candidate(
            line_number,
            f"{row.get('artist') or ''} - {row.get('title') or ''}",
            str(row.get("title") or ""),
            str(row.get("artist") or ""),
            issues=["omdb_identity_unverified"],
        )
        if not candidate:
            continue
        candidate.update({
            "omdb_track_id": row.get("omdb_track_id"),
            "album_name": row.get("album_name") or None,
            "year": row.get("year"),
            "duration_seconds": row.get("runtime_seconds"),
            "source_views": row.get("views"),
            "popularity": None,
            "isrc": None,
            "source_rank": None,
        })
        candidates.append(candidate)
    return {
        "count": len(candidates),
        "candidates": candidates,
        "low_confidence_count": len(candidates),
        "low_confidence": candidates,
        "ready_for_import": False,
        "hints": [
            "OMDB view counts are a discovery signal, not QB's normalized popularity score.",
            "Resolve every candidate against Deezer, MusicBrainz, or Spotify before importing.",
        ],
    }


def fetch_seed_source_candidates(
    seed_source_id: int,
    text: str | None = None,
    query: str | None = None,
    limit: int = 100,
    timeout_seconds: float = 20.0,
    record_run: bool = True,
) -> dict[str, Any]:
    """Read a seed source into reviewable candidates without importing songs."""
    if limit < 1 or limit > 500:
        raise AutomationError("limit must be between 1 and 500.")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds > 60:
        raise AutomationError("timeout_seconds must be between 0 and 60.")

    source = db.session.get(SeedSource, seed_source_id)
    if not source:
        raise AutomationError(f"Seed source {seed_source_id} was not found.")

    content_type = None
    payload_text = (text or "").strip()
    capability = seed_source_capability(source.provider, source.url)
    try:
        if not payload_text and source.provider != "omdb" and not capability["refreshable"]:
            raise AutomationError(capability["detail"] + ".")
        if source.provider == "omdb" and not payload_text:
            parsed = _omdb_candidates(query or "", limit)
        elif source.provider == "lastfm" and not payload_text:
            parsed = _lastfm_candidates(source, limit, timeout_seconds)
        elif source.provider == "setlistfm" and not payload_text:
            parsed = _setlistfm_candidates(source, limit, timeout_seconds)
        else:
            if not payload_text:
                if not source.url:
                    raise AutomationError("seed source has no URL; pass text for manual review.")
                response = requests.get(
                    source.url,
                    timeout=timeout_seconds,
                    headers={
                        "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
                        "User-Agent": "QuizzicalBeats/1.0 (+https://qb.kaufdeinquiz.com)",
                    },
                )
                if response.status_code >= 400:
                    current_app.logger.warning(
                        "Seed source %s (%s) fetch returned HTTP %s from %s",
                        source.id,
                        source.provider,
                        response.status_code,
                        urlparse(source.url).hostname,
                    )
                    raise AutomationError(AUTOMATION_SEED_SOURCE_FETCH_ERROR)
                content_type = response.headers.get("content-type")
                payload_text = response.text
            parsed = _parse_seed_source_payload(payload_text, content_type, limit, source.provider)
    except OmdbError as exc:
        if record_run:
            record_seed_source_run(source.id, status="failed", error_message=str(exc), completed=True)
        raise AutomationError(str(exc)) from exc
    except AutomationError as exc:
        if record_run:
            record_seed_source_run(
                source.id,
                status="failed",
                error_message=AUTOMATION_SEED_SOURCE_FETCH_ERROR
                if str(exc) == AUTOMATION_SEED_SOURCE_FETCH_ERROR
                else str(exc),
                completed=True,
            )
        raise
    except Exception as exc:
        current_app.logger.error("Seed source fetch failed for %s: %s", source.id, exc, exc_info=True)
        if record_run:
            record_seed_source_run(
                source.id,
                status="failed",
                error_message=AUTOMATION_SEED_SOURCE_FETCH_ERROR,
                completed=True,
            )
        raise AutomationError(AUTOMATION_SEED_SOURCE_FETCH_ERROR) from exc

    run = None
    if record_run:
        run_status = "partial" if parsed["low_confidence_count"] else "success"
        run = record_seed_source_run(
            source.id,
            status=run_status,
            songs_seen=parsed["count"],
            songs_imported=0,
            notes="Fetched candidates only; no songs were imported.",
            completed=True,
        )["run"]
    try:
        persisted = persist_seed_source_candidates(
            source,
            run['id'] if run else None,
            parsed['candidates'],
        )
    except Exception as exc:
        db.session.rollback()
        if run:
            failed_run = db.session.get(SeedSourceRun, run['id'])
            if failed_run:
                failed_run.status = 'failed'
                failed_run.error_message = AUTOMATION_SEED_SOURCE_FETCH_ERROR
                failed_run.notes = 'Candidate persistence failed; no songs were imported.'
                failed_run.completed_at = datetime.utcnow()
                db.session.commit()
        current_app.logger.error(
            'Seed source candidate persistence failed for %s: %s',
            source.id,
            exc,
            exc_info=True,
        )
        raise AutomationError(AUTOMATION_SEED_SOURCE_FETCH_ERROR) from exc
    response_candidates = []
    for raw_candidate, stored_candidate in zip(parsed['candidates'], persisted['candidates']):
        candidate = dict(raw_candidate)
        candidate.update({
            'id': stored_candidate['id'],
            'review_status': stored_candidate['review_status'],
            'review_notes': stored_candidate['review_notes'],
        })
        response_candidates.append(candidate)

    return {
        "ok": True,
        "seed_source": _seed_source_summary(source),
        "provider": source.provider,
        "source_type": source.source_type,
        "count": parsed["count"],
        "candidates": response_candidates,
        "low_confidence_count": parsed["low_confidence_count"],
        "low_confidence": parsed["low_confidence"],
        "ready_for_import": parsed["ready_for_import"],
        "imported": False,
        "run": run,
        "persisted_candidate_count": len(persisted['candidates']),
        "created_candidate_count": persisted['created_count'],
        "updated_candidate_count": persisted['updated_count'],
        "hints": [
            "This read-only step does not import songs.",
            "Review persisted candidates, resolve low-confidence rows, then use explicit import or round-creation tools.",
        ],
    }


def refresh_due_seed_sources(
    now: datetime | None = None,
    max_sources: int = 10,
    candidate_limit: int = 100,
) -> dict[str, Any]:
    """Refresh due verified sources without importing any candidate songs."""
    if max_sources < 1 or max_sources > 50:
        raise AutomationError("max_sources must be between 1 and 50.")
    if candidate_limit < 1 or candidate_limit > 500:
        raise AutomationError("candidate_limit must be between 1 and 500.")
    current_time = now or datetime.utcnow()
    intervals = {
        "hourly": timedelta(hours=1),
        "daily": timedelta(days=1),
        "weekly": timedelta(days=7),
    }
    processed = []
    skipped = []
    sources = (
        SeedSource.query
        .filter_by(active=True)
        .order_by(SeedSource.priority.asc(), SeedSource.id.asc())
        .all()
    )
    for source in sources:
        if len(processed) >= max_sources:
            break
        capability = seed_source_capability(source.provider, source.url)
        cadence = (source.cadence or "manual").strip().lower()
        if not capability["refreshable"]:
            skipped.append({"source_id": source.id, "reason": "unsupported"})
            continue
        if cadence == "manual":
            skipped.append({"source_id": source.id, "reason": "manual"})
            continue
        latest = source.runs.order_by(
            SeedSourceRun.started_at.desc(), SeedSourceRun.id.desc()
        ).first()
        if cadence == "snapshot":
            if latest and latest.status in {"success", "partial"}:
                skipped.append({"source_id": source.id, "reason": "snapshot_complete"})
                continue
        elif cadence in intervals:
            if latest and latest.started_at > current_time - intervals[cadence]:
                skipped.append({"source_id": source.id, "reason": "not_due"})
                continue
        else:
            skipped.append({"source_id": source.id, "reason": "unknown_cadence"})
            continue
        source_id, source_name = source.id, source.name
        try:
            result = fetch_seed_source_candidates(source_id, limit=candidate_limit)
        except AutomationError as exc:
            processed.append({
                "source_id": source_id,
                "source_name": source_name,
                "status": "failed",
                "error": str(exc),
            })
        except Exception as exc:  # keep refreshing the remaining sources
            db.session.rollback()
            current_app.logger.error(
                "Seed source refresh crashed for %s: %s", source_id, exc, exc_info=True
            )
            processed.append({
                "source_id": source_id,
                "source_name": source_name,
                "status": "failed",
                "error": f"{type(exc).__name__}: refresh crashed, see job log.",
            })
        else:
            processed.append({
                "source_id": source_id,
                "source_name": source_name,
                "status": result["run"]["status"] if result.get("run") else "success",
                "candidate_count": result["persisted_candidate_count"],
            })
    return {
        "ok": not any(item["status"] == "failed" for item in processed),
        "processed_count": len(processed),
        "failed_count": sum(item["status"] == "failed" for item in processed),
        "processed": processed,
        "skipped": skipped,
        "imported": False,
    }


def _catalog_identity(value: Any) -> str:
    """Normalize provider display text for conservative identity comparisons."""
    return re.sub(r"[^a-z0-9]+", "", unescape(str(value or "")).casefold())


def _candidate_artist_matches(candidate_artist: str | None, provider_artist: str | None) -> bool:
    """Accept a provider primary artist only when it is explicitly credited."""
    candidate_identity = _catalog_identity(candidate_artist)
    provider_identity = _catalog_identity(provider_artist)
    if not candidate_identity or not provider_identity:
        return False
    if candidate_identity == provider_identity:
        return True
    credited_parts = re.split(
        r"\s*(?:,|/|&|\bx\b|\bfeat(?:uring)?\.?\b|\bwith\b)\s*",
        str(candidate_artist or ""),
        flags=re.IGNORECASE,
    )
    return provider_identity in {_catalog_identity(part) for part in credited_parts if part.strip()}


def _resolve_candidate_with_deezer(candidate: SeedSourceCandidate) -> dict[str, Any]:
    """Resolve title/artist to one Deezer recording and its ISRC."""
    deezer_client = current_app.config.get("deezer")
    if not deezer_client:
        raise AutomationError("Deezer candidate resolution is not configured.")
    if candidate.deezer_id:
        rows = [deezer_client.get_track(candidate.deezer_id)]
    else:
        query = f'artist:"{candidate.artist or ""}" track:"{candidate.title}"'
        rows = deezer_client.search_tracks(query, limit=10)

    title_identity = _catalog_identity(candidate.title)
    exact_rows = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("error"):
            continue
        row_artist = row.get("artist") if isinstance(row.get("artist"), dict) else {}
        if (
            _catalog_identity(row.get("title")) == title_identity
            and _candidate_artist_matches(candidate.artist, row_artist.get("name"))
            and row.get("id")
        ):
            exact_rows.append(row)
    if not exact_rows:
        raise AutomationError("No exact Deezer title and artist match was found.")

    detailed_rows = []
    for row in sorted(exact_rows, key=lambda item: int(item.get("rank") or 0), reverse=True)[:5]:
        detail = row if row.get("isrc") else deezer_client.get_track(row["id"])
        if isinstance(detail, dict) and not detail.get("error"):
            detailed_rows.append(detail)
    if not detailed_rows:
        raise AutomationError("The Deezer matches have no usable recording identity.")
    # Deezer can return several same-title editions. Rank selects the canonical
    # candidate, while editorial review remains mandatory before import.
    match = max(detailed_rows, key=lambda item: int(item.get("rank") or 0))
    resolved_isrc = _normalize_provider_isrc(match.get("isrc"))

    album = match.get("album") if isinstance(match.get("album"), dict) else {}
    candidate.deezer_id = str(match["id"])
    candidate.isrc = resolved_isrc or candidate.isrc
    candidate.album_name = str(album.get("title") or "").strip() or candidate.album_name
    if match.get("duration") is not None:
        candidate.duration_seconds = max(0, int(match["duration"]))
    normalized_popularity = normalize_deezer_rank(match.get("rank"))
    if normalized_popularity is not None:
        candidate.popularity = normalized_popularity
    return match


LASTFM_DURATION_TOLERANCE_SECONDS = 15


def _candidate_raw_metadata(candidate: SeedSourceCandidate) -> dict[str, Any]:
    if not candidate.raw_metadata:
        return {}
    try:
        value = json.loads(candidate.raw_metadata)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _lastfm_artist_matches(artist_names: Sequence[str], provider_artist: str | None) -> bool:
    """Match a provider artist against Last.fm text plus MusicBrainz aliases only."""
    provider_identity = lastfm_charts.fold_identity(provider_artist)
    if not provider_identity:
        return False
    for name in artist_names:
        if lastfm_charts.fold_identity(name) == provider_identity:
            return True
        if _candidate_artist_matches(name, provider_artist):
            return True
    return False


def _lastfm_row_matches(
    row: Any,
    title_identities: set[str],
    artist_names: Sequence[str],
    duration_seconds: int | None,
) -> bool:
    if not isinstance(row, dict) or row.get("error") or not row.get("id"):
        return False
    row_artist = row.get("artist") if isinstance(row.get("artist"), dict) else {}
    if lastfm_charts.title_identity(row.get("title")) not in title_identities:
        return False
    if not _lastfm_artist_matches(artist_names, row_artist.get("name")):
        return False
    if duration_seconds and row.get("duration"):
        try:
            delta = abs(int(row["duration"]) - int(duration_seconds))
            if delta > LASTFM_DURATION_TOLERANCE_SECONDS:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _resolve_lastfm_candidate(candidate: SeedSourceCandidate) -> dict[str, Any]:
    """Resolve a Last.fm row to one Deezer recording without guessing."""
    evidence = _candidate_raw_metadata(candidate)
    return _resolve_mbid_text_candidate(
        candidate,
        evidence,
        artist_mbid=evidence.get("lastfm_artist_mbid"),
        label="Last.fm row",
        resolution_key="lastfm_resolution",
    )


def _resolve_setlistfm_candidate(candidate: SeedSourceCandidate) -> dict[str, Any]:
    """Resolve a setlist.fm live staple to one Deezer studio recording without guessing.

    Covers resolve against the original artist (``artist_mbid`` is the cover's MBID).
    Medleys and snippets are refused outright: they name several songs or a
    fragment, so no single recording may ever be approved for them.
    """
    evidence = _candidate_raw_metadata(candidate)
    if evidence.get("setlist_medley") or setlistfm.is_medley(candidate.title or ""):
        evidence["resolution_state"] = "not_resolvable"
        evidence["setlistfm_resolution"] = {"state": "not_resolvable", "method": None}
        candidate.raw_metadata = json.dumps(evidence, sort_keys=True, ensure_ascii=True)
        candidate.needs_review = True
        candidate.review_status = "pending"
        db.session.commit()
        raise AutomationError(
            "setlist.fm medleys and snippets cannot be resolved to one recording; "
            "reject this row or add the individual songs manually."
        )
    return _resolve_mbid_text_candidate(
        candidate,
        evidence,
        artist_mbid=evidence.get("artist_mbid"),
        label="setlist.fm song",
        resolution_key="setlistfm_resolution",
    )


def _resolve_mbid_text_candidate(
    candidate: SeedSourceCandidate,
    evidence: dict[str, Any],
    *,
    artist_mbid: Any,
    label: str,
    resolution_key: str,
) -> dict[str, Any]:
    """Resolve an MBID-annotated title/artist row to one Deezer recording.

    Order: MusicBrainz recording MBID -> ISRC -> Deezer ISRC lookup; otherwise an
    exact Deezer title/artist search where artist aliases come only from
    MusicBrainz (via the artist MBID) and remaster suffixes are the only ignored
    title difference. Unresolved candidates keep ``review_status='pending'`` and
    no provider ID, so they cannot be approved.

    Args:
        candidate: The stored candidate.
        evidence: The candidate's decoded ``raw_metadata``; updated in place.
        artist_mbid: Source-supplied MusicBrainz artist ID used for aliases.
        label: Human-readable row kind for the "stays pending" error.
        resolution_key: Evidence key for the resolution trace.
    """
    deezer_client = current_app.config.get("deezer")
    if not deezer_client:
        raise AutomationError("Deezer candidate resolution is not configured.")
    artist_names = [candidate.artist] if candidate.artist else []
    title_identities = {lastfm_charts.title_identity(candidate.title)}
    duration = candidate.duration_seconds
    resolution: dict[str, Any] = {"state": "unresolved", "method": None}

    recording = None
    if candidate.recording_mbid:
        recording = lastfm_charts.musicbrainz_recording(candidate.recording_mbid)
        resolution["musicbrainz_recording"] = "found" if recording else "not_found"
    if recording:
        artist_names.extend(recording["artist_names"])
        if recording["title"]:
            title_identities.add(lastfm_charts.title_identity(recording["title"]))
        duration = duration or recording["length_seconds"]
    artist_mbid = lastfm_charts.valid_mbid(artist_mbid)
    if artist_mbid:
        aliases = lastfm_charts.musicbrainz_artist_aliases(artist_mbid)
        artist_names.extend(aliases)
        resolution["musicbrainz_artist_aliases"] = len(aliases)

    match = None
    for isrc in (recording or {}).get("isrcs", [])[:3]:
        normalized_isrc = _normalize_provider_isrc(isrc)
        if not normalized_isrc:
            continue
        # pylint: disable-next=protected-access
        row = deezer_client._make_request(f"track/isrc:{normalized_isrc}")
        if _lastfm_row_matches(row, title_identities, artist_names, duration):
            match = row
            resolution["method"] = "musicbrainz_isrc"
            break

    if match is None and candidate.artist and candidate.title:
        query = (
            f'artist:"{candidate.artist}" '
            f'track:"{lastfm_charts.base_title(candidate.title)}"'
        )
        rows = [
            row for row in deezer_client.search_tracks(query, limit=10) or []
            if _lastfm_row_matches(row, title_identities, artist_names, duration)
        ]
        detailed = []
        for row in sorted(rows, key=lambda item: int(item.get("rank") or 0), reverse=True)[:3]:
            detail = row if row.get("isrc") else deezer_client.get_track(row["id"])
            if _lastfm_row_matches(detail, title_identities, artist_names, duration):
                detailed.append(detail)
        if detailed:
            match = max(detailed, key=lambda item: int(item.get("rank") or 0))
            resolution["method"] = "deezer_exact_text"
            resolution["alternatives"] = len(detailed) - 1

    if match is None:
        evidence["resolution_state"] = "unresolved"
        evidence[resolution_key] = resolution
        candidate.raw_metadata = json.dumps(evidence, sort_keys=True, ensure_ascii=True)
        candidate.needs_review = True
        candidate.review_status = "pending"
        db.session.commit()
        raise AutomationError(
            f"No exact Deezer recording was found for this {label}; it stays pending."
        )

    album = match.get("album") if isinstance(match.get("album"), dict) else {}
    candidate.deezer_id = str(match["id"])
    candidate.isrc = _normalize_provider_isrc(match.get("isrc")) or candidate.isrc
    candidate.album_name = str(album.get("title") or "").strip() or candidate.album_name
    if match.get("duration") is not None:
        candidate.duration_seconds = max(0, int(match["duration"]))
    normalized_popularity = normalize_deezer_rank(match.get("rank"))
    if normalized_popularity is not None:
        candidate.popularity = normalized_popularity
    resolution["state"] = "resolved"
    resolution["deezer_id"] = candidate.deezer_id
    evidence["resolution_state"] = "resolved"
    evidence[resolution_key] = resolution
    candidate.raw_metadata = json.dumps(evidence, sort_keys=True, ensure_ascii=True)
    return match


def resolve_seed_source_candidate(candidate_id: int) -> dict[str, Any]:
    """Resolve one candidate to an exact Deezer recording.

    Last.fm and setlist.fm rows use the MBID-aware resolver; every other provider uses
    the generic Deezer lookup. Resolution evidence is stored on the candidate
    under ``deezer_resolution`` and the candidate always returns to pending
    review. A candidate that already carries a Spotify ID is returned unchanged.

    Returns:
        Dictionary with ``resolved``, ``spotify_match`` (whether the candidate
        has a Spotify ID) and the ``candidate`` summary.
    """
    candidate = db.session.get(SeedSourceCandidate, candidate_id)
    if not candidate:
        raise AutomationError(f"Seed source candidate {candidate_id} was not found.")
    if candidate.spotify_id:
        return {"resolved": True, "candidate": _seed_source_candidate_summary(candidate)}

    if candidate.seed_source and candidate.seed_source.provider == "lastfm":
        deezer_match = _resolve_lastfm_candidate(candidate)
    elif candidate.seed_source and candidate.seed_source.provider == "setlistfm":
        deezer_match = _resolve_setlistfm_candidate(candidate)
    else:
        deezer_match = _resolve_candidate_with_deezer(candidate)
    raw_metadata = {}
    if candidate.raw_metadata:
        try:
            raw_metadata = json.loads(candidate.raw_metadata)
        except (TypeError, ValueError):
            raw_metadata = {}
    raw_metadata["deezer_resolution"] = {
        "deezer_id": candidate.deezer_id,
        "isrc": candidate.isrc,
        "rank": deezer_match.get("rank"),
    }
    candidate.raw_metadata = json.dumps(raw_metadata, sort_keys=True, ensure_ascii=True)
    candidate.needs_review = True
    candidate.review_status = "pending"
    candidate.last_seen_at = datetime.utcnow()
    db.session.commit()
    return {
        "resolved": True,
        "spotify_match": bool(candidate.spotify_id),
        "candidate": _seed_source_candidate_summary(candidate),
    }


def _candidate_song(candidate: SeedSourceCandidate) -> Song | None:
    if candidate.spotify_id:
        song = Song.query.filter_by(spotify_id=candidate.spotify_id).first()
        if song:
            return song
    if candidate.deezer_id:
        try:
            return Song.query.filter_by(deezer_id=int(candidate.deezer_id)).first()
        except (TypeError, ValueError):
            return None
    return None


def _candidate_signal_tags(candidate: SeedSourceCandidate, song: Song) -> list[str]:
    provider = re.sub(r"[^a-z0-9]+", "-", candidate.seed_source.provider.casefold()).strip("-")
    provider = {"setlistfm": "setlist-fm"}.get(provider, provider)
    tags = [f"source:{provider}", f"signal:{candidate.seed_source.source_type}"]
    if candidate.seed_source.provider == "setlistfm":
        tags.append("live-staple")
    country_by_provider = {
        "ndr-airplay": "de",
        "official-charts": "gb",
    }
    country = country_by_provider.get(candidate.seed_source.provider)
    if candidate.seed_source.provider == "apple-music-chart":
        storefront = str(_candidate_raw_metadata(candidate).get("storefront") or "").casefold()
        country = storefront if re.fullmatch(r"[a-z]{2}", storefront) else None
    if country:
        tags.append(f"country:{country}")
    lastfm_tag = None
    if candidate.seed_source.provider == "lastfm":
        evidence = _candidate_raw_metadata(candidate)
        lastfm_tag = lastfm_charts.normalize_tag(evidence.get("lastfm_tag")) or None
        if lastfm_tag in lastfm_charts.LASTFM_ALLOWED_TAGS:
            tags.append(f"lastfm-tag:{lastfm_tag}")
        if evidence.get("lastfm_listeners"):
            tags.append("signal:listeners")
    # A rank inside a Last.fm tag chart or one artist's setlists is not a chart position.
    if candidate.source_rank and not lastfm_tag and candidate.seed_source.provider != "setlistfm":
        if candidate.source_rank <= 10:
            tags.append("chart:top-10")
        if candidate.source_rank <= 40:
            tags.append("chart:top-40")
        if candidate.source_rank <= 100:
            tags.append("chart:top-100")
    if song.year and 1900 <= song.year <= 2100:
        tags.append(f"decade:{song.year // 10 * 10}s")
    return tags


def import_seed_source_candidate(candidate_id: int, user_id: int | None = None) -> dict[str, Any]:
    """Import and tag one approved candidate using its stable provider identity."""
    candidate = db.session.get(SeedSourceCandidate, candidate_id)
    if not candidate:
        raise AutomationError(f"Seed source candidate {candidate_id} was not found.")
    if candidate.review_status != "approved":
        raise AutomationError("Approve the candidate before importing it.")
    service_name = "spotify" if candidate.spotify_id else "deezer"
    provider_id = candidate.spotify_id or candidate.deezer_id
    if not provider_id:
        raise AutomationError("Candidate has no verified Spotify or Deezer track ID.")

    result = import_catalog_item(service_name, "track", provider_id, user_id=user_id)
    import_result = result.get("result", {})
    handled_count = int(import_result.get("imported_count") or 0) + int(
        import_result.get("skipped_count") or 0
    )
    if handled_count < 1:
        raise AutomationError("The provider did not return an importable track.")
    song = _candidate_song(candidate)
    if not song:
        raise AutomationError("The provider import completed without a matching catalog song.")

    _attach_tags(song, _candidate_signal_tags(candidate, song))
    candidate.review_status = "imported"
    candidate.needs_review = False
    candidate.reviewed_at = datetime.utcnow()
    db.session.commit()
    return {
        "imported": True,
        "candidate": _seed_source_candidate_summary(candidate),
        "song": _song_summary(song),
        "tags": sorted(tag.name for tag in song.tags),
        "provider_result": import_result,
    }


def reviewed_seed_source_signals(limit: int = 25) -> dict[str, Any]:
    """Expose only editorially reviewed source evidence to planning clients."""
    if limit < 1 or limit > 100:
        raise AutomationError("limit must be between 1 and 100.")
    candidates = (
        SeedSourceCandidate.query
        .filter(SeedSourceCandidate.review_status.in_(["approved", "imported"]))
        .order_by(
            SeedSourceCandidate.source_rank.asc().nullslast(),
            SeedSourceCandidate.last_seen_at.desc(),
        )
        .limit(limit)
        .all()
    )
    return {
        "count": len(candidates),
        "candidates": [
            {
                **_seed_source_candidate_summary(candidate),
                "source_name": candidate.seed_source.name,
                "source_type": candidate.seed_source.source_type,
                "provider": candidate.seed_source.provider,
            }
            for candidate in candidates
        ],
    }


def _song_position(round_obj: Round, position: int) -> tuple[list[int], int]:
    song_ids = _round_song_ids(round_obj)
    if position < 1 or position > len(song_ids):
        raise AutomationError(
            f"Position {position} is outside this round. Allowed positions are 1-{len(song_ids)}."
        )
    return song_ids, position - 1


def _record_song_added_to_round(song: Song) -> None:
    song.used_count = (song.used_count or 0) + 1
    song.last_used = datetime.utcnow()


def _record_song_removed_from_round(song: Song | None) -> None:
    if song and song.used_count:
        song.used_count = max(song.used_count - 1, 0)


def replace_round_song(
    round_id: int,
    position: int,
    replacement_song_id: int,
    inspect_after: bool = False,
    user_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Replace one song at a 1-based round position and mark generated assets stale."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    actor_id = _validate_round_editor(round_obj, actor_user_id)

    song_ids, index = _song_position(round_obj, position)
    previous_song_ids = list(song_ids)
    replacement = db.session.get(Song, replacement_song_id)
    if not replacement:
        raise AutomationError(f"Song {replacement_song_id} was not found.")

    old_song_id = song_ids[index]
    if replacement.id in song_ids and replacement.id != old_song_id:
        raise AutomationError(f"Song {replacement.id} is already in round {round_id}.")

    old_song = db.session.get(Song, old_song_id)
    song_ids[index] = replacement.id
    round_obj.songs = ",".join(str(song_id) for song_id in song_ids)
    if replacement.id != old_song_id:
        _record_song_removed_from_round(old_song)
        _record_song_added_to_round(replacement)
        round_obj.reset_generated_status()
        round_obj.updated_at = datetime.utcnow()
        _record_round_access_event(
            round_obj,
            "round_songs_updated",
            actor_user_id=actor_id,
            details=json.dumps({
                "previous_song_ids": previous_song_ids,
                "new_song_ids": song_ids,
                "previous_count": len(previous_song_ids),
                "new_count": len(song_ids),
            }, sort_keys=True),
        )
    db.session.commit()

    result: dict[str, Any] = {
        "round": _round_summary(round_obj),
        "position": position,
        "replaced_song": _song_summary(old_song) if old_song else {"id": old_song_id},
        "replacement_song": _song_summary(replacement),
        "assets_invalidated": replacement.id != old_song_id,
    }
    if inspect_after:
        result["quality"] = inspect_round_package(round_id, user_id=user_id)
    return result


def add_round_song(
    round_id: int,
    song_id: int,
    position: int | None = None,
    inspect_after: bool = False,
    user_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Add one song to a round at a 1-based position or append it."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    actor_id = _validate_round_editor(round_obj, actor_user_id)

    song = db.session.get(Song, song_id)
    if not song:
        raise AutomationError(f"Song {song_id} was not found.")

    song_ids = _round_song_ids(round_obj)
    previous_song_ids = list(song_ids)
    if song.id in song_ids:
        raise AutomationError(f"Song {song.id} is already in round {round_id}.")

    insert_position = position if position is not None else len(song_ids) + 1
    if insert_position < 1 or insert_position > len(song_ids) + 1:
        raise AutomationError(
            f"Position {insert_position} is outside this round. "
            f"Allowed insert positions are 1-{len(song_ids) + 1}."
        )

    song_ids.insert(insert_position - 1, song.id)
    round_obj.songs = ",".join(str(existing_id) for existing_id in song_ids)
    _record_song_added_to_round(song)
    round_obj.reset_generated_status()
    round_obj.updated_at = datetime.utcnow()
    _record_round_access_event(
        round_obj,
        "round_songs_updated",
        actor_user_id=actor_id,
        details=json.dumps({
            "previous_song_ids": previous_song_ids,
            "new_song_ids": song_ids,
            "previous_count": len(previous_song_ids),
            "new_count": len(song_ids),
        }, sort_keys=True),
    )
    db.session.commit()

    result: dict[str, Any] = {
        "round": _round_summary(round_obj),
        "position": insert_position,
        "added_song": _song_summary(song),
        "assets_invalidated": True,
    }
    if inspect_after:
        result["quality"] = inspect_round_package(round_id, user_id=user_id)
    return result


def suggest_replacement_songs(
    round_id: int | None = None,
    position: int | None = None,
    limit: int = 10,
    query: str | None = None,
    song_id: int | None = None,
    artist: str | None = None,
    title: str | None = None,
    theme: str | None = None,
    preferred_genre: str | None = None,
    preferred_decade: int | str | None = None,
    preferred_mood: str | None = None,
    preferred_artist: str | None = None,
    prefer_same_genre: bool = True,
    prefer_same_decade: bool = False,
    constraints: dict[str, Any] | None = None,
    require_deezer_id: bool = True,
    verify_previews: bool = False,
    min_preview_seconds: float = 20.0,
) -> dict[str, Any]:
    """Suggest catalog songs that can replace a failed, unplayable, or overused song.

    Callers may anchor the search to a round position, an existing catalog song,
    artist/title text, or free-form planning hints. The function is read-only:
    it ranks candidates and explains risks, but never mutates the round.
    """
    if limit < 1 or limit > 50:
        raise AutomationError("limit must be between 1 and 50.")
    if not math.isfinite(min_preview_seconds) or min_preview_seconds < 1 or min_preview_seconds > 60:
        raise AutomationError("min_preview_seconds must be between 1 and 60.")
    if position is not None and round_id is None:
        raise AutomationError("position can only be used together with round_id.")

    query = _normalize_optional_text(query)
    artist = _normalize_optional_text(artist)
    title = _normalize_optional_text(title)
    theme = _normalize_optional_text(theme)
    preferred_genre = _normalize_optional_text(preferred_genre)
    preferred_mood = _normalize_optional_text(preferred_mood)
    preferred_artist = _normalize_optional_text(preferred_artist)
    constraints = _normalize_replacement_constraints(constraints)

    round_obj = None
    song_ids: list[int] = []
    index: int | None = None
    original_song: Song | None = None
    if round_id is not None:
        round_obj = db.session.get(Round, round_id)
        if not round_obj:
            raise AutomationError(f"Round {round_id} was not found.")
        song_ids = _round_song_ids(round_obj)
        if position is not None:
            song_ids, index = _song_position(round_obj, position)
            original_song = db.session.get(Song, song_ids[index])

    if original_song is None and song_id is not None:
        original_song = db.session.get(Song, song_id)
        if not original_song:
            raise AutomationError(f"Song {song_id} was not found.")

    if original_song is None and (artist or title):
        lookup = Song.query
        if artist:
            lookup = lookup.filter(Song.artist.ilike(artist))
        if title:
            lookup = lookup.filter(Song.title.ilike(title))
        original_song = lookup.order_by(Song.used_count.asc(), Song.id.asc()).first()

    if round_obj is None and original_song is None and not any([query, theme, artist, title, preferred_genre, preferred_mood]):
        raise AutomationError(
            "Provide round_id and position, song_id, artist/title, query, theme, or preference filters."
        )

    excluded_ids = set(song_ids)
    if original_song:
        excluded_ids.add(original_song.id)

    song_query = Song.query
    if excluded_ids:
        song_query = song_query.filter(~Song.id.in_(excluded_ids))
    if require_deezer_id:
        song_query = song_query.filter(Song.deezer_id.isnot(None))
    if query:
        pattern = f"%{query}%"
        song_query = song_query.filter(or_(Song.title.ilike(pattern), Song.artist.ilike(pattern)))

    candidates = song_query.limit(500).all()
    requested_decade = _parse_decade(preferred_decade)
    original_decade = _song_decade(original_song.year) if original_song else None
    target_decade = requested_decade or (original_decade if prefer_same_decade else None)
    target_genre = (preferred_genre or (original_song.genre if prefer_same_genre and original_song else None) or "").strip()
    target_artist = (preferred_artist or "").strip()
    if not target_artist and constraints:
        target_artist = str(constraints.get("artist_relation") or constraints.get("preferred_artist") or "").strip()
    target_mood = (preferred_mood or "").strip()
    theme_terms = [part.casefold() for part in re.findall(r"[\w-]+", theme or "") if len(part) > 2]
    raw_avoid_terms = constraints.get("avoid", [])
    explicit_avoid_terms = [
        str(part).casefold()
        for part in raw_avoid_terms
        if str(part).strip()
    ]

    def _candidate_matches(song: Song) -> dict[str, Any]:
        text = _song_search_text(song)
        genre_match = bool(target_genre and song.genre and song.genre.casefold() == target_genre.casefold())
        same_genre = bool(original_song and song.genre and original_song.genre and song.genre.casefold() == original_song.genre.casefold())
        same_decade = bool(target_decade and _song_decade(song.year) == target_decade)
        artist_relation = bool(
            target_artist
            and (
                song.artist.casefold() == target_artist.casefold()
                or target_artist.casefold() in song.artist.casefold()
                or song.artist.casefold() in target_artist.casefold()
            )
        )
        if not artist_relation and original_song:
            artist_relation = song.artist.casefold() == original_song.artist.casefold()
        mood_match = bool(target_mood and target_mood.casefold() in text)
        theme_match_count = sum(1 for term in theme_terms if term in text)
        avoid_match = any(term in text for term in explicit_avoid_terms)
        return {
            "same_genre": same_genre,
            "preferred_genre": genre_match,
            "same_decade": same_decade,
            "artist_relation": artist_relation,
            "mood": mood_match,
            "theme_terms": theme_match_count,
            "avoid": avoid_match,
        }

    def _candidate_score(song: Song) -> tuple[int, int, int, int, int, int, int, int, int, str, str]:
        matches = _candidate_matches(song)
        original_year = original_song.year if original_song and original_song.year else None
        target_year = original_year or (target_decade + 5 if target_decade else None)
        year_distance = abs(song.year - target_year) if song.year and target_year else 9999
        preview_signal = 1 if song.preview_url or song.deezer_preview_url or song.spotify_preview_url else 0
        used_count = song.used_count or 0
        return (
            int(matches["avoid"]),
            -int(matches["preferred_genre"] or matches["same_genre"]),
            -int(matches["same_decade"]),
            -int(matches["artist_relation"]),
            -int(matches["mood"]),
            -int(matches["theme_terms"]),
            year_distance,
            -preview_signal,
            used_count,
            song.artist or "",
            song.title or "",
        )

    def _candidate_explanation(song: Song, matches: dict[str, Any], preview_available: bool) -> list[str]:
        reasons = []
        if matches["preferred_genre"]:
            reasons.append(f"matches preferred genre {target_genre}")
        elif matches["same_genre"]:
            reasons.append(f"matches original genre {original_song.genre}")
        if matches["same_decade"] and target_decade:
            reasons.append(f"fits the {target_decade}s decade preference")
        if matches["artist_relation"]:
            reasons.append("matches the requested or original artist relation")
        if matches["mood"]:
            reasons.append(f"matches mood cue {target_mood}")
        if matches["theme_terms"]:
            reasons.append(f"matches {matches['theme_terms']} theme term(s)")
        if preview_available:
            reasons.append("has a catalog preview URL")
        else:
            reasons.append("preview URL still needs provider lookup or verification")
        if song.used_count:
            reasons.append(f"used {song.used_count} time(s); check freshness before finalizing")
        else:
            reasons.append("not marked as used before")
        if matches["avoid"]:
            reasons.append("matches an avoid constraint; review before choosing")
        return reasons

    suggestions = []
    for song in sorted(candidates, key=_candidate_score):
        matches = _candidate_matches(song)
        suggestion = _song_summary(song)
        preview = _candidate_preview_payload(song, min_preview_seconds=min_preview_seconds)
        suggestion["platform_ids"] = _candidate_platform_ids(song)
        suggestion["preview"] = preview
        suggestion["usage_history"] = _candidate_usage_history(song)
        suggestion["constraint_matches"] = matches
        suggestion["explanation"] = _candidate_explanation(song, matches, preview["available"])
        suggestion["same_genre"] = matches["same_genre"]
        suggestion["same_decade"] = matches["same_decade"]
        suggestion["year_distance"] = (
            abs(song.year - original_song.year)
            if original_song and song.year and original_song.year
            else None
        )
        suggestion["preview_check"] = {
            "required": verify_previews,
            "ok": None,
            "duration_seconds": None,
            "issue_code": None,
        }
        suggestions.append(suggestion)

    if verify_previews:
        verified = []
        with tempfile.TemporaryDirectory() as temp_dir:
            for suggestion in suggestions:
                song = db.session.get(Song, suggestion["id"])
                preview_url, audio, issue = _download_preview_audio(song, temp_dir)
                suggestion["preview_url"] = preview_url or suggestion["preview_url"]
                if issue:
                    suggestion["preview_check"]["ok"] = False
                    suggestion["preview_check"]["issue_code"] = issue["code"]
                    suggestion["preview"]["issue_code"] = issue["code"]
                    suggestion["preview"]["available"] = False
                    continue
                duration_seconds = len(audio) / 1000 if audio else 0
                suggestion["preview_check"]["duration_seconds"] = round(duration_seconds, 3)
                suggestion["preview_check"]["ok"] = duration_seconds >= min_preview_seconds
                suggestion["preview"]["duration_seconds"] = round(duration_seconds, 3)
                suggestion["preview"]["available"] = duration_seconds >= min_preview_seconds
                if duration_seconds < min_preview_seconds:
                    suggestion["preview_check"]["issue_code"] = "preview_too_short"
                    suggestion["preview"]["issue_code"] = "preview_too_short"
                    continue
                verified.append(suggestion)
                if len(verified) >= limit:
                    break
        suggestions = verified

    return {
        "round_id": round_id,
        "round_name": round_obj.name if round_obj else None,
        "position": position,
        "original_song": (
            _song_summary(original_song)
            if original_song
            else {"id": song_ids[index]} if index is not None else None
        ),
        "count": min(len(suggestions), limit),
        "suggestions": suggestions[:limit],
        "filters": {
            "query": query,
            "song_id": song_id,
            "artist": artist,
            "title": title,
            "theme": theme,
            "preferred_genre": preferred_genre,
            "preferred_decade": preferred_decade,
            "preferred_mood": preferred_mood,
            "preferred_artist": preferred_artist,
            "prefer_same_genre": prefer_same_genre,
            "prefer_same_decade": prefer_same_decade,
            "constraints": constraints,
            "require_deezer_id": require_deezer_id,
            "verify_previews": verify_previews,
            "excluded_song_ids": sorted(excluded_ids),
        },
        "agent_notes": [
            "Candidates are read-only; use replace_round_song to apply one.",
            "Prefer candidates with preview.available=true and low usage_history.used_count.",
            "If verify_previews=false, preview.duration_seconds is unknown until the package gate checks audio.",
        ],
    }


def suggest_additional_songs(
    round_id: int,
    options: AdditionalSongSuggestionOptions | None = None,
) -> dict[str, Any]:
    """Suggest catalog songs that can be added to an incomplete round."""
    options = options or AdditionalSongSuggestionOptions()
    limit = options.limit
    query = options.query
    require_deezer_id = options.require_deezer_id
    verify_previews = options.verify_previews
    min_preview_seconds = options.min_preview_seconds
    if limit < 1 or limit > 50:
        raise AutomationError("limit must be between 1 and 50.")

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")

    excluded_ids = set(_round_song_ids(round_obj))
    song_query = Song.query.filter(~Song.id.in_(excluded_ids))
    if require_deezer_id:
        song_query = song_query.filter(Song.deezer_id.isnot(None))
    if query:
        pattern = f"%{query.strip()}%"
        song_query = song_query.filter(or_(Song.title.ilike(pattern), Song.artist.ilike(pattern)))

    candidates = song_query.limit(250).all()

    def _candidate_score(song: Song) -> tuple[int, int, str, str]:
        preview_signal = 1 if song.preview_url or song.deezer_preview_url or song.spotify_preview_url else 0
        used_count = song.used_count or 0
        return (-preview_signal, used_count, song.artist or "", song.title or "")

    suggestions = []
    for song in sorted(candidates, key=_candidate_score):
        suggestion = _song_summary(song)
        suggestion["preview_check"] = {
            "required": verify_previews,
            "ok": None,
            "duration_seconds": None,
            "issue_code": None,
        }
        suggestions.append(suggestion)

    if verify_previews:
        verified = []
        with tempfile.TemporaryDirectory() as temp_dir:
            for suggestion in suggestions:
                song = db.session.get(Song, suggestion["id"])
                preview_url, audio, issue = _download_preview_audio(song, temp_dir)
                suggestion["preview_url"] = preview_url or suggestion["preview_url"]
                if issue:
                    suggestion["preview_check"]["ok"] = False
                    suggestion["preview_check"]["issue_code"] = issue["code"]
                    continue
                duration_seconds = len(audio) / 1000 if audio else 0
                suggestion["preview_check"]["duration_seconds"] = round(duration_seconds, 3)
                suggestion["preview_check"]["ok"] = duration_seconds >= min_preview_seconds
                if duration_seconds < min_preview_seconds:
                    suggestion["preview_check"]["issue_code"] = "preview_too_short"
                    continue
                verified.append(suggestion)
                if len(verified) >= limit:
                    break
        suggestions = verified

    return {
        "round_id": round_id,
        "round_name": round_obj.name,
        "count": min(len(suggestions), limit),
        "suggestions": suggestions[:limit],
        "filters": {
            "query": query,
            "require_deezer_id": require_deezer_id,
            "verify_previews": verify_previews,
            "excluded_song_ids": sorted(excluded_ids),
        },
    }


def _spotify_playlist_song_ids(playlist_id: str, limit: int, user_id: int | None) -> list[int]:
    from musicround.routes.generate import get_songs_from_spotify_playlist

    user = _find_user(user_id)
    with current_app.test_request_context():
        login_user(user)
        try:
            songs = get_songs_from_spotify_playlist(playlist_id)
        finally:
            logout_user()
    return [song.id for song in songs[:limit]]


def _deezer_playlist_song_ids(playlist_id: str, limit: int) -> list[int]:
    deezer_client = current_app.config.get("deezer")
    if not deezer_client:
        raise AutomationError("Deezer client is not configured.")

    tracks = deezer_client.get_playlist_tracks(playlist_id)
    song_ids = []
    lastfm_key = current_app.config.get("LASTFM_API_KEY")
    for track in tracks[:limit]:
        track_id = track.get("id")
        if not track_id:
            continue
        song, _ = deezer_client.import_track(track_id, lastfm_api_key=lastfm_key)
        if song:
            song_ids.append(song.id)
    db.session.commit()
    return song_ids


def create_round_from_playlist(
    service_name: str,
    playlist_id_or_url: str,
    name: str | None = None,
    count: int = 8,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Import a playlist and create a manual round from the imported songs."""
    imported = import_catalog_item(service_name, "playlist", playlist_id_or_url, user_id=user_id)
    playlist_id = imported["item_id"]
    source_positions = imported.get("result", {}).get("playlist_positions") or []
    if source_positions:
        position_map = _playlist_position_map([], count, source_positions=source_positions)
        song_ids = [
            item["song_id"]
            for item in position_map
            if item["resolved"] and item.get("song_id") is not None
        ]
    elif service_name.lower() == "spotify":
        song_ids = _spotify_playlist_song_ids(playlist_id, count, user_id)
        position_map = _playlist_position_map(song_ids, count)
    else:
        song_ids = imported.get("result", {}).get(
            "imported_song_ids"
        ) or _deezer_playlist_song_ids(playlist_id, count)
        position_map = _playlist_position_map(song_ids, count)
    if not song_ids and not position_map:
        raise AutomationError("Playlist import did not return song IDs to build a round.")
    if len(song_ids) < count:
        message = (
            f"Playlist import resolved {len(song_ids)} songs; "
            f"expected exactly {count} for a complete quiz round."
        )
        raise AutomationError(
            message,
            details={
                "success": False,
                "status": "needs_more_songs",
                "service": service_name.lower(),
                "playlist_id": playlist_id,
                "expected_song_count": count,
                "resolved_song_count": len(song_ids),
                "missing_count": count - len(song_ids),
                "resolved_positions": position_map,
                "missing_positions": [
                    item["position"]
                    for item in position_map
                    if not item["resolved"]
                ],
                "import": imported,
                "hints": [message],
                "remediation": [
                    {
                        "action": "add_or_replace_playlist_tracks",
                        "message": message,
                        "expected_song_count": count,
                        "resolved_song_count": len(song_ids),
                    }
                ],
            },
        )
    round_result = create_round(
        name=name,
        round_type="manual",
        count=count,
        song_ids=song_ids[:count],
    )
    return {
        "import": imported,
        "round": round_result["round"],
        "resolved_positions": position_map,
    }


def generate_round_pdf(round_id: int) -> dict[str, Any]:
    from musicround.routes.rounds import generate_pdf

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    try:
        require_round_artifact_storage(include_mp3=False, include_pdf=True)
    except RuntimeError as exc:
        current_app.logger.error("PDF generation blocked by unhealthy artifact storage: %s", exc)
        raise AutomationError(
            AUTOMATION_STORAGE_ERROR,
            details=check_round_artifact_storage(include_mp3=False),
        ) from exc
    pdf_data = generate_pdf(round_id)
    if isinstance(pdf_data, str):
        raise AutomationError(pdf_data)
    round_obj.pdf_generated = True
    round_obj.last_generated_at = datetime.utcnow()
    db.session.commit()
    path = round_pdf_path(round_id)
    return {"round_id": round_id, "path": path, "bytes": len(pdf_data)}


def generate_round_mp3(
    round_id: int,
    user_id: int | None = None,
    force_regenerate: bool = True,
) -> dict[str, Any]:
    from musicround.routes.rounds import round_mp3

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    user = _find_user(user_id)
    try:
        require_round_artifact_storage(include_mp3=True, include_pdf=False)
    except RuntimeError as exc:
        current_app.logger.error("MP3 generation blocked by unhealthy artifact storage: %s", exc)
        raise AutomationError(
            AUTOMATION_STORAGE_ERROR,
            details=check_round_artifact_storage(include_pdf=False),
        ) from exc
    form_data = {"force": "true"} if force_regenerate else None
    with current_app.test_request_context(
        method="POST",
        data=form_data,
        headers={"X-Requested-With": "XMLHttpRequest"},
    ):
        login_user(user)
        try:
            response = round_mp3(round_id)
        finally:
            logout_user()

    if hasattr(response, "get_json"):
        payload = response.get_json(silent=True) or {}
        if payload.get("success") is False or payload.get("error"):
            raise AutomationError(payload.get("error", "MP3 generation failed."))

    path = round_mp3_path(round_id)
    if not os.path.exists(path):
        current_app.logger.error("MP3 generation for round %s did not create %s", round_id, path)
        raise AutomationError(AUTOMATION_MP3_GENERATION_ERROR)
    return {"round_id": round_id, "path": path, "bytes": os.path.getsize(path)}


def generate_round_assets(
    round_id: int,
    user_id: int | None = None,
    include_pdf: bool = True,
    include_mp3: bool = True,
    force_mp3_regenerate: bool = True,
) -> dict[str, Any]:
    """Generate requested round assets."""
    try:
        require_round_artifact_storage(include_mp3=include_mp3, include_pdf=include_pdf)
    except RuntimeError as exc:
        current_app.logger.error("Round asset generation blocked by unhealthy artifact storage: %s", exc)
        raise AutomationError(
            AUTOMATION_STORAGE_ERROR,
            details=check_round_artifact_storage(include_mp3=include_mp3, include_pdf=include_pdf),
        ) from exc
    assets: dict[str, Any] = {
        "round_id": round_id,
        "review_url_path": f"/rounds/{round_id}/bundle-review",
    }
    if include_pdf:
        assets["pdf"] = generate_round_pdf(round_id)
    if include_mp3:
        assets["mp3"] = generate_round_mp3(
            round_id,
            user_id=user_id,
            force_regenerate=force_mp3_regenerate,
        )
    return assets


def generate_round_assets_batch(
    round_ids: Iterable[int],
    user_id: int | None = None,
    include_pdf: bool = True,
    include_mp3: bool = True,
    force_mp3_regenerate: bool = True,
) -> dict[str, Any]:
    """Generate requested assets for several rounds without aborting the whole batch."""
    normalized_round_ids = _normalize_round_ids(round_ids)
    results: list[dict[str, Any]] = []
    success_count = 0
    error_count = 0

    for round_id in normalized_round_ids:
        try:
            assets = generate_round_assets(
                round_id=round_id,
                user_id=user_id,
                include_pdf=include_pdf,
                include_mp3=include_mp3,
                force_mp3_regenerate=force_mp3_regenerate,
            )
        except AutomationError as exc:
            error_count += 1
            results.append(
                {
                    "round_id": round_id,
                    "ok": False,
                    "status": "error",
                    "error": str(exc),
                    "details": exc.details,
                }
            )
            continue

        success_count += 1
        results.append(
            {
                "round_id": round_id,
                "ok": True,
                "status": "generated",
                "assets": assets,
                "review_url_path": assets.get("review_url_path"),
            }
        )

    return {
        "ok": error_count == 0,
        "status": "ok" if error_count == 0 else "error",
        "round_ids": normalized_round_ids,
        "count": len(normalized_round_ids),
        "success_count": success_count,
        "error_count": error_count,
        "results": results,
        "generated_round_ids": [
            item["round_id"] for item in results if item.get("ok")
        ],
        "failed_round_ids": [
            item["round_id"] for item in results if not item.get("ok")
        ],
        "hints": [
            "Rerun inspect_round_package_batch before scheduling or sending generated rounds.",
            "Repair failed_round_ids, then rerun this asset generation batch.",
        ],
    }


def _quality_issue(
    code: str,
    message: str,
    song: Song | None = None,
    details: dict[str, Any] | None = None,
    severity: str = "error",
) -> dict[str, Any]:
    issue: dict[str, Any] = {"code": code, "severity": severity, "message": message}
    if song:
        issue["song"] = {
            "id": song.id,
            "title": song.title,
            "artist": song.artist,
            "deezer_id": song.deezer_id,
            "spotify_id": song.spotify_id,
        }
    if details:
        issue["details"] = details
    return issue


def _blocking_quality_issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [issue for issue in issues if issue.get("severity", "error") != "warning"]


def _download_preview_audio(
    song: Song, temp_dir: str
) -> tuple[str | None, AudioSegment | None, dict[str, Any] | None]:
    if not song.deezer_id:
        return None, None, _quality_issue(
            "missing_deezer_id",
            f"{song.artist} - {song.title} has no Deezer ID, so the MP3 generator will skip it.",
            song,
        )

    deezer_client = current_app.config.get("deezer")
    if not deezer_client:
        return None, None, _quality_issue(
            "deezer_client_missing",
            "The Deezer client is not configured, so preview availability cannot be verified.",
            song,
        )

    try:
        track = deezer_client.get_track(song.deezer_id)
    except Exception as exc:
        current_app.logger.error(
            "Deezer metadata lookup failed for song %s (%s): %s",
            song.id,
            song.deezer_id,
            exc,
            exc_info=True,
        )
        return None, None, _quality_issue(
            "deezer_lookup_failed",
            f"Could not fetch Deezer metadata for {song.artist} - {song.title}. Check the server logs.",
            song,
        )

    preview_url = track.get("preview") if isinstance(track, dict) else None
    if not preview_url:
        return None, None, _quality_issue(
            "missing_preview_url",
            f"{song.artist} - {song.title} has no Deezer preview URL.",
            song,
        )

    try:
        response = requests.get(preview_url, stream=True, timeout=30)
        response.raise_for_status()
        preview_path = os.path.join(temp_dir, f"preview_{song.id}.mp3")
        with open(preview_path, "wb") as preview_file:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    preview_file.write(chunk)
        return preview_url, AudioSegment.from_file(preview_path), None
    except Exception as exc:
        current_app.logger.error(
            "Preview download/decode failed for song %s (%s): %s",
            song.id,
            song.deezer_id,
            exc,
            exc_info=True,
        )
        return preview_url, None, _quality_issue(
            "preview_download_failed",
            f"Could not download or decode preview for {song.artist} - {song.title}. Replace this song or retry later.",
            song,
            {"preview_url_present": bool(preview_url)},
        )


def _selected_track_hint_scripts(round_id: int) -> list[RoundAudioScript]:
    """Return selected generated per-track hints in playback order."""
    return (
        RoundAudioScript.query.filter_by(
            round_id=round_id,
            script_type="track_hint",
            selected=True,
        )
        .filter(RoundAudioScript.generated_mp3_path.isnot(None))
        .order_by(RoundAudioScript.cue_position.asc(), RoundAudioScript.id.asc())
        .all()
    )


def _round_audio_components(
    user: User, song_count: int, round_id: int | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    components: dict[str, Any] = {
        "custom_audio_ms": {},
        "number_audio_ms": [],
        "hint_audio_ms": {},
    }

    for mp3_type in ("intro", "replay", "outro"):
        try:
            segment = AudioSegment.from_mp3(get_mp3_path(user, mp3_type, round_id=round_id))
            components["custom_audio_ms"][mp3_type] = len(segment)
        except Exception as exc:
            current_app.logger.error(
                "Could not load %s audio for duration validation: %s",
                mp3_type,
                exc,
                exc_info=True,
            )
            issues.append(
                _quality_issue(
                    "custom_audio_failed",
                    f"Could not load {mp3_type} audio for duration validation. Check the server logs.",
                )
            )

    for index in range(song_count):
        path = os.path.join(current_app.root_path, "static", "audio", f"{index + 1}.mp3")
        try:
            components["number_audio_ms"].append(len(AudioSegment.from_mp3(path)))
        except Exception as exc:
            current_app.logger.error(
                "Could not load number announcement %s for duration validation: %s",
                index + 1,
                exc,
                exc_info=True,
            )
            issues.append(
                _quality_issue(
                    "number_audio_failed",
                    f"Could not load number announcement {index + 1}. Check the server logs.",
                )
            )

    if round_id is not None:
        for script in _selected_track_hint_scripts(round_id):
            if not script.cue_position:
                continue
            path = restore_data_audio(script.generated_mp3_path) or app_data_path(
                script.generated_mp3_path
            )
            try:
                components["hint_audio_ms"][script.cue_position] = len(AudioSegment.from_mp3(path))
            except Exception as exc:
                current_app.logger.error(
                    "Could not load hint audio for round %s position %s: %s",
                    round_id,
                    script.cue_position,
                    exc,
                    exc_info=True,
                )
                issues.append(
                    _quality_issue(
                        "track_hint_audio_failed",
                        f"Could not load hint audio for position {script.cue_position}. Check the server logs.",
                    )
                )

    return components, issues


def _round_repair_report(quality: dict[str, Any]) -> dict[str, Any]:
    round_label = quality.get("round_name") or f"Round {quality.get('round_id')}"
    status = quality.get("status", "blocked")
    ok = bool(quality.get("ok"))
    issues = quality.get("issues", [])
    blocking_issues = _blocking_quality_issues(issues)
    warning_issues = [issue for issue in issues if issue.get("severity") == "warning"]
    remediation = quality.get("remediation", [])
    preview_checks = quality.get("preview_checks", [])

    if ok:
        headline = f"{round_label} is ready to send."
        warning_suffix = (
            f" {len(warning_issues)} warning(s) should be reviewed."
            if warning_issues
            else ""
        )
        summary = (
            f"{quality.get('resolved_song_count', quality.get('song_count', 0))} songs, "
            "all blocking preview and generated asset checks passed the package gate."
            f"{warning_suffix}"
        )
    else:
        headline = f"{round_label} is blocked: {status}."
        summary = (
            f"{len(blocking_issues)} blocker(s) found. Expected "
            f"{quality.get('expected_song_count')} songs, found "
            f"{quality.get('resolved_song_count', quality.get('song_count'))} playable songs."
        )

    blockers: list[str] = []
    warnings: list[str] = []
    for issue in blocking_issues:
        song = issue.get("song")
        prefix = ""
        if song:
            prefix = f"{song.get('artist')} - {song.get('title')}: "
        blockers.append(f"{prefix}{issue.get('message')}")
    for issue in warning_issues:
        song = issue.get("song")
        prefix = ""
        if song:
            prefix = f"{song.get('artist')} - {song.get('title')}: "
        warnings.append(f"{prefix}{issue.get('message')}")

    failed_positions = []
    for check in preview_checks:
        if check.get("ok"):
            continue
        failed_positions.append(
            {
                "position": check.get("position"),
                "song_id": check.get("song_id"),
                "artist": check.get("artist"),
                "title": check.get("title"),
                "issue_code": check.get("issue_code"),
                "message": (
                    f"Position {check.get('position')}: "
                    f"{check.get('artist')} - {check.get('title')}"
                ),
            }
        )

    actions = []
    seen_actions = set()
    for item in remediation:
        action = item.get("action")
        if action == "replace_position":
            text = (
                f"Replace position {item.get('position')} "
                f"({item.get('artist')} - {item.get('title')}) and regenerate assets."
            )
        elif action == "add_missing_track":
            text = (
                f"Add {item.get('expected_song_count') - item.get('actual_song_count')} "
                "missing song(s), then regenerate assets."
            )
        elif action == "remove_extra_track":
            text = "Remove extra song(s), then regenerate assets."
        elif action == "replace_unresolved_positions":
            positions = ", ".join(str(position) for position in item.get("positions", []))
            text = f"Replace unresolved position(s) {positions}, then regenerate assets."
        elif action == "regenerate_assets":
            text = "Regenerate PDF and MP3, then rerun the package inspection."
        else:
            text = item.get("message") or f"Run remediation action {action}."
        if text not in seen_actions:
            seen_actions.add(text)
            actions.append({"action": action, "message": text, "details": item})

    if status == "needs_substitution" and failed_positions:
        next_step = (
            "Call suggest_replacement_songs for each failed position, then "
            "replace_round_song, regenerate assets, and rerun inspect_round_package."
        )
    elif status == "needs_more_songs":
        next_step = (
            "Complete the round to exactly the expected number of playable songs, "
            "regenerate assets, and rerun inspect_round_package."
        )
    elif status == "render_failed":
        next_step = "Regenerate assets or fix the renderer inputs, then rerun inspect_round_package."
    elif ok:
        next_step = "Send the round email."
    else:
        next_step = "Resolve the listed blockers and rerun inspect_round_package."

    markdown_lines = [f"# {headline}", "", summary]
    if blockers:
        markdown_lines.extend(["", "## Blockers"])
        markdown_lines.extend(f"- {blocker}" for blocker in blockers)
    if warnings:
        markdown_lines.extend(["", "## Warnings"])
        markdown_lines.extend(f"- {warning}" for warning in warnings)
    if actions:
        markdown_lines.extend(["", "## Repair actions"])
        markdown_lines.extend(f"- {action['message']}" for action in actions)
    markdown_lines.extend(["", "## Next step", next_step])

    return {
        "headline": headline,
        "summary": summary,
        "status": status,
        "ok": ok,
        "blockers": blockers,
        "warnings": warnings,
        "failed_positions": failed_positions,
        "actions": actions,
        "next_step": next_step,
        "markdown": "\n".join(markdown_lines),
    }


def inspect_round_package(
    round_id: int,
    user_id: int | None = None,
    expected_song_count: int = 8,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Validate a generated round bundle before it is allowed to leave by email."""
    if expected_song_count < 1:
        raise AutomationError("expected_song_count must be at least 1.")
    if not math.isfinite(min_preview_seconds) or not math.isfinite(max_preview_seconds):
        raise AutomationError("preview duration limits must be finite.")
    if min_preview_seconds < 0 or max_preview_seconds < 0:
        raise AutomationError("preview duration limits must not be negative.")
    if min_preview_seconds > max_preview_seconds:
        raise AutomationError("min_preview_seconds must not exceed max_preview_seconds.")
    if not math.isfinite(duration_tolerance_seconds):
        raise AutomationError("duration_tolerance_seconds must be finite.")
    if duration_tolerance_seconds < 0:
        raise AutomationError("duration_tolerance_seconds must not be negative.")

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")

    user = _find_user(user_id)
    song_ids = _round_song_ids(round_obj)
    songs_by_id = {
        song.id: song
        for song in Song.query.filter(Song.id.in_(song_ids)).all()
    }
    songs = [songs_by_id[song_id] for song_id in song_ids if song_id in songs_by_id]
    song_slots = [
        {
            "position": index,
            "stored_song_id": song_id,
            "resolved": song_id in songs_by_id,
            "song": _song_summary(songs_by_id[song_id]) if song_id in songs_by_id else None,
        }
        for index, song_id in enumerate(song_ids, start=1)
    ]
    issues: list[dict[str, Any]] = []
    preview_checks: list[dict[str, Any]] = []
    remediation: list[dict[str, Any]] = []
    total_preview_ms = 0
    preview_ms_by_position: dict[int, int] = {}
    service_health = {
        "artifact_storage": artifact_storage_service_health(),
        "spotify": spotify_service_health(user),
        "dropbox": dropbox_service_health(user),
    }
    storage = service_health["artifact_storage"]
    for issue in storage["issues"]:
        issues.append(issue)
        remediation.append(
            {
                "action": "repair_storage",
                "issue_code": issue["code"],
                "message": issue["message"],
                "hint": issue["details"].get("hint"),
                "path": issue["details"].get("path"),
            }
        )

    actual_song_count = len(song_ids)
    if actual_song_count != expected_song_count:
        code = "actual_song_count_mismatch"
        message = (
            f"Round {round_id} has {actual_song_count} stored songs; "
            f"expected exactly {expected_song_count}."
        )
        issues.append(
            _quality_issue(
                code,
                message,
                details={
                    "expected_song_count": expected_song_count,
                    "actual_song_count": actual_song_count,
                },
            )
        )
        remediation.append(
            {
                "action": "add_missing_track"
                if actual_song_count < expected_song_count
                else "remove_extra_track",
                "message": message,
                "expected_song_count": expected_song_count,
                "actual_song_count": actual_song_count,
            }
        )

    resolved_song_count = len(songs)
    if resolved_song_count != actual_song_count:
        resolved_song_ids = {song.id for song in songs}
        unresolved_positions = [
            index + 1
            for index, song_id in enumerate(song_ids)
            if song_id not in resolved_song_ids
        ]
        message = (
            f"Round {round_id} resolves to {resolved_song_count} playable songs "
            f"from {actual_song_count} stored IDs."
        )
        issues.append(
            _quality_issue(
                "resolved_song_count_mismatch",
                message,
                details={
                    "expected_song_count": expected_song_count,
                    "actual_song_count": actual_song_count,
                    "resolved_song_count": resolved_song_count,
                    "unresolved_positions": unresolved_positions,
                },
            )
        )
        remediation.append(
            {
                "action": "replace_unresolved_positions",
                "message": message,
                "positions": unresolved_positions,
                "expected_song_count": expected_song_count,
                "resolved_song_count": resolved_song_count,
            }
        )

    with tempfile.TemporaryDirectory() as temp_dir:
        for slot in song_slots:
            song = songs_by_id.get(slot["stored_song_id"])
            if not song:
                continue
            index = slot["position"]
            preview_url, audio, issue = _download_preview_audio(song, temp_dir)
            check = {
                "position": index,
                "stored_song_id": slot["stored_song_id"],
                "song_id": song.id,
                "title": song.title,
                "artist": song.artist,
                "preview_url": preview_url,
                "duration_seconds": None,
                "issue_code": None,
                "remediation": None,
                "ok": False,
            }
            if issue:
                issues.append(issue)
                check["issue_code"] = issue["code"]
                check["remediation"] = "replace_position"
                remediation.append(
                    {
                        "action": "replace_position",
                        "position": index,
                        "song_id": song.id,
                        "artist": song.artist,
                        "title": song.title,
                        "issue_code": issue["code"],
                        "message": issue["message"],
                    }
                )
            elif audio:
                duration_seconds = len(audio) / 1000
                total_preview_ms += len(audio)
                preview_ms_by_position[index] = len(audio)
                check["duration_seconds"] = round(duration_seconds, 3)
                check["ok"] = True
                if duration_seconds < min_preview_seconds:
                    check["ok"] = False
                    issue = _quality_issue(
                        "preview_too_short",
                        (
                            f"{song.artist} - {song.title} preview is "
                            f"{duration_seconds:.1f}s; expected at least "
                            f"{min_preview_seconds:.1f}s."
                        ),
                        song,
                        {"duration_seconds": round(duration_seconds, 3)},
                    )
                    issues.append(issue)
                    check["issue_code"] = issue["code"]
                    check["remediation"] = "replace_position"
                    remediation.append(
                        {
                            "action": "replace_position",
                            "position": index,
                            "song_id": song.id,
                            "artist": song.artist,
                            "title": song.title,
                            "issue_code": issue["code"],
                            "message": issue["message"],
                        }
                    )
                elif duration_seconds > max_preview_seconds:
                    check["ok"] = False
                    issue = _quality_issue(
                        "preview_too_long",
                        (
                            f"{song.artist} - {song.title} preview is "
                            f"{duration_seconds:.1f}s; expected at most "
                            f"{max_preview_seconds:.1f}s."
                        ),
                        song,
                        {"duration_seconds": round(duration_seconds, 3)},
                    )
                    issues.append(issue)
                    check["issue_code"] = issue["code"]
                    check["remediation"] = "replace_position"
                    remediation.append(
                        {
                            "action": "replace_position",
                            "position": index,
                            "song_id": song.id,
                            "artist": song.artist,
                            "title": song.title,
                            "issue_code": issue["code"],
                            "message": issue["message"],
                        }
                    )
            preview_checks.append(check)

    components, component_issues = _round_audio_components(user, len(songs), round_id=round_id)
    issues.extend(component_issues)
    expected_ms = None
    if not component_issues:
        custom_audio_ms = components["custom_audio_ms"]
        expected_ms = (
            custom_audio_ms.get("intro", 0)
            + custom_audio_ms.get("replay", 0)
            + custom_audio_ms.get("outro", 0)
            + 2 * sum(components["number_audio_ms"])
            + sum((components.get("hint_audio_ms") or {}).values())
            + 2 * total_preview_ms
        )
        track_slot_ms = []
        number_audio_ms = components.get("number_audio_ms") or []
        hint_audio_ms = components.get("hint_audio_ms") or {}
        for position, preview_ms in preview_ms_by_position.items():
            number_ms = number_audio_ms[position - 1] if position - 1 < len(number_audio_ms) else 0
            track_slot_ms.append((2 * preview_ms) + (2 * number_ms) + hint_audio_ms.get(position, 0))
        if track_slot_ms:
            components["expected_track_slot_seconds"] = [
                round(value / 1000, 3) for value in track_slot_ms
            ]
            components["minimum_expected_track_slot_seconds"] = round(min(track_slot_ms) / 1000, 3)

    pdf_result: dict[str, Any] | None = None
    mp3_result: dict[str, Any] | None = None
    try:
        pdf_result = inspect_pdf_quality(round_id=round_id)
        for warning in pdf_result.get("warnings", []):
            issues.append(_quality_issue("pdf_quality_warning", warning, severity="warning"))
    except Exception as exc:
        current_app.logger.error("PDF inspection failed for round %s: %s", round_id, exc, exc_info=True)
        issues.append(_quality_issue("pdf_inspection_failed", AUTOMATION_PDF_INSPECTION_ERROR))

    try:
        mp3_result = inspect_mp3_quality(round_id=round_id)
        for warning in mp3_result.get("warnings", []):
            issues.append(_quality_issue("mp3_quality_warning", warning, severity="warning"))
    except Exception as exc:
        current_app.logger.error("MP3 inspection failed for round %s: %s", round_id, exc, exc_info=True)
        issues.append(_quality_issue("mp3_inspection_failed", AUTOMATION_MP3_INSPECTION_ERROR))

    if expected_ms is not None and mp3_result and mp3_result.get("duration_seconds") is not None:
        expected_seconds = expected_ms / 1000
        actual_seconds = float(mp3_result["duration_seconds"])
        delta_seconds = actual_seconds - expected_seconds
        if abs(delta_seconds) > duration_tolerance_seconds:
            minimum_slot_seconds = components.get("minimum_expected_track_slot_seconds")
            missing_slot_threshold = (
                max(
                    duration_tolerance_seconds,
                    MIN_MP3_DURATION_MISMATCH_BLOCK_SECONDS,
                    minimum_slot_seconds * MP3_DURATION_MISSING_SLOT_FACTOR,
                )
                if minimum_slot_seconds
                else max(duration_tolerance_seconds, MIN_MP3_DURATION_MISMATCH_BLOCK_SECONDS)
            )
            severity = "error" if abs(delta_seconds) >= missing_slot_threshold else "warning"
            issue = _quality_issue(
                "round_mp3_duration_mismatch",
                (
                    f"Generated MP3 is {actual_seconds:.1f}s, expected about "
                    f"{expected_seconds:.1f}s from intro, replay, outro, number "
                    "announcements, optional hints, and two plays of every preview."
                ),
                details={
                    "actual_seconds": round(actual_seconds, 3),
                    "expected_seconds": round(expected_seconds, 3),
                    "delta_seconds": round(delta_seconds, 3),
                    "tolerance_seconds": duration_tolerance_seconds,
                    "blocking_threshold_seconds": round(missing_slot_threshold, 3),
                },
                severity=severity,
            )
            issues.append(issue)
            remediation.append(
                {
                    "action": "regenerate_assets",
                    "issue_code": issue["code"],
                    "message": issue["message"],
                }
            )

    blocking_issues = _blocking_quality_issues(issues)
    blocking_issue_codes = {issue["code"] for issue in blocking_issues}
    if not blocking_issues:
        status = "ok"
    elif blocking_issue_codes & {"actual_song_count_mismatch", "resolved_song_count_mismatch"}:
        status = "needs_more_songs" if len(songs) < expected_song_count else "blocked"
    elif blocking_issue_codes & {
        "missing_deezer_id",
        "missing_preview_url",
        "preview_too_short",
        "preview_too_long",
        "preview_download_failed",
    }:
        status = "needs_substitution"
    elif blocking_issue_codes & {
        "artifact_storage_missing",
        "artifact_storage_not_directory",
        "artifact_storage_not_writable",
    }:
        status = "storage_unhealthy"
    elif blocking_issue_codes & {"pdf_inspection_failed", "mp3_inspection_failed", "round_mp3_duration_mismatch"}:
        status = "render_failed"
    else:
        status = "blocked"

    result = {
        "round_id": round_id,
        "round_name": round_obj.name,
        "status": status,
        "expected_song_count": expected_song_count,
        "actual_song_count": actual_song_count,
        "resolved_song_count": resolved_song_count,
        "song_count": len(songs),
        "song_slots": song_slots,
        "preview_checks": preview_checks,
        "components": components,
        "storage": storage,
        "service_health": service_health,
        "expected_duration_seconds": None if expected_ms is None else round(expected_ms / 1000, 3),
        "pdf": pdf_result,
        "mp3": mp3_result,
        "issues": issues,
        "warnings": [issue for issue in issues if issue.get("severity") == "warning"],
        "blocking_issue_count": len(blocking_issues),
        "hints": [issue["message"] for issue in blocking_issues],
        "remediation": remediation,
        "ok": not blocking_issues,
    }
    result["report"] = _round_repair_report(result)
    return result


def round_repair_report(
    round_id: int,
    user_id: int | None = None,
    expected_song_count: int = 8,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Return the package quality payload plus a human-readable repair report."""
    quality = inspect_round_package(
        round_id=round_id,
        user_id=user_id,
        expected_song_count=expected_song_count,
        min_preview_seconds=min_preview_seconds,
        max_preview_seconds=max_preview_seconds,
        duration_tolerance_seconds=duration_tolerance_seconds,
    )
    return {"quality": quality, "report": quality["report"]}


def _normalize_round_ids(round_ids: Iterable[int]) -> list[int]:
    normalized_round_ids: list[int] = []
    seen_round_ids: set[int] = set()
    for value in round_ids or []:
        try:
            round_id = int(value)
        except (TypeError, ValueError) as exc:
            raise AutomationError("round_ids must contain only integer round IDs.") from exc
        if round_id < 1:
            raise AutomationError("round_ids must contain positive round IDs.")
        if round_id in seen_round_ids:
            continue
        normalized_round_ids.append(round_id)
        seen_round_ids.add(round_id)

    if not normalized_round_ids:
        raise AutomationError("round_ids must contain at least one round ID.")
    if len(normalized_round_ids) > 50:
        raise AutomationError("round_ids must contain at most 50 round IDs.")
    return normalized_round_ids


def inspect_round_package_batch(
    round_ids: Iterable[int],
    user_id: int | None = None,
    expected_song_count: int = 8,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Inspect multiple round packages without aborting on one bad round."""
    normalized_round_ids = _normalize_round_ids(round_ids)

    rounds: list[dict[str, Any]] = []
    ok_count = 0
    warning_count = 0
    blocked_count = 0
    error_count = 0
    needs_repair_count = 0

    for round_id in normalized_round_ids:
        try:
            quality = inspect_round_package(
                round_id=round_id,
                user_id=user_id,
                expected_song_count=expected_song_count,
                min_preview_seconds=min_preview_seconds,
                max_preview_seconds=max_preview_seconds,
                duration_tolerance_seconds=duration_tolerance_seconds,
            )
        except AutomationError as exc:
            error_count += 1
            rounds.append(
                {
                    "round_id": round_id,
                    "ok": False,
                    "status": "error",
                    "error": str(exc),
                    "details": exc.details,
                    "ready_to_send": False,
                    "needs_repair": True,
                }
            )
            continue

        report = quality.get("report") or _round_repair_report(quality)
        round_ok = bool(quality.get("ok"))
        warnings = quality.get("warnings") or []
        blocking_issue_count = int(quality.get("blocking_issue_count") or 0)
        if round_ok:
            ok_count += 1
        if warnings:
            warning_count += 1
        if blocking_issue_count:
            blocked_count += 1
        if not round_ok:
            needs_repair_count += 1
        rounds.append(
            {
                "round_id": round_id,
                "round_name": quality.get("round_name"),
                "ok": round_ok,
                "status": quality.get("status"),
                "ready_to_send": round_ok,
                "needs_repair": not round_ok,
                "expected_song_count": quality.get("expected_song_count"),
                "actual_song_count": quality.get("actual_song_count"),
                "resolved_song_count": quality.get("resolved_song_count"),
                "blocking_issue_count": blocking_issue_count,
                "warning_count": len(warnings),
                "failed_positions": report.get("failed_positions") or [],
                "repair_actions": report.get("actions") or [],
                "next_step": report.get("next_step"),
                "headline": report.get("headline"),
                "summary": report.get("summary"),
            }
        )

    status = "ok"
    if error_count:
        status = "error"
    elif needs_repair_count:
        status = "needs_repair"
    elif warning_count:
        status = "warning"

    return {
        "ok": needs_repair_count == 0 and error_count == 0,
        "status": status,
        "round_ids": normalized_round_ids,
        "count": len(normalized_round_ids),
        "ok_count": ok_count,
        "warning_count": warning_count,
        "blocked_count": blocked_count,
        "error_count": error_count,
        "needs_repair_count": needs_repair_count,
        "rounds": rounds,
        "sendable_round_ids": [
            item["round_id"] for item in rounds if item.get("ready_to_send")
        ],
        "repair_round_ids": [
            item["round_id"] for item in rounds if item.get("needs_repair")
        ],
        "hints": [
            "Send only rounds listed in sendable_round_ids.",
            "Repair each repair_round_ids entry, regenerate assets, then rerun this batch audit.",
        ],
    }


def round_repair_plan(
    round_id: int,
    user_id: int | None = None,
    expected_song_count: int = 8,
    replacement_limit: int = 5,
    additional_limit: int = 10,
    verify_previews: bool = False,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Return a non-mutating repair plan with candidate songs for a blocked round."""
    if replacement_limit < 1 or replacement_limit > 50:
        raise AutomationError("replacement_limit must be between 1 and 50.")
    if additional_limit < 1 or additional_limit > 50:
        raise AutomationError("additional_limit must be between 1 and 50.")

    repair = round_repair_report(
        round_id=round_id,
        user_id=user_id,
        expected_song_count=expected_song_count,
        min_preview_seconds=min_preview_seconds,
        max_preview_seconds=max_preview_seconds,
        duration_tolerance_seconds=duration_tolerance_seconds,
    )
    quality = repair["quality"]
    report = repair["report"]

    failed_by_position: dict[int, dict[str, Any]] = {}
    for item in report.get("failed_positions") or []:
        try:
            position = int(item.get("position"))
        except (TypeError, ValueError):
            continue
        failed_by_position[position] = item

    for action in report.get("actions") or []:
        details = action.get("details") or {}
        if details.get("action") != "replace_unresolved_positions":
            continue
        for raw_position in details.get("positions") or []:
            try:
                position = int(raw_position)
            except (TypeError, ValueError):
                continue
            failed_by_position.setdefault(
                position,
                {
                    "position": position,
                    "issue_code": "unresolved_song",
                    "message": f"Position {position}: unresolved stored song ID.",
                },
            )

    replacement_positions: list[dict[str, Any]] = []
    for position in sorted(failed_by_position):
        failed_song = failed_by_position[position]
        try:
            suggestions = suggest_replacement_songs(
                round_id=round_id,
                position=position,
                limit=replacement_limit,
                verify_previews=verify_previews,
                min_preview_seconds=min_preview_seconds,
            )
            replacement_positions.append(
                {
                    "position": position,
                    "failed_song": failed_song,
                    "count": suggestions["count"],
                    "suggestions": suggestions["suggestions"],
                }
            )
        except AutomationError as exc:
            replacement_positions.append(
                {
                    "position": position,
                    "failed_song": failed_song,
                    "count": 0,
                    "suggestions": [],
                    "error": str(exc),
                }
            )

    actual_song_count = int(quality.get("actual_song_count") or 0)
    missing_song_count = max(0, expected_song_count - actual_song_count)
    additional_songs = None
    if missing_song_count:
        additional_songs = suggest_additional_songs(
            round_id=round_id,
            options=AdditionalSongSuggestionOptions(
                limit=max(additional_limit, missing_song_count),
                verify_previews=verify_previews,
                min_preview_seconds=min_preview_seconds,
            ),
        )

    next_actions = []
    if replacement_positions:
        next_actions.append("replace_failed_positions")
    if missing_song_count:
        next_actions.append("add_missing_songs")
    if next_actions:
        next_actions.append("regenerate_assets")
        next_actions.append("inspect_round_package")

    return {
        "round_id": round_id,
        "round_name": quality.get("round_name"),
        "ok": bool(quality.get("ok")),
        "status": quality.get("status"),
        "quality": quality,
        "report": report,
        "replacement_positions": replacement_positions,
        "missing_song_count": missing_song_count,
        "additional_songs": additional_songs,
        "next_actions": next_actions or ["send_round_email"],
        "hints": [
            "This plan is read-only; apply replacements/additions explicitly.",
            "After changes, regenerate assets and rerun inspect_round_package before sending.",
        ],
    }


def round_repair_plan_batch(
    round_ids: Iterable[int],
    user_id: int | None = None,
    expected_song_count: int = 8,
    replacement_limit: int = 5,
    additional_limit: int = 10,
    verify_previews: bool = False,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Build non-mutating repair plans for several rounds in one agent call."""
    normalized_round_ids = _normalize_round_ids(round_ids)
    plans: list[dict[str, Any]] = []
    ready_count = 0
    repair_count = 0
    error_count = 0

    for round_id in normalized_round_ids:
        try:
            plan = round_repair_plan(
                round_id=round_id,
                user_id=user_id,
                expected_song_count=expected_song_count,
                replacement_limit=replacement_limit,
                additional_limit=additional_limit,
                verify_previews=verify_previews,
                min_preview_seconds=min_preview_seconds,
                max_preview_seconds=max_preview_seconds,
                duration_tolerance_seconds=duration_tolerance_seconds,
            )
        except AutomationError as exc:
            error_count += 1
            plans.append(
                {
                    "round_id": round_id,
                    "ok": False,
                    "status": "error",
                    "error": str(exc),
                    "details": exc.details,
                    "needs_repair": True,
                }
            )
            continue

        needs_repair = not bool(plan.get("ok"))
        if needs_repair:
            repair_count += 1
        else:
            ready_count += 1
        plan["needs_repair"] = needs_repair
        plans.append(plan)

    status = "ok"
    if error_count:
        status = "error"
    elif repair_count:
        status = "needs_repair"

    return {
        "ok": repair_count == 0 and error_count == 0,
        "status": status,
        "round_ids": normalized_round_ids,
        "count": len(normalized_round_ids),
        "ready_count": ready_count,
        "repair_count": repair_count,
        "error_count": error_count,
        "plans": plans,
        "ready_round_ids": [
            item["round_id"] for item in plans if not item.get("needs_repair")
        ],
        "repair_round_ids": [
            item["round_id"] for item in plans if item.get("needs_repair")
        ],
        "hints": [
            "Apply only explicit replacement/addition actions from each plan.",
            "After repairs, regenerate assets and rerun inspect_round_package_batch.",
        ],
    }


def _import_job_summary(record: ImportJobRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "service_name": record.service_name,
        "item_type": record.item_type,
        "item_id": record.item_id,
        "item_url": record.item_url,
        "priority": record.priority,
        "user_id": record.user_id,
        "status": record.status,
        "created_at": _datetime_payload(record.created_at),
        "started_at": _datetime_payload(record.started_at),
        "completed_at": _datetime_payload(record.completed_at),
        "duration_seconds": record.duration,
        "imported_count": record.imported_count or 0,
        "skipped_count": record.skipped_count or 0,
        "attempt_count": record.attempt_count or 0,
        "max_attempts": record.max_attempts or 1,
        "error_message": record.error_message,
        **import_job_status_metadata(record),
    }


def _import_job_result_metadata(record: ImportJobRecord) -> dict[str, Any]:
    raw_metadata = getattr(record, "result_metadata", None)
    if not raw_metadata:
        return {}
    if isinstance(raw_metadata, dict):
        return raw_metadata
    try:
        parsed = json.loads(raw_metadata)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _import_job_failed_position_hints(record: ImportJobRecord) -> list[dict[str, Any]]:
    metadata = _import_job_result_metadata(record)
    positions = metadata.get("playlist_positions")
    if not isinstance(positions, list):
        return []

    failed_positions: list[dict[str, Any]] = []
    for item in positions:
        if not isinstance(item, dict) or item.get("status") == "resolved":
            continue
        failed_positions.append(
            {
                "position": item.get("position"),
                "artist": item.get("artist"),
                "title": item.get("title"),
                "song_id": item.get("song_id"),
                "status": item.get("status"),
                "reason": item.get("reason"),
                "message": (
                    f"Review playlist position {item.get('position')}: "
                    f"{item.get('artist') or 'Unknown artist'} - "
                    f"{item.get('title') or 'Unknown title'} "
                    f"({item.get('reason') or item.get('status') or 'not resolved'})."
                ),
            }
        )
    return failed_positions


def import_job_status_metadata(record: ImportJobRecord) -> dict[str, Any]:
    """Return repair-oriented metadata for import progress views and MCP clients."""
    status = record.status or "pending"
    attempts = record.attempt_count or 0
    max_attempts = record.max_attempts or 1
    imported_count = record.imported_count or 0
    skipped_count = record.skipped_count or 0
    retryable = status in {"failed", "dead_letter"}
    terminal = status in {"completed", "failed", "dead_letter"}
    progress_percent_by_status = {
        "pending": 5,
        "processing": 50,
        "completed": 100,
        "failed": 100,
        "dead_letter": 100,
    }
    progress_label_by_status = {
        "pending": "Waiting in queue",
        "processing": "Import running",
        "completed": "Import completed",
        "failed": "Retryable failure",
        "dead_letter": "Manual review required",
    }
    hints: list[str] = []
    if status == "pending":
        hints.append("This import is queued and will start when earlier jobs finish.")
    elif status == "processing":
        hints.append("Poll this job until it completes or becomes retryable.")
    elif status == "completed":
        if skipped_count:
            hints.append(f"Review {skipped_count} skipped item(s) before using the imported catalog blindly.")
        else:
            hints.append("No repair action is needed for this completed import.")
    elif status == "failed":
        hints.append("Retry this job after checking the source URL and provider token health.")
    elif status == "dead_letter":
        hints.append("This job exhausted automatic retries and needs manual review before retrying.")
    if retryable and attempts >= max_attempts:
        hints.append("Reset attempts when retrying if the underlying provider issue has been fixed.")
    if retryable and not record.error_message:
        hints.append("No detailed failure message was recorded; inspect worker logs if retry fails again.")
    if imported_count:
        hints.append(f"{imported_count} item(s) imported before this status was recorded.")
    failed_position_hints = _import_job_failed_position_hints(record)
    if failed_position_hints:
        hints.append("Review failed_position_hints for playlist positions that need replacement or retry.")

    return {
        "retryable": retryable,
        "terminal": terminal,
        "progress_percent": progress_percent_by_status.get(status, 0),
        "progress_label": progress_label_by_status.get(status, status.replace("_", " ").title()),
        "repair_hints": hints,
        "failed_position_hints": failed_position_hints,
    }


def import_progress_events(
    user_id: int | None = None,
    include_recent: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Return import queue and job status for polling MCP clients."""
    if limit < 1 or limit > 100:
        raise AutomationError("limit must be between 1 and 100.")

    queue = current_app.config.get("IMPORT_QUEUE")
    query = ImportJobRecord.query
    if user_id is not None:
        query = query.filter_by(user_id=user_id)

    statuses = ("pending", "processing", "completed", "failed", "dead_letter")
    stats = {
        status: query.filter_by(status=status).count()
        for status in statuses
    }
    active_jobs = (
        query.filter(ImportJobRecord.status.in_(("pending", "processing")))
        .order_by(
            ImportJobRecord.priority.asc(),
            ImportJobRecord.created_at.asc(),
            ImportJobRecord.id.asc(),
        )
        .limit(limit)
        .all()
    )

    recent_jobs = []
    if include_recent:
        recent_jobs = (
            query.order_by(
                ImportJobRecord.completed_at.desc().nullslast(),
                ImportJobRecord.created_at.desc(),
                ImportJobRecord.id.desc(),
            )
            .limit(limit)
            .all()
        )

    return {
        "ok": True,
        "queue_initialized": queue is not None,
        "queue_size": queue.qsize() if queue else None,
        "queue_snapshot": queue.snapshot() if queue else [],
        "stats": stats,
        "active_jobs": [_import_job_summary(record) for record in active_jobs],
        "recent_jobs": [_import_job_summary(record) for record in recent_jobs],
        "hints": [
            "Poll this tool while imports are active. Dead-letter jobs require manual review."
        ],
    }


def retry_import_job(job_id: int, reset_attempts: bool = False) -> dict[str, Any]:
    """Move a failed or dead-letter import job back to pending and enqueue it."""
    record = db.session.get(ImportJobRecord, job_id)
    if not record:
        raise AutomationError(f"Import job {job_id} was not found.")
    if record.status not in {"failed", "dead_letter"}:
        raise AutomationError(
            f"Import job {job_id} is {record.status}; only failed or dead_letter jobs can retry."
        )

    record.status = "pending"
    record.started_at = None
    record.completed_at = None
    record.error_message = None
    if reset_attempts:
        record.attempt_count = 0
    db.session.commit()

    queue = current_app.config.get("IMPORT_QUEUE") or current_app.config.get("import_queue")
    enqueued = False
    if queue:
        queue.enqueue_record(record)
        enqueued = True

    return {
        "retried": True,
        "enqueued": enqueued,
        "job": _import_job_summary(record),
        "hints": [] if enqueued else [
            "No in-process import queue is configured; a database-backed worker can still pick up this pending job."
        ],
    }


def _split_playlist_line(line: str) -> tuple[str | None, str | None, float, list[str]]:
    text = re.sub(r"^\s*(?:\d+[\).\-\s]+|[-*]\s+)", "", line).strip()
    text = text.strip("\"'")
    issues: list[str] = []
    confidence = 0.95

    if not text:
        return None, None, 0.0, ["empty_line"]

    spotify_match = re.search(r"open\.spotify\.com/track/([A-Za-z0-9]+)", text)
    deezer_match = re.search(r"deezer\.com/(?:[a-z]{2}/)?track/(\d+)", text)
    if spotify_match or deezer_match:
        issues.append("platform_track_url")
        return text, None, 0.55, issues

    for delimiter in (" - ", " – ", " — ", "\t", ";", ","):
        if delimiter in text:
            left, right = [part.strip() for part in text.split(delimiter, 1)]
            if left and right:
                return right, left, confidence, issues

    by_match = re.match(r"(.+?)\s+by\s+(.+)", text, flags=re.IGNORECASE)
    if by_match:
        return by_match.group(1).strip(), by_match.group(2).strip(), 0.85, issues

    issues.append("missing_artist")
    return text, None, 0.35, issues


def _playlist_candidate(
    line_number: int,
    raw_line: str,
    title: str | None,
    artist: str | None,
    confidence: float = 0.95,
    issues: list[str] | None = None,
) -> dict[str, Any] | None:
    title = (title or "").strip()
    artist = (artist or "").strip()
    issues = list(issues or [])
    if not title and not artist:
        return None
    if not title:
        if "missing_title" not in issues:
            issues.append("missing_title")
        confidence = min(confidence, 0.35)
    if not artist:
        if "missing_artist" not in issues:
            issues.append("missing_artist")
        confidence = min(confidence, 0.35)
    return {
        "line": line_number,
        "line_number": line_number,
        "raw": raw_line.strip(),
        "raw_line": raw_line.strip(),
        "title": title or None,
        "artist": artist or None,
        "confidence": confidence,
        "needs_review": confidence < 0.8 or bool(issues),
        "issues": issues,
    }


def _parse_headered_csv_playlist(text: str, limit: int) -> list[dict[str, Any]] | None:
    """Parse CSV-like rows only when explicit artist/title headers are present."""
    non_empty_lines = [line for line in text.splitlines() if line.strip()]
    if not non_empty_lines:
        return None

    delimiter = ";" if non_empty_lines[0].count(";") > non_empty_lines[0].count(",") else ","
    header = next(csv.reader([non_empty_lines[0]], delimiter=delimiter), [])
    normalized_header = [column.strip().casefold() for column in header]
    title_headers = {"title", "song", "song title", "track", "track title"}
    artist_headers = {"artist", "artists", "artist name", "performer"}
    if not title_headers.intersection(normalized_header):
        return None
    if not artist_headers.intersection(normalized_header):
        return None

    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    fieldnames = reader.fieldnames or []
    title_field = next(field for field in fieldnames if field.strip().casefold() in title_headers)
    artist_field = next(field for field in fieldnames if field.strip().casefold() in artist_headers)
    candidates: list[dict[str, Any]] = []
    for line_number, row in enumerate(reader, start=2):
        if len(candidates) >= limit:
            break
        raw_line = non_empty_lines[line_number - 1] if line_number - 1 < len(non_empty_lines) else ""
        candidate = _playlist_candidate(
            line_number,
            raw_line,
            row.get(title_field),
            row.get(artist_field),
        )
        if candidate:
            candidates.append(candidate)
    return candidates


def parse_text_playlist(text: str, limit: int = 100) -> dict[str, Any]:
    """Parse pasted text or CSV-like playlist rows into reviewable candidates."""
    if not text or not text.strip():
        raise AutomationError("text must not be empty.")
    if limit < 1 or limit > 500:
        raise AutomationError("limit must be between 1 and 500.")

    candidates = _parse_headered_csv_playlist(text, limit)
    if candidates is None:
        candidates = []
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            if len(candidates) >= limit:
                break
            title, artist, confidence, issues = _split_playlist_line(raw_line)
            candidate = _playlist_candidate(line_number, raw_line, title, artist, confidence, issues)
            if candidate:
                candidates.append(candidate)

    low_confidence = [candidate for candidate in candidates if candidate["needs_review"]]

    return {
        "count": len(candidates),
        "candidates": candidates,
        "low_confidence_count": len(low_confidence),
        "low_confidence": low_confidence,
        "ready_for_import": bool(candidates) and not low_confidence,
        "hints": [
            "Review low-confidence rows before importing or creating a round.",
            "Preferred format is 'Artist - Title' with one song per line.",
        ],
    }


def _catalog_match_for_candidate(candidate: dict[str, Any]) -> Song | None:
    title = (candidate.get("title") or "").strip()
    artist = (candidate.get("artist") or "").strip()
    if not title or not artist:
        return None
    return (
        Song.query.filter(Song.title.ilike(title), Song.artist.ilike(artist))
        .order_by(Song.used_count.asc(), Song.id.asc())
        .first()
    )


def resolve_text_playlist(
    text: str,
    limit: int = 100,
    min_confidence: float = 0.8,
) -> dict[str, Any]:
    """Parse a text playlist and resolve confident rows against the catalog."""
    parsed = parse_text_playlist(text, limit=limit)
    resolved = []
    unresolved = []
    for candidate in parsed["candidates"]:
        match = None
        if candidate["confidence"] >= min_confidence and not candidate["needs_review"]:
            match = _catalog_match_for_candidate(candidate)

        item = dict(candidate)
        if match:
            item["song"] = _song_summary(match)
            item["song_id"] = match.id
            item["status"] = "resolved"
            item["action"] = "accepted"
            resolved.append(item)
        else:
            item["song"] = None
            item["song_id"] = None
            if candidate["confidence"] < min_confidence:
                item.setdefault("issues", []).append("below_min_confidence")
            elif candidate["artist"]:
                item.setdefault("issues", []).append("not_found_in_catalog")
            item["status"] = "needs_review"
            item["action"] = "review_required"
            unresolved.append(item)

    rows = sorted(resolved + unresolved, key=lambda item: item["line"])
    return {
        "parsed": parsed,
        "resolved_count": len(resolved),
        "unresolved_count": len(unresolved),
        "skipped_count": 0,
        "resolved": resolved,
        "unresolved": unresolved,
        "skipped": [],
        "rows": rows,
        "ready_for_round": parsed["count"] > 0 and not unresolved,
        "source_positions": [
            {
                "position": index + 1,
                "source_line": item["line"],
                "source_raw": item["raw"],
                "song_id": item["song_id"],
                "resolved": True,
                "status": "resolved",
                "artist": item.get("artist"),
                "title": item.get("title"),
                "action": item.get("action"),
                "reason": None,
            }
            for index, item in enumerate(resolved)
        ],
        "summary": {
            "accepted_count": len(resolved),
            "edited_count": 0,
            "replaced_count": 0,
            "skipped_count": 0,
            "unresolved_count": len(unresolved),
        },
        "hints": [
            "Resolve or correct every unresolved row before creating a round.",
            "Use add_song or import_catalog_item to add missing catalog entries.",
        ],
    }


def _review_decision_for_line(
    review_decisions: list[dict[str, Any]] | dict[int | str, dict[str, Any]] | None,
    line: int,
) -> dict[str, Any]:
    if not review_decisions:
        return {}
    if isinstance(review_decisions, dict):
        decision = review_decisions.get(line) or review_decisions.get(str(line)) or {}
        return decision if isinstance(decision, dict) else {}
    for decision in review_decisions:
        try:
            decision_line = int(decision.get("line"))
        except (AttributeError, TypeError, ValueError):
            continue
        if decision_line == line:
            return decision
    return {}


def _song_for_review_replacement(decision: dict[str, Any]) -> Song | None:
    raw_song_id = decision.get("song_id") or decision.get("replacement_song_id")
    if not raw_song_id:
        return None
    try:
        song_id = int(raw_song_id)
    except (TypeError, ValueError):
        return None
    return db.session.get(Song, song_id)


def _reviewed_text_source_position(
    item: dict[str, Any],
    position: int | None,
    *,
    resolved: bool,
    status: str,
    action: str,
    reason: str | None = None,
) -> dict[str, Any]:
    song_id = item.get("song_id")
    return {
        "position": position,
        "source_line": item.get("line"),
        "source_raw": item.get("raw"),
        "song_id": song_id,
        "resolved": resolved,
        "status": status,
        "artist": item.get("artist"),
        "title": item.get("title"),
        "action": action,
        "reason": reason,
    }


def resolve_text_playlist_review(
    text: str,
    review_decisions: list[dict[str, Any]] | dict[int | str, dict[str, Any]] | None = None,
    limit: int = 100,
    min_confidence: float = 0.8,
) -> dict[str, Any]:
    """Resolve a text playlist after explicit row-level review decisions."""
    parsed = parse_text_playlist(text, limit=limit)
    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    summary = {
        "accepted_count": 0,
        "edited_count": 0,
        "replaced_count": 0,
        "skipped_count": 0,
        "unresolved_count": 0,
    }

    for candidate in parsed["candidates"]:
        decision = _review_decision_for_line(review_decisions, candidate["line"])
        explicit_action = (decision.get("action") or "").strip().lower()
        action = explicit_action or ("review_required" if candidate["needs_review"] else "accept")
        item = dict(candidate)
        item["song"] = None
        item["song_id"] = None
        item["action"] = action

        if action == "skip":
            item["status"] = "skipped"
            item["issues"] = list(item.get("issues") or []) + ["skipped_by_reviewer"]
            skipped.append(item)
            rows.append(item)
            summary["skipped_count"] += 1
            continue

        match = None
        if action == "replace":
            match = _song_for_review_replacement(decision)
            if not match:
                item["status"] = "needs_review"
                item["issues"] = list(item.get("issues") or []) + ["replacement_song_not_found"]
                unresolved.append(item)
                rows.append(item)
                continue
            item["title"] = match.title
            item["artist"] = match.artist
            summary["replaced_count"] += 1
        elif action == "edit":
            edited_title = (decision.get("title") or "").strip()
            edited_artist = (decision.get("artist") or "").strip()
            item["title"] = edited_title or None
            item["artist"] = edited_artist or None
            item["issues"] = []
            if not item["title"]:
                item["issues"].append("missing_title")
            if not item["artist"]:
                item["issues"].append("missing_artist")
            match = _catalog_match_for_candidate(item) if not item["issues"] else None
            summary["edited_count"] += 1
        elif action == "accept":
            if candidate["needs_review"] and not explicit_action:
                item["status"] = "needs_review"
                item["issues"] = list(item.get("issues") or []) + ["explicit_review_required"]
                unresolved.append(item)
                rows.append(item)
                continue
            match = _catalog_match_for_candidate(item)
            summary["accepted_count"] += 1
        else:
            item["status"] = "needs_review"
            item["issues"] = list(item.get("issues") or []) + ["review_required"]
            unresolved.append(item)
            rows.append(item)
            continue

        if match:
            item["song"] = _song_summary(match)
            item["song_id"] = match.id
            item["status"] = "resolved"
            resolved.append(item)
        else:
            item["status"] = "needs_review"
            if not item.get("issues"):
                item["issues"] = ["not_found_in_catalog"]
            unresolved.append(item)
        rows.append(item)

    summary["unresolved_count"] = len(unresolved)
    source_positions = [
        _reviewed_text_source_position(
            item,
            index + 1,
            resolved=True,
            status="resolved",
            action=item.get("action") or "accept",
        )
        for index, item in enumerate(resolved)
    ] + [
        _reviewed_text_source_position(
            item,
            None,
            resolved=False,
            status=item.get("status") or "needs_review",
            action=item.get("action") or "review_required",
            reason="skipped_by_reviewer" if item.get("status") == "skipped" else "not_resolved",
        )
        for item in skipped + unresolved
    ]

    return {
        "parsed": parsed,
        "resolved_count": len(resolved),
        "unresolved_count": len(unresolved),
        "skipped_count": len(skipped),
        "resolved": resolved,
        "unresolved": unresolved,
        "skipped": skipped,
        "rows": rows,
        "ready_for_round": bool(resolved) and not unresolved,
        "source_positions": source_positions,
        "summary": summary,
        "hints": [
            "Low-confidence rows require an explicit accept, edit, skip, or replacement decision.",
            "Skipped rows are reported and do not count toward the eight-song round.",
        ],
    }


def create_round_from_text_playlist(
    text: str,
    name: str | None = None,
    count: int = 8,
    min_confidence: float = 0.8,
    user_id: int | None = None,
    review_decisions: list[dict[str, Any]] | dict[int | str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a manual round from a parsed text playlist only when all rows resolve."""
    if review_decisions:
        resolved = resolve_text_playlist_review(
            text,
            review_decisions=review_decisions,
            limit=max(count * 2, 1),
            min_confidence=min_confidence,
        )
    else:
        resolved = resolve_text_playlist(text, limit=max(count, 1), min_confidence=min_confidence)
    if resolved["unresolved_count"]:
        raise AutomationError(
            "Text playlist has unresolved rows.",
            details={
                "created": False,
                "status": "needs_review",
                "resolution": resolved,
            },
        )
    song_ids = [item["song_id"] for item in resolved["resolved"]]
    if len(song_ids) != count:
        message = f"Text playlist resolved {len(song_ids)} songs; expected exactly {count}."
        raise AutomationError(
            message,
            details={
                "created": False,
                "status": "song_count_mismatch",
                "expected_song_count": count,
                "resolved_song_count": len(song_ids),
                "resolution": resolved,
            },
        )

    round_result = create_round(
        name=name,
        round_type="manual",
        count=count,
        song_ids=song_ids,
        user_id=user_id,
    )
    return {
        "created": True,
        "resolution": resolved,
        "round": round_result["round"],
        "resolved_positions": resolved.get("source_positions", []),
    }


def _recent_round_usage_for_song(
    song_id: int,
    window_start: datetime,
    user_id: int | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    query = Round.query.filter(Round.created_at >= window_start)
    if user_id is not None:
        query = query.filter(Round.user_id == user_id)
    rounds = (
        query.order_by(Round.created_at.desc(), Round.id.desc())
        .limit(200)
        .all()
    )
    matches = [
        {
            "id": round_obj.id,
            "name": round_obj.name,
            "created_at": _datetime_payload(round_obj.created_at),
            "quizmaster": _user_summary(round_obj.owner),
        }
        for round_obj in rounds
        if song_id in _round_song_ids(round_obj)
    ]
    return matches[:limit]


def _song_usage_warning(
    song: Song,
    window_start: datetime,
    user_id: int | None = None,
) -> dict[str, Any] | None:
    global_rounds = _recent_round_usage_for_song(song.id, window_start)
    same_quizmaster_rounds = (
        _recent_round_usage_for_song(song.id, window_start, user_id=user_id)
        if user_id is not None
        else []
    )
    if not song.last_used and not global_rounds:
        return None
    if song.last_used and song.last_used < window_start and not global_rounds:
        return None
    scope = "same_quizmaster" if same_quizmaster_rounds else "global"
    latest_round = (same_quizmaster_rounds or global_rounds or [None])[0]
    quizmaster = latest_round["quizmaster"] if latest_round else None
    quizmaster_label = (
        f" by {quizmaster['username']}" if quizmaster and quizmaster.get("username") else ""
    )
    used_on = (
        song.last_used.date().isoformat()
        if song.last_used
        else (latest_round or {}).get("created_at", "recently")[:10]
    )
    return {
        "song": _song_summary(song),
        "warning": (
            f"Heads up: {song.artist} - {song.title} was used{quizmaster_label} on "
            f"{used_on}."
        ),
        "last_used": _datetime_payload(song.last_used),
        "scope": scope,
        "same_quizmaster_repeat": bool(same_quizmaster_rounds),
        "global_repeat": bool(global_rounds),
        "recent_rounds": same_quizmaster_rounds or global_rounds,
    }


def recent_usage_summary(
    user_id: int | None = None,
    months: int = 3,
    song_ids: list[int] | None = None,
    limit: int = 50,
    repeat_cooldown_weeks: int | None = None,
) -> dict[str, Any]:
    """Summarize recent song and round usage for autonomous round planning."""
    if months < 1 or months > 24:
        raise AutomationError("months must be between 1 and 24.")
    if limit < 1 or limit > 200:
        raise AutomationError("limit must be between 1 and 200.")

    cooldown_weeks = repeat_cooldown_weeks if repeat_cooldown_weeks is not None else months * 4
    if cooldown_weeks < 1 or cooldown_weeks > 260:
        raise AutomationError("repeat_cooldown_weeks must be between 1 and 260.")

    window_start = datetime.utcnow() - timedelta(days=max(months * 31, cooldown_weeks * 7))
    rounds_query = Round.query.filter(Round.created_at >= window_start)
    same_quizmaster_round_count = 0
    if user_id is not None:
        same_quizmaster_round_count = rounds_query.filter(Round.user_id == user_id).count()
    rounds = rounds_query.order_by(Round.created_at.desc(), Round.id.desc()).limit(limit).all()

    songs_query = Song.query.filter(Song.last_used.isnot(None)).filter(Song.last_used >= window_start)
    songs = songs_query.order_by(Song.used_count.desc(), Song.last_used.desc()).limit(limit).all()

    selected_warnings = []
    if song_ids:
        selected = Song.query.filter(Song.id.in_(song_ids)).all()
        selected_warnings = [
            warning for song in selected
            if (warning := _song_usage_warning(song, window_start, user_id=user_id)) is not None
        ]

    user = _find_user(user_id) if user_id is not None else None
    return {
        "window_months": months,
        "window_start": _datetime_payload(window_start),
        "repeat_cooldown_weeks": cooldown_weeks,
        "user": None if user is None else {"id": user.id, "username": user.username, "email": user.email},
        "round_count": len(rounds),
        "same_quizmaster_round_count": same_quizmaster_round_count,
        "recent_rounds": [_round_summary(round_obj) for round_obj in rounds],
        "frequent_songs": [_song_summary(song) for song in songs],
        "selected_song_warnings": selected_warnings,
        "guidance": [
            "Avoid selected_song_warnings unless there is a strong thematic reason.",
            "Prefer lower used_count songs when quality and recognizability are comparable.",
        ],
    }


def round_analytics_summary(
    months: int = 6,
    limit: int = 20,
    repeat_threshold: int = 3,
) -> dict[str, Any]:
    """Return catalog and round analytics useful for planning and backlog decisions."""
    if months < 1 or months > 36:
        raise AutomationError("months must be between 1 and 36.")
    if limit < 1 or limit > 100:
        raise AutomationError("limit must be between 1 and 100.")
    if repeat_threshold < 1 or repeat_threshold > 50:
        raise AutomationError("repeat_threshold must be between 1 and 50.")

    window_start = datetime.utcnow() - timedelta(days=months * 31)
    recent_round_objs = (
        Round.query.filter(Round.created_at >= window_start)
        .order_by(Round.created_at.desc(), Round.id.desc())
        .all()
    )
    most_used = (
        Song.query.order_by(Song.used_count.desc(), Song.artist.asc(), Song.title.asc())
        .limit(limit)
        .all()
    )
    stale_candidates = (
        Song.query.filter((Song.used_count == 0) | (Song.used_count.is_(None)))
        .order_by(Song.artist.asc(), Song.title.asc())
        .limit(limit)
        .all()
    )
    missing_preview_count = Song.query.filter(
        Song.preview_url.is_(None),
        Song.spotify_preview_url.is_(None),
        Song.deezer_preview_url.is_(None),
        Song.apple_preview_url.is_(None),
        Song.youtube_preview_url.is_(None),
    ).count()

    all_songs = Song.query.order_by(Song.artist.asc(), Song.title.asc()).all()
    unknown_genre_count = 0
    genre_counts_by_key: dict[str, int] = {}
    genre_labels_by_key: dict[str, str] = {}
    artist_counts: dict[str, int] = {}
    decade_counts: dict[str, int] = {}
    for song in all_songs:
        genre_label = " ".join((song.genre or "").strip().split())
        if not genre_label or genre_label.casefold() == "unknown":
            unknown_genre_count += 1
        else:
            genre_key = genre_label.casefold()
            genre_labels_by_key.setdefault(genre_key, genre_label)
            genre_counts_by_key[genre_key] = genre_counts_by_key.get(genre_key, 0) + 1

        artist = " ".join((song.artist or "Unknown Artist").strip().split()) or "Unknown Artist"
        artist_counts[artist] = artist_counts.get(artist, 0) + (song.used_count or 0)
        if song.year:
            decade = f"{int(song.year) // 10 * 10}s"
        else:
            decade = "Unknown"
        decade_counts[decade] = decade_counts.get(decade, 0) + (song.used_count or 0)

    affected_rounds_by_song_id: dict[int, list[dict[str, Any]]] = {}
    theme_counts: dict[str, int] = {}
    for round_obj in recent_round_objs:
        theme = (
            " ".join((round_obj.round_criteria_used or "").strip().split())
            or " ".join((round_obj.round_type or "").strip().split())
            or "Unthemed"
        )
        theme_counts[theme] = theme_counts.get(theme, 0) + 1
        round_link = {
            "id": round_obj.id,
            "name": round_obj.name,
            "created_at": _datetime_payload(round_obj.created_at),
            "quizmaster": _user_summary(round_obj.owner),
        }
        for song_id in _round_song_ids(round_obj):
            affected_rounds_by_song_id.setdefault(song_id, []).append(round_link)

    genre_counts = {
        genre_labels_by_key[genre_key]: count
        for genre_key, count in sorted(
            genre_counts_by_key.items(),
            key=lambda item: (-item[1], genre_labels_by_key[item[0]].casefold()),
        )
    }

    def _song_fatigue_summary(song: Song) -> dict[str, Any]:
        summary = _song_summary(song)
        affected_rounds = affected_rounds_by_song_id.get(song.id, [])[:limit]
        summary.update({
            "affected_rounds": affected_rounds,
            "affected_round_count": len(affected_rounds_by_song_id.get(song.id, [])),
            "last_used_quizmaster": affected_rounds[0]["quizmaster"] if affected_rounds else None,
            "above_repeat_threshold": (song.used_count or 0) >= repeat_threshold,
        })
        return summary

    def _sorted_count_rows(values: dict[str, int], value_key: str) -> list[dict[str, Any]]:
        return [
            {value_key: key, "used_count": count, "above_repeat_threshold": count >= repeat_threshold}
            for key, count in sorted(values.items(), key=lambda item: (-item[1], item[0].casefold()))
            if count > 0
        ][:limit]

    most_used_songs = [_song_fatigue_summary(song) for song in most_used]
    fatigue_alerts = [
        song for song in most_used_songs
        if song["above_repeat_threshold"]
    ]

    return {
        "window_months": months,
        "window_start": _datetime_payload(window_start),
        "repeat_threshold": repeat_threshold,
        "song_count": Song.query.count(),
        "round_count": Round.query.count(),
        "recent_round_count": len(recent_round_objs),
        "missing_preview_count": missing_preview_count,
        "unknown_genre_count": unknown_genre_count,
        "genre_counts": genre_counts,
        "most_used_songs": most_used_songs,
        "most_used_artists": _sorted_count_rows(artist_counts, "artist"),
        "decade_counts": _sorted_count_rows(decade_counts, "decade"),
        "theme_counts": _sorted_count_rows(theme_counts, "theme"),
        "fatigue_alerts": fatigue_alerts[:limit],
        "unused_candidates": [_song_summary(song) for song in stale_candidates],
        "guidance": [
            "Prefer unused_candidates when they fit the theme and have usable previews.",
            "Treat missing_preview_count as replacement pressure before scheduling email delivery.",
            "Avoid fatigue_alerts unless the quizmaster explicitly accepts recent repetition.",
        ],
    }


def quizmaster_context(user_id: int, months: int = 3) -> dict[str, Any]:
    """Return personalization context for an agent planning a quiz round."""
    user = _find_user(user_id)
    preferences = _quizmaster_preferences_payload(user)
    return {
        "quizmaster": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "name": " ".join(part for part in (user.first_name, user.last_name) if part) or None,
        },
        "preferences": preferences,
        "recent_usage": recent_usage_summary(
            user_id=user.id,
            months=months,
            limit=25,
            repeat_cooldown_weeks=preferences["repeat_cooldown_weeks"],
        ),
        "external_catalog_signals": reviewed_seed_source_signals(limit=25),
    }


def _normalize_brief_text(value: str | None) -> str | None:
    if value is None:
        return None
    return " ".join(value.strip().split()) or None


def _preferences_text_list(value: str | None) -> list[str]:
    if not value:
        return []
    parsed: Any = None
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, list):
        items = parsed
    else:
        items = re.split(r"[\n,;]+", value)
    return [
        text
        for item in items
        if (text := " ".join(str(item).strip().split()))
    ]


def _quizmaster_preferences_payload(user: User) -> dict[str, Any]:
    preferences = user.preferences
    if preferences is None:
        return {
            "default_tts_service": "polly",
            "default_language": "de",
            "tone": "warm, concise, lightly humorous",
            "tts_voice": None,
            "email_recipient": user.email,
            "enable_intro": True,
            "theme": "light",
            "timezone": DEFAULT_USER_TIMEZONE,
            "preferred_genres": [],
            "preferred_decades": [],
            "banned_artists": [],
            "banned_songs": [],
            "repeat_cooldown_weeks": 12,
            "has_intro_mp3": bool(user.intro_mp3),
            "has_replay_mp3": bool(user.replay_mp3),
            "has_outro_mp3": bool(user.outro_mp3),
        }

    return {
        "default_tts_service": preferences.default_tts_service or "polly",
        "default_language": preferences.default_language or "de",
        "tone": preferences.tone or "warm, concise, lightly humorous",
        "tts_voice": preferences.tts_voice,
        "email_recipient": preferences.email_recipient or user.email,
        "enable_intro": preferences.enable_intro,
        "theme": preferences.theme or "light",
        "timezone": preferences.timezone or DEFAULT_USER_TIMEZONE,
        "preferred_genres": _preferences_text_list(preferences.preferred_genres),
        "preferred_decades": _preferences_text_list(preferences.preferred_decades),
        "banned_artists": _preferences_text_list(preferences.banned_artists),
        "banned_songs": _preferences_text_list(preferences.banned_songs),
        "repeat_cooldown_weeks": preferences.repeat_cooldown_weeks or 12,
        "has_intro_mp3": bool(user.intro_mp3),
        "has_replay_mp3": bool(user.replay_mp3),
        "has_outro_mp3": bool(user.outro_mp3),
    }


def _normalize_brief_list(value: Iterable[Any] | str | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    else:
        items = list(value)

    normalized = []
    for item in items:
        if item is None:
            continue
        text = " ".join(str(item).strip().split())
        if text:
            normalized.append(text)
    return normalized


def _normalize_optional_text(value: str | None) -> str | None:
    """Normalize optional free-text input.

    Args:
        value: Raw text value supplied by an MCP or service caller.

    Returns:
        Collapsed text with surrounding whitespace removed, or ``None`` when
        the input is empty.
    """
    if value is None:
        return None
    return " ".join(str(value).strip().split()) or None


def _normalize_replacement_constraints(value: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize replacement-suggestion constraints.

    Args:
        value: Optional structured constraint payload. The ``avoid`` field may
            be a string, a sequence of strings, or ``None``.

    Returns:
        A shallow copy of the constraints with ``avoid`` normalized to a list
        when provided.

    Raises:
        AutomationError: If the payload or the ``avoid`` field has an invalid
            shape for MCP callers.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AutomationError("constraints must be an object when provided.")

    normalized = dict(value)
    avoid = normalized.get("avoid")
    if avoid is not None:
        if isinstance(avoid, str):
            normalized["avoid"] = [avoid]
        elif isinstance(avoid, Mapping):
            raise AutomationError("constraints.avoid must be a string or list of strings.")
        elif isinstance(avoid, Sequence):
            normalized["avoid"] = [str(item) for item in avoid if str(item).strip()]
        else:
            raise AutomationError("constraints.avoid must be a string or list of strings.")
    elif "avoid" in normalized:
        normalized["avoid"] = []
    return normalized


def _round_planning_constraints(
    *,
    desired_song_count: int,
    language: str | None,
    audience: str | None,
    difficulty: str | None,
    mood: str | None,
    must_include: list[str],
    avoid: list[str],
) -> list[str]:
    """Build the constraint strings exposed in a round-planning brief.

    Args:
        desired_song_count: Required number of songs for the finished round.
        language: Optional language preference for copy and hints.
        audience: Optional audience context for style and difficulty.
        difficulty: Optional target difficulty.
        mood: Optional mood or tone for the round.
        must_include: Preferred anchor songs or artists.
        avoid: Explicit exclusions supplied by the caller.

    Returns:
        Ordered human-readable constraints for agent planning.
    """
    constraints = [
        f"Build exactly {desired_song_count} songs.",
        "Every selected song needs a playable preview before email delivery.",
        "Avoid songs that appear in selected_song_warnings or have high recent used_count.",
        "Prefer mainstream recognizability unless the theme explicitly asks for deeper cuts.",
    ]
    if language:
        constraints.append(f"Use {language} for round copy, hints, and review notes.")
    if audience:
        constraints.append(f"Fit song choices and humor to this audience: {audience}.")
    if difficulty:
        constraints.append(f"Target difficulty: {difficulty}.")
    if mood:
        constraints.append(f"Target mood: {mood}.")
    if must_include:
        constraints.append(
            "Try to include these anchors when they pass preview and duplicate checks: "
            + "; ".join(must_include)
            + "."
        )
    if avoid:
        constraints.append("Avoid these explicit exclusions: " + "; ".join(avoid) + ".")
    return constraints


def _round_planning_constraint_explanations(
    desired_song_count: int,
    must_include: list[str],
    avoid: list[str],
) -> list[dict[str, str]]:
    """Explain how agents should apply round-planning constraints.

    Args:
        desired_song_count: Required song count used by the primary constraint.
        must_include: Preferred anchor songs or artists.
        avoid: Explicit exclusions supplied by the caller.

    Returns:
        Structured selection and rejection guidance keyed by constraint type.
    """
    explanations = [
        {
            "key": "song_count",
            "constraint": f"Build exactly {desired_song_count} songs.",
            "selection_guidance": "Select and verify the full target count before creating assets.",
            "rejection_guidance": "Reject drafts with too few playable songs or unresolved placeholders.",
        },
        {
            "key": "preview_quality",
            "constraint": "Every selected song needs a playable preview before email delivery.",
            "selection_guidance": "Prefer songs with known preview URLs and inspect previews before scheduling.",
            "rejection_guidance": "Reject songs without previews unless a replacement can be found immediately.",
        },
        {
            "key": "recent_usage",
            "constraint": "Avoid songs that appear in selected_song_warnings or have high recent used_count.",
            "selection_guidance": "Use recent usage and quizmaster history to keep the round fresh.",
            "rejection_guidance": "Reject or justify recently used songs, especially for the same quizmaster.",
        },
    ]
    if must_include:
        explanations.append({
            "key": "must_include",
            "constraint": (
                "Try to include these anchors when they pass preview and duplicate checks: "
                + "; ".join(must_include)
                + "."
            ),
            "selection_guidance": "Treat must_include entries as preferred anchors for search and candidate ranking.",
            "rejection_guidance": "Explain any skipped must_include item with availability, preview, or duplicate-risk evidence.",
        })
    if avoid:
        explanations.append({
            "key": "avoid",
            "constraint": "Avoid these explicit exclusions: " + "; ".join(avoid) + ".",
            "selection_guidance": "Use avoid entries as negative filters before proposing candidates.",
            "rejection_guidance": "Reject candidates that match avoid entries unless the user explicitly overrides the brief.",
        })
    return explanations


def create_planned_quiz_round(
    quiz_date: str | datetime,
    quizmaster_id: int | None = None,
    theme: str | None = None,
    brief: str | None = None,
    due_at: str | datetime | None = None,
    source_playlist_url: str | None = None,
    status: str = "planned",
) -> dict[str, Any]:
    """Create a planned quiz entry before a concrete round exists."""
    quizmaster = _find_user(quizmaster_id) if quizmaster_id is not None else None
    plan = PlannedQuizRound(
        quiz_date=_parse_datetime_utc(quiz_date),
        quizmaster_id=quizmaster.id if quizmaster else None,
        theme=(theme or "").strip() or None,
        brief=(brief or "").strip() or None,
        source_playlist_url=(source_playlist_url or "").strip() or None,
        due_at=_parse_datetime_utc(due_at) if due_at else None,
        status=status,
    )
    db.session.add(plan)
    db.session.commit()
    return {"created": True, "plan": _planned_quiz_round_summary(plan)}


def list_planned_quiz_rounds(
    quizmaster_id: int | None = None,
    status: str | None = None,
    include_past: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """List planned quiz entries for production-board and MCP callers."""
    if limit < 1 or limit > 200:
        raise AutomationError("limit must be between 1 and 200.")

    query = PlannedQuizRound.query
    if quizmaster_id is not None:
        _find_user(quizmaster_id)
        query = query.filter_by(quizmaster_id=quizmaster_id)
    if status:
        status = status.strip().lower()
        if status not in {'planned', 'drafted', 'blocked', 'approved', 'scheduled', 'sent'}:
            raise AutomationError(f"Invalid planned quiz status: {status!r}.")
        query = query.filter_by(status=status)
    if not include_past:
        query = query.filter(PlannedQuizRound.quiz_date >= datetime.utcnow())

    plans = (
        query.order_by(PlannedQuizRound.quiz_date.asc(), PlannedQuizRound.id.asc())
        .limit(limit)
        .all()
    )
    summaries = [_planned_quiz_round_summary(plan) for plan in plans]
    return {
        "count": len(plans),
        "plans": summaries,
        "missing_deliverable_count": sum(1 for plan in summaries if plan["missing_deliverables"]),
        "due_warning_count": sum(1 for plan in summaries if plan["due_warning"]),
        "filters": {
            "quizmaster_id": quizmaster_id,
            "status": status,
            "include_past": include_past,
            "limit": limit,
        },
    }


def update_planned_quiz_round(
    plan_id: int,
    quiz_date: str | datetime | None = None,
    quizmaster_id: int | None = None,
    theme: str | None = None,
    brief: str | None = None,
    due_at: str | datetime | None = None,
    source_playlist_url: str | None = None,
    status: str | None = None,
    round_id: int | None = None,
    export_id: int | None = None,
) -> dict[str, Any]:
    """Update a planned quiz entry and optionally link generated artifacts."""
    plan = db.session.get(PlannedQuizRound, plan_id)
    if not plan:
        raise AutomationError(f"Planned quiz round {plan_id} was not found.")

    if quiz_date is not None:
        plan.quiz_date = _parse_datetime_utc(quiz_date)
    if quizmaster_id is not None:
        plan.quizmaster_id = _find_user(quizmaster_id).id
    if theme is not None:
        plan.theme = theme.strip() or None
    if brief is not None:
        plan.brief = brief.strip() or None
    if due_at is not None:
        plan.due_at = _parse_datetime_utc(due_at) if due_at else None
    if source_playlist_url is not None:
        plan.source_playlist_url = source_playlist_url.strip() or None
    if status is not None:
        plan.status = status.strip().lower()
    if round_id is not None:
        if not db.session.get(Round, round_id):
            raise AutomationError(f"Round {round_id} was not found.")
        plan.round_id = round_id
    if export_id is not None:
        if not db.session.get(RoundExport, export_id):
            raise AutomationError(f"RoundExport {export_id} was not found.")
        plan.export_id = export_id
    plan.updated_at = datetime.utcnow()
    db.session.commit()
    return {"updated": True, "plan": _planned_quiz_round_summary(plan)}


def link_planned_quiz_round(
    plan_id: int,
    round_id: int | None = None,
    export_id: int | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Link a planned quiz entry to a generated round and/or scheduled export."""
    if round_id is None and export_id is None and status is None:
        raise AutomationError("Provide round_id, export_id, or status to update the plan.")
    return update_planned_quiz_round(
        plan_id,
        round_id=round_id,
        export_id=export_id,
        status=status,
    )


def round_planning_brief(
    user_id: int,
    quiz_date: str | datetime | None = None,
    theme: str | None = None,
    language: str | None = None,
    audience: str | None = None,
    difficulty: str | None = None,
    mood: str | None = None,
    must_include: Iterable[Any] | str | None = None,
    avoid: Iterable[Any] | str | None = None,
    notes: str | None = None,
    desired_song_count: int = 8,
    months: int = 3,
) -> dict[str, Any]:
    """Build an agent-readable planning packet for a robust themed round.

    The returned payload is designed for MCP clients: it separates user-facing
    brief fields from operational context, recent-usage signals, constraints,
    and guidance an agent should use before creating or sending assets.

    Args:
        user_id: Quizmaster user ID used for personalization and recent usage.
        quiz_date: Optional quiz date for seasonal and scheduling context.
        theme: Optional round theme.
        language: Optional language preference for copy and hints.
        audience: Optional audience context for tone and song familiarity.
        difficulty: Optional target difficulty.
        mood: Optional desired mood or style.
        must_include: Optional anchor songs, artists, genres, or ideas.
        avoid: Optional exclusions for songs, artists, genres, eras, or moods.
        notes: Optional free-text planning notes from the quizmaster.
        desired_song_count: Required number of playable songs.
        months: Recent-usage lookback window in months.

    Returns:
        A nested planning payload containing the normalized brief,
        round-planning context, constraints, constraint explanations, recent
        usage data, and an agent prompt.
    """
    if desired_song_count < 1 or desired_song_count > 25:
        raise AutomationError("desired_song_count must be between 1 and 25.")

    parsed_date = _parse_datetime_utc(quiz_date) if quiz_date else None
    context = quizmaster_context(user_id=user_id, months=months)
    profile = context["preferences"]
    normalized_theme = _normalize_brief_text(theme)
    normalized_language = _normalize_brief_text(language) or profile["default_language"]
    normalized_audience = _normalize_brief_text(audience)
    normalized_difficulty = _normalize_brief_text(difficulty)
    normalized_mood = _normalize_brief_text(mood) or profile["tone"]
    normalized_notes = _normalize_brief_text(notes)
    normalized_must_include = _normalize_brief_list(must_include)
    normalized_avoid = _normalize_brief_list(avoid)
    banned_items = [
        *(f"artist: {artist}" for artist in profile["banned_artists"]),
        *(f"song: {song}" for song in profile["banned_songs"]),
    ]
    normalized_avoid = [*normalized_avoid, *banned_items]
    date_notes = []
    if parsed_date:
        weekday = parsed_date.strftime("%A")
        date_notes.append(f"Quiz date is {parsed_date.date().isoformat()} ({weekday}).")
        if parsed_date.month == 12:
            date_notes.append("Seasonal angle available: year-end, winter, holidays.")
        elif parsed_date.month in {6, 7, 8}:
            date_notes.append("Seasonal angle available: summer, festivals, travel.")

    constraints = _round_planning_constraints(
        desired_song_count=desired_song_count,
        language=normalized_language,
        audience=normalized_audience,
        difficulty=normalized_difficulty,
        mood=normalized_mood,
        must_include=normalized_must_include,
        avoid=normalized_avoid,
    )

    brief = {
        "theme": normalized_theme,
        "quiz_date": _datetime_payload(parsed_date),
        "language": normalized_language,
        "audience": normalized_audience,
        "difficulty": normalized_difficulty,
        "mood": normalized_mood,
        "quizmaster": context["quizmaster"],
        "user_id": user_id,
        "profile_preferences": {
            "preferred_genres": profile["preferred_genres"],
            "preferred_decades": profile["preferred_decades"],
            "repeat_cooldown_weeks": profile["repeat_cooldown_weeks"],
            "tts": {
                "provider": profile["default_tts_service"],
                "voice": profile["tts_voice"],
            },
        },
        "desired_song_count": desired_song_count,
        "must_include": normalized_must_include,
        "avoid": normalized_avoid,
        "notes": normalized_notes,
    }
    constraint_explanations = _round_planning_constraint_explanations(
        desired_song_count,
        must_include=normalized_must_include,
        avoid=normalized_avoid,
    )
    planning_notes = [
        f"Build exactly {desired_song_count} playable songs before generating or sending assets.",
        "Use recent usage warnings as rejection reasons or call them out explicitly when overriding.",
        "Check preview availability early; missing previews should become replacement requests.",
    ]
    if normalized_theme:
        planning_notes.append(f"Keep the round anchored on theme: {normalized_theme}.")
    if normalized_must_include:
        planning_notes.append("Treat must_include entries as preferred anchors, not as permission to bypass quality gates.")
    if normalized_avoid:
        planning_notes.append("Apply avoid entries before ranking candidates.")
    if profile["preferred_genres"]:
        planning_notes.append("Prefer these genres when they fit the brief: " + "; ".join(profile["preferred_genres"]) + ".")
    if profile["preferred_decades"]:
        planning_notes.append("Prefer these decades when they fit the brief: " + "; ".join(profile["preferred_decades"]) + ".")
    if normalized_notes:
        planning_notes.append(f"User notes: {normalized_notes}")

    round_planning_context = {
        "brief": brief,
        "date_notes": date_notes,
        "constraints": constraints,
        "constraint_explanations": constraint_explanations,
        "planning_notes": planning_notes,
        "quizmaster_context": context,
        "recent_usage": context["recent_usage"],
    }
    return {
        "brief": brief,
        "round_planning_context": round_planning_context,
        "theme": normalized_theme,
        "quiz_date": _datetime_payload(parsed_date),
        "date_notes": date_notes,
        "desired_song_count": desired_song_count,
        "constraints": constraints,
        "constraint_explanations": constraint_explanations,
        "planning_notes": planning_notes,
        "quizmaster_context": context,
        "agent_prompt": (
            "Use this brief to propose a complete music round. Explain any repeated "
            "song risk and return replacement ideas for weak preview candidates."
        ),
    }


def draft_round_audio_scripts(
    round_id: int | None = None,
    user_id: int | None = None,
    quiz_date: str | datetime | None = None,
    theme: str | None = None,
    tone: str | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Draft intro, replay, and outro text for later TTS generation."""
    round_obj = db.session.get(Round, round_id) if round_id is not None else None
    if round_id is not None and not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")

    user = _find_user(user_id) if user_id is not None else None
    preferences = _quizmaster_preferences_payload(user) if user else None
    resolved_tone = tone or (preferences or {}).get("tone") or "warm, concise, lightly humorous"
    resolved_language = (preferences or {}).get("default_language") or "de"
    parsed_date = _parse_datetime_utc(quiz_date) if quiz_date else None
    songs = _ordered_round_songs(round_obj) if round_obj else []
    theme_label = theme or (round_obj.name if round_obj and round_obj.name else "music round")
    artist_names = ", ".join(song.artist for song in songs[:3])
    date_phrase = f" on {parsed_date.date().isoformat()}" if parsed_date else ""
    quizmaster_phrase = f" for {user.username}" if user else ""
    song_hint = f" Expect artists like {artist_names}." if artist_names else ""

    scripts = {
        "intro": (
            f"Welcome to the {theme_label}{date_phrase}{quizmaster_phrase}. "
            f"Eight songs, twice through, and no mercy for confident wrong answers. "
            f"Keep it {resolved_tone}.{song_hint}"
        ),
        "replay": (
            "Here comes the second listen. Trust your first instinct, unless your "
            "first instinct was loudly explaining the wrong decade."
        ),
        "outro": (
            "That is the music round. Lock in artist and title, compare notes quietly, "
            "and prepare to defend every spelling choice."
        ),
    }
    result = {
        "round_id": round_id,
        "round_name": round_obj.name if round_obj else None,
        "user_id": user.id if user else None,
        "quiz_date": _datetime_payload(parsed_date),
        "theme": theme_label,
        "tone": resolved_tone,
        "language": resolved_language,
        "tts": {
            "provider": (preferences or {}).get("default_tts_service") or "polly",
            "voice": (preferences or {}).get("tts_voice"),
        },
        "scripts": scripts,
        "next_step": "Review the text, then call generate_tts_snippet for intro, replay, and outro.",
    }
    if persist:
        if round_id is None:
            raise AutomationError("round_id is required when persist is true.")
        saved = save_round_audio_scripts(
            round_id=round_id,
            user_id=user.id if user else None,
            scripts=scripts,
            quiz_date=parsed_date,
            theme=theme_label,
            tone=resolved_tone,
        )
        result["script_records"] = saved["scripts"]
        result["next_step"] = (
            "Review the saved script records, approve the preferred text, then "
            "call generate_tts_from_script for intro, replay, and outro."
        )
    return result


def _audio_script_summary(script: RoundAudioScript) -> dict[str, Any]:
    return {
        "id": script.id,
        "round_id": script.round_id,
        "user_id": script.user_id,
        "script_type": script.script_type,
        "text": script.text,
        "status": script.status,
        "tone": script.tone,
        "theme": script.theme,
        "cue_position": script.cue_position,
        "quiz_date": _datetime_payload(script.quiz_date),
        "selected": bool(script.selected),
        "generated_mp3_path": script.generated_mp3_path,
        "created_at": _datetime_payload(script.created_at),
        "updated_at": _datetime_payload(script.updated_at),
    }


def _mark_round_mp3_stale(round_obj: Round | None) -> None:
    """Force the next MP3 render to include changed round audio scripts."""
    if not round_obj:
        return
    round_obj.mp3_generated = False
    round_obj.last_generated_at = None


def _validate_script_type(script_type: str) -> str:
    normalized = (script_type or "").strip().lower()
    if normalized not in {"intro", "replay", "outro", "track_hint"}:
        raise AutomationError("script_type must be intro, replay, outro, or track_hint.")
    return normalized


def _validate_script_status(status: str) -> str:
    normalized = (status or "").strip().lower()
    if normalized not in {"draft", "reviewed", "approved", "rejected", "used"}:
        raise AutomationError("status must be draft, reviewed, approved, rejected, or used.")
    return normalized


def save_round_audio_scripts(
    round_id: int,
    scripts: dict[str, str],
    user_id: int | None = None,
    quiz_date: str | datetime | None = None,
    theme: str | None = None,
    tone: str | None = None,
    status: str = "draft",
) -> dict[str, Any]:
    """Persist reviewable intro/replay/outro text before assigning TTS audio."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    if not scripts:
        raise AutomationError("scripts must include at least one script text.")
    user = _find_user(user_id) if user_id is not None else round_obj.owner
    normalized_status = _validate_script_status(status)
    parsed_date = _parse_datetime_utc(quiz_date) if quiz_date else None

    created_scripts = []
    for raw_type, text in scripts.items():
        script_type = _validate_script_type(raw_type)
        if not text or not text.strip():
            raise AutomationError(f"{script_type} script text must not be empty.")
        script = RoundAudioScript(
            round_id=round_obj.id,
            user_id=user.id if user else None,
            script_type=script_type,
            text=text.strip(),
            status=normalized_status,
            tone=tone,
            theme=theme,
            quiz_date=parsed_date,
        )
        db.session.add(script)
        created_scripts.append(script)
    _mark_round_mp3_stale(round_obj)
    db.session.commit()
    return {
        "created": len(created_scripts),
        "round": _round_summary(round_obj),
        "scripts": [_audio_script_summary(script) for script in created_scripts],
    }


def _hint_text_for_song(song: Song, position: int, tone: str) -> str:
    clues: list[str] = [f"Hint for song {position}."]
    if song.year:
        clues.append(f"It comes from {song.year}.")
    if song.genre:
        clues.append(f"Think {song.genre}.")
    if song.popularity:
        clues.append("This one has serious mainstream mileage.")
    if not song.year and not song.genre:
        clues.append("Listen for the era, then lock artist and title.")
    if "funny" in tone.lower() or "humor" in tone.lower() or "humorous" in tone.lower():
        clues.append("Confidence is welcome; overconfidence is traditional.")
    return " ".join(clues)


def draft_round_track_hints(
    round_id: int,
    user_id: int | None = None,
    tone: str = "concise, playful, no title or artist spoilers",
    persist: bool = False,
) -> dict[str, Any]:
    """Draft per-track hint text that can be played before snippets."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    user = _find_user(user_id) if user_id is not None else round_obj.owner
    songs = _ordered_round_songs(round_obj)
    hints = [
        {
            "position": index,
            "song_id": song.id,
            "text": _hint_text_for_song(song, index, tone),
        }
        for index, song in enumerate(songs, start=1)
    ]
    result: dict[str, Any] = {
        "round": _round_summary(round_obj),
        "user_id": user.id if user else None,
        "tone": tone,
        "hints": hints,
        "next_step": "Review hints, then call save_round_track_hints and generate_tts_from_script.",
    }
    if persist:
        saved = save_round_track_hints(
            round_id=round_id,
            hints=hints,
            user_id=user.id if user else None,
            tone=tone,
            status="draft",
        )
        result["script_records"] = saved["scripts"]
        result["next_step"] = "Approve selected hint scripts, then call generate_tts_from_script for each hint."
    return result


def save_round_track_hints(
    round_id: int,
    hints: list[dict[str, Any]],
    user_id: int | None = None,
    tone: str | None = None,
    status: str = "draft",
) -> dict[str, Any]:
    """Persist reviewable per-track hint scripts."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    if not hints:
        raise AutomationError("hints must include at least one track hint.")
    song_count = len(round_obj.song_id_list)
    user = _find_user(user_id) if user_id is not None else round_obj.owner
    normalized_status = _validate_script_status(status)

    created_scripts = []
    for hint in hints:
        try:
            position = int(hint.get("position"))
        except (TypeError, ValueError):
            raise AutomationError("Each hint needs a numeric position.")
        if position < 1 or position > song_count:
            raise AutomationError(f"Hint position {position} is outside this round's song range.")
        text = (hint.get("text") or "").strip()
        if not text:
            raise AutomationError(f"Hint position {position} text must not be empty.")
        script = RoundAudioScript(
            round_id=round_obj.id,
            user_id=user.id if user else None,
            script_type="track_hint",
            text=text,
            status=normalized_status,
            tone=tone,
            cue_position=position,
        )
        db.session.add(script)
        created_scripts.append(script)
    _mark_round_mp3_stale(round_obj)
    db.session.commit()
    return {
        "created": len(created_scripts),
        "round": _round_summary(round_obj),
        "scripts": [_audio_script_summary(script) for script in created_scripts],
    }


def list_round_audio_scripts(
    round_id: int | None = None,
    user_id: int | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List stored round-audio scripts for review workflows."""
    if limit < 1 or limit > 200:
        raise AutomationError("limit must be between 1 and 200.")
    query = RoundAudioScript.query
    if round_id is not None:
        query = query.filter_by(round_id=round_id)
    if user_id is not None:
        query = query.filter_by(user_id=user_id)
    if status is not None:
        query = query.filter_by(status=_validate_script_status(status))
    scripts = (
        query.order_by(
            RoundAudioScript.created_at.desc(),
            RoundAudioScript.id.desc(),
        )
        .limit(limit)
        .all()
    )
    return {
        "count": len(scripts),
        "scripts": [_audio_script_summary(script) for script in scripts],
    }


def update_round_audio_script(
    script_id: int,
    text: str | None = None,
    status: str | None = None,
    selected: bool | None = None,
) -> dict[str, Any]:
    """Edit or review one stored round-audio script."""
    script = db.session.get(RoundAudioScript, script_id)
    if not script:
        raise AutomationError(f"RoundAudioScript {script_id} was not found.")
    if text is not None:
        if not text.strip():
            raise AutomationError("text must not be empty.")
        script.text = text.strip()
    if status is not None:
        script.status = _validate_script_status(status)
    if selected is not None:
        script.selected = bool(selected)
    script.updated_at = datetime.utcnow()
    _mark_round_mp3_stale(script.round)
    db.session.commit()
    return {"script": _audio_script_summary(script)}


def _script_audio_fingerprint(
    script: RoundAudioScript,
    service: str,
    voice: str | None,
    model: str | None,
    stability: float | None,
    similarity: float | None,
) -> str:
    """Short hash of everything that changes the generated audio."""
    payload = json.dumps(
        [script.text, service, voice, model, stability, similarity],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def generate_tts_from_script(
    script_id: int,
    service: str = "openai",
    voice: str | None = None,
    model: str | None = None,
    stability: float | None = None,
    similarity: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate round-specific audio from an approved stored script.

    Intro, replay and outro audio is stored per round and only used for that
    round's MP3, so the user's global intro/replay/outro stays untouched.

    The file name holds a hash of the text and voice settings, and the file
    is kept in the durable artifact store. Asking again for the same text and
    voice reuses the stored audio instead of spending TTS credits, unless
    ``force`` is set.
    """
    script = db.session.get(RoundAudioScript, script_id)
    if not script:
        raise AutomationError(f"RoundAudioScript {script_id} was not found.")
    if script.status not in {"approved", "reviewed", "used"}:
        raise AutomationError("Script must be reviewed or approved before TTS generation.")
    user_id = script.user_id or (script.round.user_id if script.round else None)
    if user_id is None:
        raise AutomationError("Script has no user or round owner for audio assignment.")

    user = _find_user(user_id)
    fingerprint = _script_audio_fingerprint(script, service, voice, model, stability, similarity)
    if script.script_type == "track_hint":
        mp3_type = f"round_{script.round_id}_hint_{script.cue_position or script.id}_{fingerprint}"
    else:
        mp3_type = f"round_{script.round_id}_{script.script_type}_{fingerprint}"

    stored_path = os.path.join("custommp3", secure_filename(user.username), f"{mp3_type}.mp3")
    reused = not force and restore_data_audio(stored_path) is not None
    if reused:
        path = stored_path
    else:
        path = generate_tts_mp3(
            text=script.text,
            username=user.username,
            mp3_type=mp3_type,
            service=service,
            voice=voice,
            model=model,
            stability=stability,
            similarity=similarity,
        )
        if not path:
            raise AutomationError("TTS generation failed.")
    generated = {
        "user_id": user.id,
        "mp3_type": script.script_type,
        "path": path,
        "reused": reused,
    }
    if script.script_type != "track_hint":
        # Only one intro/replay/outro per round is played.
        RoundAudioScript.query.filter(
            RoundAudioScript.round_id == script.round_id,
            RoundAudioScript.script_type == script.script_type,
            RoundAudioScript.id != script.id,
        ).update({"selected": False}, synchronize_session=False)
    script.generated_mp3_path = generated["path"]
    script.selected = True
    script.status = "used"
    script.updated_at = datetime.utcnow()
    _mark_round_mp3_stale(script.round)
    db.session.commit()
    return {"script": _audio_script_summary(script), "generated": generated}


def _timezone_or_default(timezone_name: str | None) -> ZoneInfo:
    name = (timezone_name or DEFAULT_USER_TIMEZONE).strip() or DEFAULT_USER_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_USER_TIMEZONE)


def _user_timezone_name(user: User | None) -> str:
    if user is None or user.preferences is None:
        return DEFAULT_USER_TIMEZONE
    return user.preferences.timezone or DEFAULT_USER_TIMEZONE


def _parse_datetime_utc(
    value: str | datetime,
    default_timezone: str | None = None,
) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        normalized = value.strip()
        if normalized.endswith("Z"):
            normalized = f"{normalized[:-1]}+00:00"
        parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    if default_timezone is None:
        return parsed
    local_timezone = _timezone_or_default(default_timezone)
    return (
        parsed.replace(tzinfo=local_timezone)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def _datetime_payload(value: datetime | None) -> str | None:
    return None if value is None else f"{value.isoformat()}Z"


def _round_export_summary(export: RoundExport) -> dict[str, Any]:
    return {
        "id": export.id,
        "round_id": export.round_id,
        "round_name": export.round.name if export.round else None,
        "user_id": export.user_id,
        "export_type": export.export_type,
        "destination": export.destination,
        "status": export.status,
        "scheduled_for": _datetime_payload(export.scheduled_for),
        "processed_at": _datetime_payload(export.processed_at),
        "timestamp": _datetime_payload(export.timestamp),
        "subject": export.subject,
        "body_text": export.body_text,
        "error_message": export.error_message,
    }


def _plan_missing_deliverables(plan: PlannedQuizRound) -> list[str]:
    missing = []
    if not plan.round_id or not plan.round:
        missing.append("round")

    if not plan.export_id:
        missing.append("scheduled_email")
    elif not plan.export or plan.export.status not in {"scheduled", "success"}:
        missing.append("scheduled_email")
    return missing


def _planned_quiz_deliverable_status(plan: PlannedQuizRound) -> dict[str, Any]:
    now = datetime.utcnow()
    due_at = plan.due_at or plan.quiz_date
    missing = _plan_missing_deliverables(plan)
    due_warning = bool(missing and due_at and due_at <= now + timedelta(days=2))
    return {
        "complete": not missing,
        "missing": missing,
        "needs_round": "round" in missing,
        "needs_scheduled_email": "scheduled_email" in missing,
        "due_at": _datetime_payload(due_at),
        "due_warning": due_warning,
        "blocked_close_to_due": plan.status == "blocked" and due_warning,
    }


def planned_quiz_deliverable_status(plan: PlannedQuizRound) -> dict[str, Any]:
    """Return missing deliverables and deadline warnings for a planned quiz round."""
    return _planned_quiz_deliverable_status(plan)


def _scheduled_email_error_message(exc: Exception) -> str:
    """Return a persisted, credential-safe scheduled email failure summary."""
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        report = details.get("report")
        if isinstance(report, dict) and report.get("headline"):
            return str(report["headline"])
        quality = details.get("quality")
        if isinstance(quality, dict):
            quality_report = quality.get("report")
            if isinstance(quality_report, dict) and quality_report.get("headline"):
                return str(quality_report["headline"])
            if quality.get("status"):
                return f"Round quality gate failed: {quality['status']}."
        if details.get("status"):
            return f"Scheduled round email failed: {details['status']}."
    return AUTOMATION_SCHEDULED_EMAIL_ERROR


def schedule_round_email(
    round_id: int,
    scheduled_for: str | datetime,
    recipient: str | None = None,
    user_id: int | None = None,
    subject: str | None = None,
    body_text: str | None = None,
    replace_existing: bool = False,
    admin_override_user_id: int | None = None,
    review_override_reason: str | None = None,
) -> dict[str, Any]:
    """Generate, inspect, and schedule a robust round email for a future worker run."""
    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    if admin_override_user_id is not None or (review_override_reason or "").strip():
        raise AutomationError(
            "Scheduled delivery does not support review overrides; approve the round before scheduling.",
            details={
                "scheduled": False,
                "status": "scheduled_review_override_forbidden",
                "round_id": round_id,
                "hints": [
                    "Set the round review status to approved before scheduling.",
                    "Use immediate send for explicit admin override workflows.",
                ],
            },
        )

    user = _find_user(user_id)
    target = recipient or user.email
    if not target:
        raise AutomationError("No recipient was provided and the selected user has no email.")

    schedule_timezone = _user_timezone_name(user)
    scheduled_at = _parse_datetime_utc(
        scheduled_for,
        default_timezone=schedule_timezone,
    )
    if scheduled_at <= datetime.utcnow():
        raise AutomationError(
            "Scheduled delivery time must be in the future.",
            details={
                "scheduled": False,
                "status": "schedule_in_past",
                "recipient": target,
                "scheduled_for": _datetime_payload(scheduled_at),
                "timezone": schedule_timezone,
                "hints": ["Choose a future delivery time before scheduling the round email."],
            },
        )
    email_health = email_service_health(required=True)
    if not email_health["ok"]:
        message = "Email configuration is not ready for scheduled delivery."
        raise AutomationError(
            message,
            details={
                "scheduled": False,
                "status": "email_unhealthy",
                "recipient": target,
                "scheduled_for": _datetime_payload(scheduled_at),
                "timezone": schedule_timezone,
                "service_health": {"email": email_health},
                "hints": [issue["message"] for issue in email_health["issues"]],
            },
        )

    review_gate = _require_round_delivery_review(round_obj)
    assets = generate_round_assets(round_id, user_id=user.id)
    quality = inspect_round_package(round_id, user_id=user.id)
    if not quality["ok"]:
        report = quality.get("report") or _round_repair_report(quality)
        _mark_round_blocked(round_obj, report.get("headline") if isinstance(report, dict) else None)
        db.session.flush()
        send_round_blocked_notification(user=user, round_id=round_id, quality=quality)
        db.session.commit()
        message = "Round quality gate failed: " + "; ".join(quality["hints"])
        raise AutomationError(
            message,
            details={
                "scheduled": False,
                "status": quality["status"],
                "recipient": target,
                "scheduled_for": _datetime_payload(scheduled_at),
                "timezone": schedule_timezone,
                "assets": assets,
                "quality": quality,
                "report": report,
            },
        )

    replaced_exports = []
    if replace_existing:
        existing_exports = (
            RoundExport.query.filter_by(
                round_id=round_id,
                user_id=user.id,
                export_type="email",
                status="scheduled",
            )
            .filter(RoundExport.scheduled_for.isnot(None))
            .all()
        )
        for existing in existing_exports:
            existing.status = "superseded"
            existing.processed_at = datetime.utcnow()
            existing.error_message = "Replaced by a newer scheduled delivery."
            replaced_exports.append(_round_export_summary(existing))

    export = RoundExport(
        round_id=round_id,
        user_id=user.id,
        export_type="email",
        destination=target,
        include_mp3s=True,
        status="scheduled",
        scheduled_for=scheduled_at,
        subject=subject,
        body_text=body_text,
    )
    db.session.add(export)
    db.session.commit()
    return {
        "scheduled": True,
        "export": _round_export_summary(export),
        "timezone": schedule_timezone,
        "replaced_exports": replaced_exports,
        "assets": assets,
        "quality": quality,
        "review_gate": review_gate,
    }


def list_scheduled_round_emails(
    user_id: int | None = None,
    include_processed: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """List scheduled round email exports."""
    if limit < 1 or limit > 200:
        raise AutomationError("limit must be between 1 and 200.")

    query = RoundExport.query.filter_by(export_type="email").filter(
        RoundExport.scheduled_for.isnot(None)
    )
    if user_id is not None:
        query = query.filter_by(user_id=user_id)
    if not include_processed:
        query = query.filter_by(status="scheduled")
    exports = (
        query.order_by(RoundExport.scheduled_for.asc(), RoundExport.id.asc())
        .limit(limit)
        .all()
    )
    return {
        "count": len(exports),
        "scheduled_exports": [_round_export_summary(item) for item in exports],
    }


def cancel_scheduled_round_email(
    export_id: int,
    user_id: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Cancel a pending scheduled round email before the scheduler sends it."""
    export = db.session.get(RoundExport, export_id)
    if not export:
        raise AutomationError(f"RoundExport {export_id} was not found.")
    if export.export_type != "email" or export.scheduled_for is None:
        raise AutomationError(f"RoundExport {export_id} is not a scheduled email export.")
    if user_id is not None and export.user_id != user_id:
        raise AutomationError(f"RoundExport {export_id} is not owned by user {user_id}.")
    if export.status != "scheduled":
        raise AutomationError(f"RoundExport {export_id} is already {export.status}.")

    export.status = "cancelled"
    export.processed_at = datetime.utcnow()
    export.error_message = reason or "Cancelled before scheduled delivery."
    db.session.commit()
    return {"cancelled": True, "export": _round_export_summary(export)}


def process_due_scheduled_round_emails(
    now: str | datetime | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Send scheduled round emails that are due and still pending."""
    if limit < 1 or limit > 100:
        raise AutomationError("limit must be between 1 and 100.")

    now_utc = _parse_datetime_utc(now) if now is not None else datetime.utcnow()
    due_exports = (
        RoundExport.query.filter_by(export_type="email", status="scheduled")
        .filter(RoundExport.scheduled_for.isnot(None))
        .filter(RoundExport.scheduled_for <= now_utc)
        .order_by(RoundExport.scheduled_for.asc(), RoundExport.id.asc())
        .limit(limit)
        .all()
    )

    results = []
    for export in due_exports:
        export.status = "processing"
        db.session.commit()
        try:
            delivery = email_round(
                export.round_id,
                recipient=export.destination,
                user_id=export.user_id,
                subject=export.subject,
                body_text=export.body_text,
                record_export=False,
            )
            export.status = "success"
            export.processed_at = datetime.utcnow()
            export.error_message = delivery.get("message")
            db.session.commit()
            results.append({"export": _round_export_summary(export), "delivery": delivery})
        except Exception as exc:
            export.status = "failed"
            export.processed_at = datetime.utcnow()
            safe_error_message = _scheduled_email_error_message(exc)
            current_app.logger.error(
                "Scheduled round email export %s failed: %s",
                export.id,
                exc,
                exc_info=True,
            )
            export.error_message = safe_error_message
            db.session.commit()
            details = getattr(exc, "details", None)
            results.append(
                {
                    "export": _round_export_summary(export),
                    "error": safe_error_message,
                    "details": details,
                }
            )

    return {
        "processed_count": len(results),
        "now": _datetime_payload(now_utc),
        "results": results,
    }


def _round_download_url(endpoint, round_id):
    """Absolute download link for a round artifact, or ``None`` when unknown.

    Used when an attachment is too large for email. Outside a request (cron
    jobs) the link needs ``PUBLIC_BASE_URL``.
    """
    try:
        if has_request_context():
            return url_for(f"rounds.{endpoint}", round_id=round_id, _external=True)
        base = (current_app.config.get("PUBLIC_BASE_URL") or "").rstrip("/")
        if base:
            kind = "mp3" if endpoint == "download_mp3" else "pdf"
            return f"{base}/rounds/download/{kind}/round_{round_id}"
    except Exception:
        current_app.logger.warning("Could not build download link for round %s", round_id, exc_info=True)
    return None


def email_round(
    round_id: int,
    recipient: str | None = None,
    user_id: int | None = None,
    subject: str | None = None,
    body_text: str | None = None,
    record_export: bool = True,
    admin_override_user_id: int | None = None,
    review_override_reason: str | None = None,
) -> dict[str, Any]:
    """Generate assets and send a round as an email attachment bundle."""
    user = _find_user(user_id)
    target = recipient or user.email
    if not target:
        raise AutomationError("No recipient was provided and the selected user has no email.")

    round_obj = db.session.get(Round, round_id)
    if not round_obj:
        raise AutomationError(f"Round {round_id} was not found.")
    review_gate = _require_round_delivery_review(
        round_obj,
        admin_override_user_id=admin_override_user_id,
        override_reason=review_override_reason,
    )
    assets = generate_round_assets(round_id, user_id=user.id)
    quality = inspect_round_package(round_id, user_id=user.id)
    if not quality["ok"]:
        report = quality.get("report") or _round_repair_report(quality)
        _mark_round_blocked(round_obj, report.get("headline") if isinstance(report, dict) else None)
        db.session.flush()
        send_round_blocked_notification(user=user, round_id=round_id, quality=quality)
        message = "Round quality gate failed: " + "; ".join(quality["hints"])
        if record_export:
            db.session.add(
                RoundExport(
                    round_id=round_id,
                    user_id=user.id,
                    export_type="email",
                    destination=target,
                    include_mp3s=True,
                    status="failed",
                    error_message=message,
                    subject=subject,
                    body_text=body_text,
                )
            )
            db.session.commit()
        raise AutomationError(
            message,
            details={
                "success": False,
                "status": quality["status"],
                "recipient": target,
                "assets": assets,
                "quality": quality,
                "report": report,
            },
        )

    title = round_obj.name if round_obj and round_obj.name else f"Quizzical Beats Round {round_id}"
    email_subject = subject or title
    email_body = body_text or "Attached are the MP3 and PDF files for your quiz round."

    attachments = []
    with open(assets["pdf"]["path"], "rb") as pdf_file:
        attachments.append(
            {
                "data": pdf_file.read(),
                "filename": f"round_{round_id}.pdf",
                "mimetype": "application/pdf",
                "url": _round_download_url("download_pdf", round_id),
            }
        )
    from musicround.helpers import mp3_variants
    from musicround.helpers.email_helper import mail_attachment_budget

    with open(assets["mp3"]["path"], "rb") as mp3_file:
        master_bytes = mp3_file.read()
    mp3_kbps, mp3_bytes = mp3_variants.best_for_budget(
        round_id, mail_attachment_budget() - len(attachments[0]["data"]), master=master_bytes)
    attachments.append(
        {
            "data": mp3_bytes,
            "filename": f"round_{round_id}.mp3" if mp3_kbps == 320 else f"round_{round_id}_{mp3_kbps}k.mp3",
            "mimetype": "audio/mpeg",
            "url": _round_download_url("download_mp3", round_id),
        }
    )

    success, message = send_email(target, email_subject, email_body, attachments)
    if record_export:
        export = RoundExport(
            round_id=round_id,
            user_id=user.id,
            export_type="email",
            destination=target,
            include_mp3s=True,
            status="success" if success else "failed",
            error_message=None if success else message,
            subject=subject,
            body_text=body_text,
            processed_at=datetime.utcnow(),
        )
        db.session.add(export)
        db.session.commit()
    if not success:
        raise AutomationError(message)
    _mark_round_sent(round_obj)
    db.session.commit()
    return {
        "success": True,
        "message": message,
        "recipient": target,
        "assets": assets,
        "quality": quality,
        "review_gate": review_gate,
    }


def inspect_mp3_quality(path: str | None = None, round_id: int | None = None) -> dict[str, Any]:
    """Inspect basic MP3 quality and flag common generation issues."""
    if not path:
        if round_id is None:
            raise AutomationError("Pass either path or round_id.")
        path = round_mp3_path(round_id)
    if not os.path.exists(path):
        raise AutomationError(f"MP3 file not found: {path}")

    audio = AudioSegment.from_mp3(path)
    warnings = []
    if len(audio) < 1000:
        warnings.append("Audio is shorter than one second.")
    if audio.dBFS == float("-inf"):
        warnings.append("Audio appears to be silent.")
    elif audio.dBFS < -35:
        warnings.append("Average loudness is very low.")
    elif audio.dBFS > -8:
        warnings.append("Average loudness is high; check for limiting or clipping.")

    samples = audio.get_array_of_samples()
    max_possible = float(1 << (8 * audio.sample_width - 1))
    clipped = sum(1 for sample in samples if abs(sample) >= max_possible * 0.99)
    clipping_ratio = clipped / len(samples) if samples else 0
    if clipping_ratio > 0.001:
        warnings.append("Potential clipping detected.")

    return {
        "path": path,
        "duration_seconds": round(len(audio) / 1000, 3),
        "channels": audio.channels,
        "frame_rate": audio.frame_rate,
        "sample_width_bytes": audio.sample_width,
        "average_dbfs": None if audio.dBFS == float("-inf") else round(audio.dBFS, 2),
        "peak_dbfs": round(audio.max_dBFS, 2),
        "clipping_ratio": round(clipping_ratio, 6),
        "warnings": warnings,
        "ok": not warnings,
    }


def inspect_pdf_quality(path: str | None = None, round_id: int | None = None) -> dict[str, Any]:
    """Inspect basic PDF integrity for generated round sheets."""
    if not path:
        if round_id is None:
            raise AutomationError("Pass either path or round_id.")
        path = round_pdf_path(round_id)
    if not os.path.exists(path):
        raise AutomationError(f"PDF file not found: {path}")

    if round_id is not None:
        data = round_artifact_store().read_bytes("pdf", round_id)
    else:
        with open(path, "rb") as pdf_file:
            data = pdf_file.read()
    warnings = []
    if not data.startswith(b"%PDF-"):
        warnings.append("File does not start with a PDF header.")
    if b"%%EOF" not in data[-2048:]:
        warnings.append("PDF EOF marker was not found near the end of the file.")
    if len(data) < 1024:
        warnings.append("PDF file is unusually small.")
    page_count = data.count(b"/Type /Page")
    if page_count == 0:
        warnings.append("No PDF pages were detected.")

    return {
        "path": path,
        "bytes": len(data),
        "page_count_estimate": page_count,
        "warnings": warnings,
        "ok": not warnings,
    }


def generate_tts_snippet(
    user_id: int,
    mp3_type: str,
    text: str,
    service: str = "openai",
    voice: str | None = None,
    model: str | None = None,
    stability: float | None = None,
    similarity: float | None = None,
) -> dict[str, Any]:
    """Generate and assign a custom intro, replay, or outro MP3 for a user."""
    if mp3_type not in {"intro", "replay", "outro"}:
        raise AutomationError("mp3_type must be intro, replay, or outro.")
    if not text:
        raise AutomationError("text is required for TTS generation.")

    user = _find_user(user_id)
    path = generate_tts_mp3(
        text=text,
        username=user.username,
        mp3_type=mp3_type,
        service=service,
        voice=voice,
        model=model,
        stability=stability,
        similarity=similarity,
    )
    if not path:
        raise AutomationError("TTS generation failed.")

    setattr(user, f"{mp3_type}_mp3", path)
    db.session.commit()
    return {"user_id": user.id, "mp3_type": mp3_type, "path": path}
