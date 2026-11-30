"""MCP server for agentic Quizzical Beats workflows.

Run with:
    python -m musicround.mcp_server
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from mcp.server.fastmcp import FastMCP

from musicround import create_app
from musicround.services import automation, music_api


mcp = FastMCP("Quizzical Beats")

# Generic datastore access is intentionally limited to the public catalog.
# Authentication and settings models contain credentials and authorization
# state and must never be agent-addressable through MCP.
_MCP_READ_MODELS = frozenset({'song', 'tag', 'song_tag'})


def _require_mcp_read_model(object_type: str) -> str:
    """Validate the narrow, read-only MCP datastore surface."""
    normalized = (object_type or '').strip().lower()
    if normalized not in _MCP_READ_MODELS:
        raise ValueError(
            "MCP datastore access is limited to the song, tag, and song_tag catalog models."
        )
    return normalized


@lru_cache(maxsize=1)
def _app():
    """Create the Flask app once for the MCP server process."""
    return create_app()


def _with_app_context(func, *args, **kwargs) -> dict[str, Any]:
    """Run a service function inside the Quizzical Beats app context."""
    app = _app()
    with app.app_context():
        return func(*args, **kwargs)


@mcp.tool()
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
    """Search the local Quizzical Beats catalog before adding a song.

    Supports text, tag, year, tempo, preview, usage, and external-ID filters.
    Returns songs with search metadata, facets, suggestions, analytics, and
    cache details for agent workflows.

    Backed by the same ``automation.find_songs`` service as the versioned REST
    endpoint ``GET /api/v1/songs`` (``musicround.services.music_api``); the
    response shape of this tool is kept stable for existing MCP clients.
    """
    return _with_app_context(
        automation.find_songs,
        query=query,
        title=title,
        artist=artist,
        genre=genre,
        tag=tag,
        tags=tags,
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


@mcp.tool()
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
    """Add a song to Quizzical Beats if it is not already present."""
    return _with_app_context(
        automation.add_song,
        title=title,
        artist=artist,
        album_name=album_name,
        genre=genre,
        year=year,
        preview_url=preview_url,
        cover_url=cover_url,
        spotify_id=spotify_id,
        deezer_id=deezer_id,
        isrc=isrc,
        tags=tags,
        source=source,
    )


@mcp.tool()
def isrc_catalog_status(limit_examples: int = 10) -> dict[str, Any]:
    """Return ISRC coverage and example missing rows from the song catalog."""
    return _with_app_context(
        automation.isrc_catalog_status,
        limit_examples=limit_examples,
    )


@mcp.tool()
def backfill_song_isrc(
    provider: str = "auto",
    limit: int = 100,
    dry_run: bool = True,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Backfill missing song ISRCs from Spotify or Deezer track metadata."""
    return _with_app_context(
        automation.backfill_song_isrc,
        provider=provider,
        limit=limit,
        dry_run=dry_run,
        song_ids=song_ids,
    )


@mcp.tool()
def normalize_catalog_popularity(
    limit: int = 5000,
    dry_run: bool = True,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Repair legacy popularity values so every catalog score is 0-100."""
    return _with_app_context(
        automation.normalize_catalog_popularity,
        limit=limit,
        dry_run=dry_run,
        song_ids=song_ids,
    )


@mcp.tool()
def enrich_songs_from_deezer(
    limit: int = 100,
    dry_run: bool = True,
    overwrite: bool = False,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Fill incomplete catalog metadata from Deezer only, with rate limiting."""
    return _with_app_context(
        automation.enrich_songs_from_deezer,
        limit=limit,
        dry_run=dry_run,
        overwrite=overwrite,
        song_ids=song_ids,
    )


@mcp.tool()
def backfill_songs_from_spotify_archive(
    batch_size: int = 50,
    dry_run: bool = True,
    limit: int | None = None,
    song_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Backfill exact-ISRC catalog metadata from the internal offline Spotify archive."""
    return _with_app_context(
        automation.backfill_songs_from_spotify_archive,
        batch_size=batch_size,
        dry_run=dry_run,
        limit=limit,
        song_ids=song_ids,
    )


@mcp.tool()
def backfill_song_audio_features_from_spotify_archive(
    batch_size: int = 50,
    dry_run: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """Fill missing audio fields from exact Spotify IDs in the offline archive."""
    return _with_app_context(
        automation.backfill_song_audio_features_from_spotify_archive,
        batch_size=batch_size,
        dry_run=dry_run,
        limit=limit,
    )


@mcp.tool()
def export_song_isrc_catalog(
    missing_only: bool = False,
    limit: int = 50000,
    include_provider_ids: bool = True,
) -> dict[str, Any]:
    """Export catalog ISRC/provider identifiers as CSV text."""
    return _with_app_context(
        automation.export_song_isrc_catalog,
        missing_only=missing_only,
        limit=limit,
        include_provider_ids=include_provider_ids,
    )


@mcp.tool()
def datastore_schema() -> dict[str, Any]:
    """Describe the catalog models available to MCP read tools."""
    schema = _with_app_context(automation.datastore_schema)
    schema['objects'] = [
        item for item in schema['objects'] if item['object_type'] in _MCP_READ_MODELS
    ]
    schema['object_types'] = [item['object_type'] for item in schema['objects']]
    return schema


@mcp.tool()
def database_configuration_summary() -> dict[str, Any]:
    """Return credential-safe database readiness details for cutover planning."""
    return _with_app_context(automation.database_configuration_summary)


@mcp.tool()
def database_cutover_plan() -> dict[str, Any]:
    """Return credential-safe managed database cutover steps for agents."""
    return _with_app_context(automation.database_cutover_plan_summary)


@mcp.tool()
def list_datastore_objects(
    object_type: str,
    filters: dict[str, Any] | None = None,
    limit: int = 50,
    offset: int = 0,
    order_by: str | None = None,
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """List persisted catalog objects with optional exact-match filters."""
    _require_mcp_read_model(object_type)
    if include_sensitive:
        raise ValueError("MCP datastore responses never include sensitive fields.")
    return _with_app_context(
        automation.list_datastore_objects,
        object_type=object_type,
        filters=filters,
        limit=limit,
        offset=offset,
        order_by=order_by,
        include_sensitive=include_sensitive,
    )


@mcp.tool()
def get_datastore_object(
    object_type: str,
    object_id: Any,
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """Fetch one persisted catalog object by primary key."""
    _require_mcp_read_model(object_type)
    if include_sensitive:
        raise ValueError("MCP datastore responses never include sensitive fields.")
    return _with_app_context(
        automation.get_datastore_object,
        object_type=object_type,
        object_id=object_id,
        include_sensitive=include_sensitive,
    )


@mcp.tool()
def create_datastore_object(
    object_type: str,
    fields: dict[str, Any],
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """Reject unrestricted datastore creation through MCP."""
    raise ValueError("MCP datastore mutation tools are disabled; use a scoped workflow tool.")


@mcp.tool()
def update_datastore_object(
    object_type: str,
    object_id: Any,
    fields: dict[str, Any],
    include_sensitive: bool = False,
) -> dict[str, Any]:
    """Reject unrestricted datastore updates through MCP."""
    raise ValueError("MCP datastore mutation tools are disabled; use a scoped workflow tool.")


@mcp.tool()
def delete_datastore_object(object_type: str, object_id: Any) -> dict[str, Any]:
    """Reject unrestricted datastore deletion through MCP."""
    raise ValueError("MCP datastore mutation tools are disabled; use a scoped workflow tool.")


@mcp.tool()
def import_catalog_item(
    service_name: str,
    item_type: str,
    item_id_or_url: str,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Import a Spotify or Deezer track, album, or playlist into the catalog."""
    return _with_app_context(
        automation.import_catalog_item,
        service_name=service_name,
        item_type=item_type,
        item_id_or_url=item_id_or_url,
        user_id=user_id,
    )


@mcp.tool()
def import_progress_events(
    user_id: int | None = None,
    include_recent: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Return import queue and job status for polling clients."""
    return _with_app_context(
        automation.import_progress_events,
        user_id=user_id,
        include_recent=include_recent,
        limit=limit,
    )


@mcp.tool()
def retry_import_job(job_id: int, reset_attempts: bool = False) -> dict[str, Any]:
    """Retry a failed or dead-letter import job."""
    return _with_app_context(
        automation.retry_import_job,
        job_id=job_id,
        reset_attempts=reset_attempts,
    )


@mcp.tool()
def parse_text_playlist(text: str, limit: int = 100) -> dict[str, Any]:
    """Parse pasted text or CSV-like playlists into reviewable song candidates."""
    return _with_app_context(automation.parse_text_playlist, text=text, limit=limit)


@mcp.tool()
def resolve_text_playlist(
    text: str,
    limit: int = 100,
    min_confidence: float = 0.8,
) -> dict[str, Any]:
    """Resolve a parsed text playlist against existing catalog songs."""
    return _with_app_context(
        automation.resolve_text_playlist,
        text=text,
        limit=limit,
        min_confidence=min_confidence,
    )


@mcp.tool()
def compile_round(
    name: str | None = None,
    round_type: str = "random",
    count: int = 8,
    criteria: str | None = None,
    song_ids: list[int] | None = None,
    user_id: int | None = None,
    visibility: str = "private",
) -> dict[str, Any]:
    """Compile songs into a named quiz round.

    Backed by the same ``automation.create_round`` service as the versioned
    REST endpoint ``POST /api/v1/rounds``.
    """
    return _with_app_context(
        automation.create_round,
        name=name,
        round_type=round_type,
        count=count,
        criteria=criteria,
        song_ids=song_ids,
        user_id=user_id,
        visibility=visibility,
    )


@mcp.tool()
def music_catalog_page(
    scope: str = "all",
    cursor: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Return one page of the versioned v1 catalog export (metadata and links only).

    Same payload as REST ``GET /api/v1/catalog``. Pass ``next_cursor`` back as
    ``cursor`` until it is null. ``scope`` is ``all`` or ``sent_rounds``.
    """
    return _with_app_context(music_api.catalog_page, scope=scope, cursor=cursor, limit=limit)


@mcp.tool()
def music_round(round_id: int) -> dict[str, Any]:
    """Return a round in the versioned v1 ``MusicRound`` shape (REST ``GET /api/v1/rounds/{id}``)."""
    return _with_app_context(music_api.get_round, round_id)


@mcp.tool()
def rename_round(
    round_id: int,
    name: str | None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Set or clear the display name for a round."""
    return _with_app_context(
        automation.rename_round,
        round_id=round_id,
        name=name,
        actor_user_id=actor_user_id,
    )


@mcp.tool()
def round_review_payload(round_id: int, user_id: int | None = None, months: int = 3) -> dict[str, Any]:
    """Return songs, previews, scripts, assets, and repair hints for human review."""
    return _with_app_context(
        automation.round_review_payload,
        round_id=round_id,
        user_id=user_id,
        months=months,
    )


@mcp.tool()
def update_round_review_status(
    round_id: int,
    review_status: str,
    notes: str | None = None,
    reviewer_user_id: int | None = None,
    include_review_payload: bool = False,
) -> dict[str, Any]:
    """Approve, block, reject, or reset a generated round before delivery."""
    return _with_app_context(
        automation.update_round_review_status,
        round_id=round_id,
        review_status=review_status,
        notes=notes,
        reviewer_user_id=reviewer_user_id,
        include_review_payload=include_review_payload,
    )


@mcp.tool()
def set_round_owner(
    round_id: int,
    user_id: int | None,
    visibility: str | None = None,
) -> dict[str, Any]:
    """Assign or clear the quizmaster owner for a round."""
    return _with_app_context(
        automation.set_round_owner,
        round_id=round_id,
        user_id=user_id,
        visibility=visibility,
    )


@mcp.tool()
def share_round(
    round_id: int,
    user_id: int,
    role: str = "viewer",
) -> dict[str, Any]:
    """Share a round with another quizmaster as viewer or editor via system automation."""
    return _with_app_context(
        automation.share_round,
        round_id=round_id,
        user_id=user_id,
        role=role,
    )


@mcp.tool()
def invite_round_collaborator(
    round_id: int,
    user_query: str,
    role: str = "viewer",
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Share a round with an existing quizmaster by username or email."""
    return _with_app_context(
        automation.invite_round_collaborator,
        round_id=round_id,
        user_query=user_query,
        role=role,
        actor_user_id=actor_user_id,
    )


@mcp.tool()
def list_round_shares(round_id: int) -> dict[str, Any]:
    """List explicit share grants for a round."""
    return _with_app_context(automation.list_round_shares, round_id=round_id)


@mcp.tool()
def revoke_round_share(
    round_id: int,
    user_id: int,
) -> dict[str, Any]:
    """Remove a user's share grant from a round via system automation."""
    return _with_app_context(
        automation.revoke_round_share,
        round_id=round_id,
        user_id=user_id,
    )


@mcp.tool()
def list_round_access_events(
    round_id: int,
    requester_user_id: int,
    limit: int = 50,
) -> dict[str, Any]:
    """List recent ownership and sharing audit events for a round."""
    return _with_app_context(
        automation.list_round_access_events,
        round_id=round_id,
        limit=limit,
        requester_user_id=requester_user_id,
    )


@mcp.tool()
def record_round_presence(
    round_id: int,
    user_id: int,
    source: str = "mcp",
) -> dict[str, Any]:
    """Record that a quizmaster is currently working with a visible round."""
    return _with_app_context(
        automation.record_round_presence,
        round_id=round_id,
        user_id=user_id,
        source=source,
    )


@mcp.tool()
def list_round_presence(
    round_id: int,
    requester_user_id: int,
    active_within_minutes: int = 5,
    limit: int = 20,
) -> dict[str, Any]:
    """List quizmasters recently active on a visible round."""
    return _with_app_context(
        automation.list_round_presence,
        round_id=round_id,
        requester_user_id=requester_user_id,
        active_within_minutes=active_within_minutes,
        limit=limit,
    )


@mcp.tool()
def add_round_comment(
    round_id: int,
    comment: str,
    actor_user_id: int,
) -> dict[str, Any]:
    """Add a collaborator comment to a round."""
    return _with_app_context(
        automation.add_round_comment,
        round_id=round_id,
        comment=comment,
        actor_user_id=actor_user_id,
    )


@mcp.tool()
def list_round_comments(
    round_id: int,
    requester_user_id: int,
    limit: int = 50,
) -> dict[str, Any]:
    """List collaborator comments for a round."""
    return _with_app_context(
        automation.list_round_comments,
        round_id=round_id,
        requester_user_id=requester_user_id,
        limit=limit,
    )


@mcp.tool()
def enable_round_public_link(
    round_id: int,
    expires_at: str | None = None,
) -> dict[str, Any]:
    """Enable a token-based read-only public link with optional expiration."""
    return _with_app_context(
        automation.enable_round_public_link,
        round_id=round_id,
        expires_at=expires_at,
    )


@mcp.tool()
def disable_round_public_link(round_id: int) -> dict[str, Any]:
    """Disable a token-based read-only public link for a round via system automation."""
    return _with_app_context(
        automation.disable_round_public_link,
        round_id=round_id,
    )


@mcp.tool()
def get_public_round(public_token: str) -> dict[str, Any]:
    """Fetch read-only round data for an active public round token."""
    return _with_app_context(
        automation.get_public_round,
        public_token=public_token,
    )


@mcp.tool()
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
    """Create or update a chart, festival, editorial, curated, or playlist seed source."""
    return _with_app_context(
        automation.register_seed_source,
        name=name,
        source_type=source_type,
        provider=provider,
        url=url,
        cadence=cadence,
        priority=priority,
        active=active,
        notes=notes,
    )


@mcp.tool()
def list_seed_sources(
    source_type: str | None = None,
    active: bool | None = True,
    include_runs: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """List configured catalog seed sources for agent planning."""
    return _with_app_context(
        automation.list_seed_sources,
        source_type=source_type,
        active=active,
        include_runs=include_runs,
        limit=limit,
    )


@mcp.tool()
def seed_default_seed_sources() -> dict[str, Any]:
    """Create or update the default chart and festival seed-source registry."""
    return _with_app_context(
        automation.seed_default_seed_sources,
    )


@mcp.tool()
def record_seed_source_run(
    seed_source_id: int,
    status: str,
    songs_seen: int = 0,
    songs_imported: int = 0,
    error_message: str | None = None,
    notes: str | None = None,
    completed: bool = True,
) -> dict[str, Any]:
    """Record a seed-source read/import attempt for later planning context."""
    return _with_app_context(
        automation.record_seed_source_run,
        seed_source_id=seed_source_id,
        status=status,
        songs_seen=songs_seen,
        songs_imported=songs_imported,
        error_message=error_message,
        notes=notes,
        completed=completed,
    )


@mcp.tool()
def fetch_seed_source_candidates(
    seed_source_id: int,
    text: str | None = None,
    query: str | None = None,
    limit: int = 100,
    timeout_seconds: float = 20.0,
    record_run: bool = True,
) -> dict[str, Any]:
    """Read a seed source into reviewable candidates without importing songs."""
    return _with_app_context(
        automation.fetch_seed_source_candidates,
        seed_source_id=seed_source_id,
        text=text,
        query=query,
        limit=limit,
        timeout_seconds=timeout_seconds,
        record_run=record_run,
    )


@mcp.tool()
def refresh_due_seed_sources(
    max_sources: int = 10,
    candidate_limit: int = 100,
) -> dict[str, Any]:
    """Refresh due verified sources into review candidates without importing songs."""
    return _with_app_context(
        automation.refresh_due_seed_sources,
        max_sources=max_sources,
        candidate_limit=candidate_limit,
    )


@mcp.tool()
def omdb_catalog_status() -> dict[str, Any]:
    """Return credential-safe readiness for the optional OMDB catalog mirror."""
    return _with_app_context(automation.omdb_catalog_status)


@mcp.tool()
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
    """Suggest read-only replacement candidates for a failed, unplayable, or overused song."""
    return _with_app_context(
        automation.suggest_replacement_songs,
        round_id=round_id,
        position=position,
        limit=limit,
        query=query,
        song_id=song_id,
        artist=artist,
        title=title,
        theme=theme,
        preferred_genre=preferred_genre,
        preferred_decade=preferred_decade,
        preferred_mood=preferred_mood,
        preferred_artist=preferred_artist,
        prefer_same_genre=prefer_same_genre,
        prefer_same_decade=prefer_same_decade,
        constraints=constraints,
        require_deezer_id=require_deezer_id,
        verify_previews=verify_previews,
        min_preview_seconds=min_preview_seconds,
    )


@mcp.tool()
def replace_round_song(
    round_id: int,
    position: int,
    replacement_song_id: int,
    inspect_after: bool = False,
    user_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Replace one song at a 1-based round position and invalidate generated assets."""
    return _with_app_context(
        automation.replace_round_song,
        round_id=round_id,
        position=position,
        replacement_song_id=replacement_song_id,
        inspect_after=inspect_after,
        user_id=user_id,
        actor_user_id=actor_user_id,
    )


@mcp.tool()
def suggest_additional_songs(
    round_id: int,
    limit: int = 10,
    query: str | None = None,
    require_deezer_id: bool = True,
    verify_previews: bool = False,
    min_preview_seconds: float = 20.0,
) -> dict[str, Any]:
    """Suggest catalog songs that can be added to an incomplete round."""
    return _with_app_context(
        automation.suggest_additional_songs,
        round_id=round_id,
        options=automation.AdditionalSongSuggestionOptions(
            limit=limit,
            query=query,
            require_deezer_id=require_deezer_id,
            verify_previews=verify_previews,
            min_preview_seconds=min_preview_seconds,
        ),
    )


@mcp.tool()
def add_round_song(
    round_id: int,
    song_id: int,
    position: int | None = None,
    inspect_after: bool = False,
    user_id: int | None = None,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Add one song to a round at a 1-based position or append it."""
    return _with_app_context(
        automation.add_round_song,
        round_id=round_id,
        song_id=song_id,
        position=position,
        inspect_after=inspect_after,
        user_id=user_id,
        actor_user_id=actor_user_id,
    )


@mcp.tool()
def recent_usage_summary(
    user_id: int | None = None,
    months: int = 3,
    song_ids: list[int] | None = None,
    limit: int = 50,
    repeat_cooldown_weeks: int | None = None,
) -> dict[str, Any]:
    """Summarize recent song usage and warn when selected songs were used recently."""
    return _with_app_context(
        automation.recent_usage_summary,
        user_id=user_id,
        months=months,
        song_ids=song_ids,
        limit=limit,
        repeat_cooldown_weeks=repeat_cooldown_weeks,
    )


@mcp.tool()
def quizmaster_context(user_id: int, months: int = 3) -> dict[str, Any]:
    """Return quizmaster personalization context and recent usage for round planning."""
    return _with_app_context(
        automation.quizmaster_context,
        user_id=user_id,
        months=months,
    )


@mcp.tool()
def round_planning_brief(
    user_id: int,
    quiz_date: str | None = None,
    theme: str | None = None,
    language: str | None = None,
    audience: str | None = None,
    difficulty: str | None = None,
    mood: str | None = None,
    must_include: list[str] | str | None = None,
    avoid: list[str] | str | None = None,
    notes: str | None = None,
    desired_song_count: int = 8,
    months: int = 3,
) -> dict[str, Any]:
    """Build structured planning context before an agent creates a themed music round."""
    return _with_app_context(
        automation.round_planning_brief,
        user_id=user_id,
        quiz_date=quiz_date,
        theme=theme,
        language=language,
        audience=audience,
        difficulty=difficulty,
        mood=mood,
        must_include=must_include,
        avoid=avoid,
        notes=notes,
        desired_song_count=desired_song_count,
        months=months,
    )


@mcp.tool()
def create_planned_quiz_round(
    quiz_date: str,
    quizmaster_id: int | None = None,
    theme: str | None = None,
    brief: str | None = None,
    due_at: str | None = None,
    source_playlist_url: str | None = None,
    status: str = "planned",
) -> dict[str, Any]:
    """Create a planned quiz date before a concrete round exists."""
    return _with_app_context(
        automation.create_planned_quiz_round,
        quiz_date=quiz_date,
        quizmaster_id=quizmaster_id,
        theme=theme,
        brief=brief,
        due_at=due_at,
        source_playlist_url=source_playlist_url,
        status=status,
    )


@mcp.tool()
def list_planned_quiz_rounds(
    quizmaster_id: int | None = None,
    status: str | None = None,
    include_past: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """List planned quiz dates for agents and production-board views."""
    return _with_app_context(
        automation.list_planned_quiz_rounds,
        quizmaster_id=quizmaster_id,
        status=status,
        include_past=include_past,
        limit=limit,
    )


@mcp.tool()
def update_planned_quiz_round(
    plan_id: int,
    quiz_date: str | None = None,
    quizmaster_id: int | None = None,
    theme: str | None = None,
    brief: str | None = None,
    due_at: str | None = None,
    source_playlist_url: str | None = None,
    status: str | None = None,
    round_id: int | None = None,
    export_id: int | None = None,
) -> dict[str, Any]:
    """Update a planned quiz date and optional linked deliverables."""
    return _with_app_context(
        automation.update_planned_quiz_round,
        plan_id=plan_id,
        quiz_date=quiz_date,
        quizmaster_id=quizmaster_id,
        theme=theme,
        brief=brief,
        due_at=due_at,
        source_playlist_url=source_playlist_url,
        status=status,
        round_id=round_id,
        export_id=export_id,
    )


@mcp.tool()
def link_planned_quiz_round(
    plan_id: int,
    round_id: int | None = None,
    export_id: int | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Link a planned quiz date to a generated round or scheduled export."""
    return _with_app_context(
        automation.link_planned_quiz_round,
        plan_id=plan_id,
        round_id=round_id,
        export_id=export_id,
        status=status,
    )


@mcp.tool()
def draft_round_audio_scripts(
    round_id: int | None = None,
    user_id: int | None = None,
    quiz_date: str | None = None,
    theme: str | None = None,
    tone: str | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Draft intro, replay, and outro script text before generating TTS audio."""
    return _with_app_context(
        automation.draft_round_audio_scripts,
        round_id=round_id,
        user_id=user_id,
        quiz_date=quiz_date,
        theme=theme,
        tone=tone,
        persist=persist,
    )


@mcp.tool()
def save_round_audio_scripts(
    round_id: int,
    scripts: dict[str, str],
    user_id: int | None = None,
    quiz_date: str | None = None,
    theme: str | None = None,
    tone: str | None = None,
    status: str = "draft",
) -> dict[str, Any]:
    """Persist reviewable intro, replay, and outro script text for a round."""
    return _with_app_context(
        automation.save_round_audio_scripts,
        round_id=round_id,
        scripts=scripts,
        user_id=user_id,
        quiz_date=quiz_date,
        theme=theme,
        tone=tone,
        status=status,
    )


@mcp.tool()
def draft_round_track_hints(
    round_id: int,
    user_id: int | None = None,
    tone: str = "concise, playful, no title or artist spoilers",
    persist: bool = False,
) -> dict[str, Any]:
    """Draft per-track hint text that can be played before each first-listen snippet."""
    return _with_app_context(
        automation.draft_round_track_hints,
        round_id=round_id,
        user_id=user_id,
        tone=tone,
        persist=persist,
    )


@mcp.tool()
def save_round_track_hints(
    round_id: int,
    hints: list[dict[str, Any]],
    user_id: int | None = None,
    tone: str | None = None,
    status: str = "draft",
) -> dict[str, Any]:
    """Persist reviewable per-track hint scripts with one-based positions."""
    return _with_app_context(
        automation.save_round_track_hints,
        round_id=round_id,
        hints=hints,
        user_id=user_id,
        tone=tone,
        status=status,
    )


@mcp.tool()
def list_round_audio_scripts(
    round_id: int | None = None,
    user_id: int | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List stored intro, replay, and outro script drafts."""
    return _with_app_context(
        automation.list_round_audio_scripts,
        round_id=round_id,
        user_id=user_id,
        status=status,
        limit=limit,
    )


@mcp.tool()
def update_round_audio_script(
    script_id: int,
    text: str | None = None,
    status: str | None = None,
    selected: bool | None = None,
) -> dict[str, Any]:
    """Edit, review, approve, reject, or select one stored script."""
    return _with_app_context(
        automation.update_round_audio_script,
        script_id=script_id,
        text=text,
        status=status,
        selected=selected,
    )


@mcp.tool()
def generate_tts_from_script(
    script_id: int,
    service: str = "openai",
    voice: str | None = None,
    model: str | None = None,
    stability: float | None = None,
    similarity: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate round-specific intro/replay/outro or hint audio from a reviewed or approved script (the user's global audio stays unchanged).

    The audio is stored durably with the round. Calling again with the same text and voice reuses the stored file (no TTS credits) unless force=true.
    """
    return _with_app_context(
        automation.generate_tts_from_script,
        script_id=script_id,
        service=service,
        voice=voice,
        model=model,
        stability=stability,
        similarity=similarity,
        force=force,
    )


@mcp.tool()
def create_round_from_playlist(
    service_name: str,
    playlist_id_or_url: str,
    name: str | None = None,
    count: int = 8,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Import a Spotify or Deezer playlist and turn it into a quiz round."""
    try:
        return _with_app_context(
            automation.create_round_from_playlist,
            service_name=service_name,
            playlist_id_or_url=playlist_id_or_url,
            name=name,
            count=count,
            user_id=user_id,
        )
    except automation.AutomationError as exc:
        if exc.details:
            return exc.details
        raise


@mcp.tool()
def create_round_from_text_playlist(
    text: str,
    name: str | None = None,
    count: int = 8,
    min_confidence: float = 0.8,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Create a complete manual round from text rows that all resolve to catalog songs."""
    try:
        return _with_app_context(
            automation.create_round_from_text_playlist,
            text=text,
            name=name,
            count=count,
            min_confidence=min_confidence,
            user_id=user_id,
        )
    except automation.AutomationError as exc:
        if exc.details:
            return exc.details
        raise


@mcp.tool()
def round_analytics_summary(
    months: int = 6,
    limit: int = 20,
    repeat_threshold: int = 3,
) -> dict[str, Any]:
    """Return catalog and round analytics for planning and fatigue checks."""
    return _with_app_context(
        automation.round_analytics_summary,
        months=months,
        limit=limit,
        repeat_threshold=repeat_threshold,
    )


@mcp.tool()
def generate_round_assets(
    round_id: int,
    user_id: int | None = None,
    include_pdf: bool = True,
    include_mp3: bool = True,
) -> dict[str, Any]:
    """Generate the PDF and/or MP3 files for a round."""
    return _with_app_context(
        automation.generate_round_assets,
        round_id=round_id,
        user_id=user_id,
        include_pdf=include_pdf,
        include_mp3=include_mp3,
    )


@mcp.tool()
def generate_round_assets_batch(
    round_ids: list[int],
    user_id: int | None = None,
    include_pdf: bool = True,
    include_mp3: bool = True,
) -> dict[str, Any]:
    """Generate PDF and/or MP3 files for several rounds."""
    return _with_app_context(
        automation.generate_round_assets_batch,
        round_ids=round_ids,
        user_id=user_id,
        include_pdf=include_pdf,
        include_mp3=include_mp3,
    )


@mcp.tool()
def inspect_round_mp3(path: str | None = None, round_id: int | None = None) -> dict[str, Any]:
    """Check a round MP3 for duration, loudness, clipping, and silence issues."""
    return _with_app_context(automation.inspect_mp3_quality, path=path, round_id=round_id)


@mcp.tool()
def inspect_round_pdf(path: str | None = None, round_id: int | None = None) -> dict[str, Any]:
    """Check that a round PDF exists and has a valid basic PDF structure."""
    return _with_app_context(automation.inspect_pdf_quality, path=path, round_id=round_id)


@mcp.tool()
def inspect_round_package(
    round_id: int,
    user_id: int | None = None,
    expected_song_count: int = 8,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = automation.DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Check previews, generated MP3 length, MP3 quality, and PDF integrity before sending."""
    return _with_app_context(
        automation.inspect_round_package,
        round_id=round_id,
        user_id=user_id,
        expected_song_count=expected_song_count,
        min_preview_seconds=min_preview_seconds,
        max_preview_seconds=max_preview_seconds,
        duration_tolerance_seconds=duration_tolerance_seconds,
    )


@mcp.tool()
def round_repair_report(
    round_id: int,
    user_id: int | None = None,
    expected_song_count: int = 8,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = automation.DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Return package quality plus a human-readable repair report."""
    return _with_app_context(
        automation.round_repair_report,
        round_id=round_id,
        user_id=user_id,
        expected_song_count=expected_song_count,
        min_preview_seconds=min_preview_seconds,
        max_preview_seconds=max_preview_seconds,
        duration_tolerance_seconds=duration_tolerance_seconds,
    )


@mcp.tool()
def inspect_round_package_batch(
    round_ids: list[int],
    user_id: int | None = None,
    expected_song_count: int = 8,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = automation.DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Inspect several round packages and return sendable vs repair-needed IDs."""
    return _with_app_context(
        automation.inspect_round_package_batch,
        round_ids=round_ids,
        user_id=user_id,
        expected_song_count=expected_song_count,
        min_preview_seconds=min_preview_seconds,
        max_preview_seconds=max_preview_seconds,
        duration_tolerance_seconds=duration_tolerance_seconds,
    )


@mcp.tool()
def round_repair_plan(
    round_id: int,
    user_id: int | None = None,
    expected_song_count: int = 8,
    replacement_limit: int = 5,
    additional_limit: int = 10,
    verify_previews: bool = False,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = automation.DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Return a read-only repair plan with replacement and add-song candidates."""
    return _with_app_context(
        automation.round_repair_plan,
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


@mcp.tool()
def round_repair_plan_batch(
    round_ids: list[int],
    user_id: int | None = None,
    expected_song_count: int = 8,
    replacement_limit: int = 5,
    additional_limit: int = 10,
    verify_previews: bool = False,
    min_preview_seconds: float = 20.0,
    max_preview_seconds: float = 35.0,
    duration_tolerance_seconds: float = automation.DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Return read-only repair plans for several rounds in one call."""
    return _with_app_context(
        automation.round_repair_plan_batch,
        round_ids=round_ids,
        user_id=user_id,
        expected_song_count=expected_song_count,
        replacement_limit=replacement_limit,
        additional_limit=additional_limit,
        verify_previews=verify_previews,
        min_preview_seconds=min_preview_seconds,
        max_preview_seconds=max_preview_seconds,
        duration_tolerance_seconds=duration_tolerance_seconds,
    )


@mcp.tool()
def schedule_round_email(
    round_id: int,
    scheduled_for: str,
    recipient: str | None = None,
    user_id: int | None = None,
    subject: str | None = None,
    body_text: str | None = None,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """Schedule an approved round email for a future worker run."""
    return _with_app_context(
        automation.schedule_round_email,
        round_id=round_id,
        scheduled_for=scheduled_for,
        recipient=recipient,
        user_id=user_id,
        subject=subject,
        body_text=body_text,
        replace_existing=replace_existing,
    )


@mcp.tool()
def list_scheduled_round_emails(
    user_id: int | None = None,
    include_processed: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """List scheduled round email exports."""
    return _with_app_context(
        automation.list_scheduled_round_emails,
        user_id=user_id,
        include_processed=include_processed,
        limit=limit,
    )


@mcp.tool()
def cancel_scheduled_round_email(
    export_id: int,
    user_id: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Cancel a pending scheduled round email before the scheduler sends it."""
    return _with_app_context(
        automation.cancel_scheduled_round_email,
        export_id=export_id,
        user_id=user_id,
        reason=reason,
    )


@mcp.tool()
def process_due_scheduled_round_emails(
    now: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Send scheduled round emails that are due and still pending."""
    return _with_app_context(
        automation.process_due_scheduled_round_emails,
        now=now,
        limit=limit,
    )


@mcp.tool()
def send_round_email(
    round_id: int,
    recipient: str | None = None,
    user_id: int | None = None,
    subject: str | None = None,
    body_text: str | None = None,
    admin_override_user_id: int | None = None,
    review_override_reason: str | None = None,
) -> dict[str, Any]:
    """Generate assets and email the completed round bundle."""
    try:
        return _with_app_context(
            automation.email_round,
            round_id=round_id,
            recipient=recipient,
            user_id=user_id,
            subject=subject,
            body_text=body_text,
            admin_override_user_id=admin_override_user_id,
            review_override_reason=review_override_reason,
        )
    except automation.AutomationError as exc:
        if exc.details:
            return exc.details
        raise


@mcp.tool()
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
    """Generate and assign a custom intro, replay, or outro TTS MP3."""
    return _with_app_context(
        automation.generate_tts_snippet,
        user_id=user_id,
        mp3_type=mp3_type,
        text=text,
        service=service,
        voice=voice,
        model=model,
        stability=stability,
        similarity=similarity,
    )


if __name__ == "__main__":
    mcp.run()
