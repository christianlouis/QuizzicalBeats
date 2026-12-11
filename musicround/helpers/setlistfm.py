"""Bounded, cached client for setlist.fm "live staples" used as review-only seed sources.

Only the official setlist.fm REST API (https://api.setlist.fm/docs/1.0/index.html) is
used; setlist.fm web pages are never scraped. A source names one artist by MusicBrainz
ID and a small number of recent setlist pages. Every page read is cached in-process,
throttled to at most one request per ``SETLISTFM_MIN_REQUEST_INTERVAL`` seconds (the
free key allows two requests per second and about 1,440 per day) and retried with
exponential backoff only for transient failures (HTTP 429 and 5xx).

The API key is sent only in the ``x-api-key`` header. It is never part of a source URL,
a candidate, a run log or an error message.

Setlist songs name a *song*, not a recording. Play counts are a discovery signal and
are stored as the raw ``source_score``; every candidate still needs an exact recording
resolution before it can be approved.
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from threading import RLock
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

import requests

from musicround.helpers.lastfm_charts import fold_identity, title_identity, valid_mbid

SETLISTFM_API_ROOT = "https://api.setlist.fm/rest/1.0/"
SETLISTFM_API_HOSTS = {"api.setlist.fm"}
SETLISTFM_WEB_HOSTS = {"www.setlist.fm", "setlist.fm"}
SETLISTFM_DEFAULT_PAGES = 3
SETLISTFM_MAX_PAGES = 5
SETLISTFM_MAX_ATTEMPTS = 3
SETLISTFM_BACKOFF_SECONDS = 2.0
SETLISTFM_MIN_REQUEST_INTERVAL = 0.6
SETLISTFM_CACHE_TTL_SECONDS = 6 * 3600.0
SETLISTFM_CACHE_MAX_ENTRIES = 64
SETLISTFM_MAX_EXAMPLE_SETLISTS = 3
SETLISTFM_USER_AGENT = "QuizzicalBeats/1.0 (+https://github.com/christianlouis/QuizzicalBeats)"

_SOURCE_PATH = re.compile(r"^/rest/1\.0/artist/([^/]+)/setlists/?$", flags=re.IGNORECASE)
_KEY_PARAMS = {"api_key", "apikey", "x-api-key", "x_api_key", "key"}
_MEDLEY_INFO = re.compile(r"\b(?:medley|snippet)\b", flags=re.IGNORECASE)

_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_LOCK = RLock()
_LAST_REQUEST_AT = 0.0
_sleep = time.sleep
_monotonic = time.monotonic


class SetlistfmError(Exception):
    """A setlist.fm read failed in a way operators must be able to tell apart.

    Attributes:
        kind: One of ``missing_key``, ``invalid_source``, ``access_denied``,
            ``rate_limited``, ``unavailable`` or ``schema_drift``.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def clear_cache() -> None:
    """Drop cached setlist.fm pages (used by tests and manual re-reads)."""
    global _LAST_REQUEST_AT  # pylint: disable=global-statement
    with _LOCK:
        _CACHE.clear()
        _LAST_REQUEST_AT = 0.0


def artist_setlists_url(artist_mbid: str, pages: int = SETLISTFM_DEFAULT_PAGES) -> str:
    """Return the canonical source URL for one artist's recent setlists."""
    return f"{SETLISTFM_API_ROOT}artist/{artist_mbid}/setlists?pages={pages}"


def parse_setlistfm_source_url(url: str | None) -> dict[str, Any]:
    """Validate a seed-source URL and return the artist and page budget it describes.

    The URL is the official API endpoint for one artist, for example
    ``https://api.setlist.fm/rest/1.0/artist/<mbid>/setlists?pages=3``. ``pages`` is
    clamped to ``SETLISTFM_MAX_PAGES``. The API key must not be part of the URL; it is
    injected from ``SETLISTFM_API_KEY`` as a header at request time.

    Raises:
        SetlistfmError: ``invalid_source`` for other hosts or paths, malformed MBIDs
            or an embedded API key.
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in SETLISTFM_API_HOSTS:
        raise SetlistfmError("invalid_source", "setlist.fm sources must use the official API host.")
    if parsed.username or parsed.password or parsed.port:
        raise SetlistfmError("invalid_source", "setlist.fm source URLs must not carry credentials.")
    query = {key.casefold(): values[-1] for key, values in parse_qs(parsed.query).items()}
    if _KEY_PARAMS & set(query):
        raise SetlistfmError(
            "invalid_source", "Do not store the setlist.fm API key in the source URL."
        )
    match = _SOURCE_PATH.match(parsed.path or "")
    if not match:
        raise SetlistfmError(
            "invalid_source",
            "setlist.fm sources must point at /rest/1.0/artist/<mbid>/setlists.",
        )
    artist_mbid = valid_mbid(match.group(1))
    if not artist_mbid:
        raise SetlistfmError("invalid_source", "setlist.fm sources need a valid artist MBID.")
    try:
        pages = int(query.get("pages") or SETLISTFM_DEFAULT_PAGES)
    except ValueError:
        pages = SETLISTFM_DEFAULT_PAGES
    return {"artist_mbid": artist_mbid, "pages": max(1, min(SETLISTFM_MAX_PAGES, pages))}


def _throttle() -> None:
    global _LAST_REQUEST_AT  # pylint: disable=global-statement
    wait = SETLISTFM_MIN_REQUEST_INTERVAL - (_monotonic() - _LAST_REQUEST_AT)
    if _LAST_REQUEST_AT and wait > 0:
        _sleep(wait)
    _LAST_REQUEST_AT = _monotonic()


def fetch_setlist_page(
    api_key: str | None,
    artist_mbid: str,
    page: int = 1,
    timeout_seconds: float = 20.0,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Fetch one page of an artist's setlists with caching, throttling and bounded retries.

    Returns:
        The decoded JSON payload, or ``None`` when setlist.fm answers 404 for a page
        after the first (the artist has fewer pages than requested).

    Raises:
        SetlistfmError: With a ``kind`` describing the failure. Messages never include
            the API key or the provider response body.
    """
    if not api_key:
        raise SetlistfmError("missing_key", "SETLISTFM_API_KEY is not configured.")
    mbid = valid_mbid(artist_mbid)
    if not mbid:
        raise SetlistfmError("invalid_source", "setlist.fm sources need a valid artist MBID.")
    page = max(1, min(SETLISTFM_MAX_PAGES, int(page)))
    cache_key = (mbid, page)
    with _LOCK:
        cached = _CACHE.get(cache_key)
        if use_cache and cached and _monotonic() - cached[0] < SETLISTFM_CACHE_TTL_SECONDS:
            return cached[1]

        last_error: SetlistfmError | None = None
        for attempt in range(SETLISTFM_MAX_ATTEMPTS):
            if attempt:
                _sleep(SETLISTFM_BACKOFF_SECONDS * (2 ** (attempt - 1)))
            _throttle()
            try:
                response = requests.get(
                    f"{SETLISTFM_API_ROOT}artist/{mbid}/setlists",
                    params={"p": page},
                    timeout=timeout_seconds,
                    headers={
                        "x-api-key": api_key,
                        "Accept": "application/json",
                        "User-Agent": SETLISTFM_USER_AGENT,
                    },
                )
            except requests.RequestException:
                last_error = SetlistfmError("unavailable", "setlist.fm could not be reached.")
                continue
            status = response.status_code
            if status == 429:
                last_error = SetlistfmError(
                    "rate_limited", "setlist.fm rate limit exceeded (HTTP 429)."
                )
            elif status in {401, 403}:
                raise SetlistfmError(
                    "access_denied",
                    f"setlist.fm denied access (HTTP {status}). Check SETLISTFM_API_KEY.",
                )
            elif status == 404:
                if page > 1:
                    return None
                raise SetlistfmError(
                    "invalid_source", "setlist.fm has no setlists for this artist MBID (HTTP 404)."
                )
            elif status >= 500:
                last_error = SetlistfmError(
                    "unavailable", f"setlist.fm is temporarily unavailable (HTTP {status})."
                )
            elif status >= 400:
                raise SetlistfmError(
                    "invalid_source", f"setlist.fm rejected the request (HTTP {status})."
                )
            else:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise SetlistfmError(
                        "schema_drift", "setlist.fm returned a non-JSON response."
                    ) from exc
                if not isinstance(payload, dict) or not isinstance(payload.get("setlist", []), list):
                    raise SetlistfmError(
                        "schema_drift", "setlist.fm response has no setlist list."
                    )
                _CACHE[cache_key] = (_monotonic(), payload)
                while len(_CACHE) > SETLISTFM_CACHE_MAX_ENTRIES:
                    _CACHE.pop(min(_CACHE, key=lambda key: _CACHE[key][0]))
                return payload
        raise last_error or SetlistfmError("unavailable", "setlist.fm could not be reached.")


def fetch_artist_setlists(
    api_key: str | None,
    artist_mbid: str,
    pages: int = SETLISTFM_DEFAULT_PAGES,
    timeout_seconds: float = 20.0,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Read up to ``pages`` recent setlist pages for one artist (newest first).

    Stops early when the API reports fewer setlists than the next page would need.
    """
    pages = max(1, min(SETLISTFM_MAX_PAGES, int(pages)))
    payloads: list[dict[str, Any]] = []
    for page in range(1, pages + 1):
        payload = fetch_setlist_page(
            api_key, artist_mbid, page, timeout_seconds=timeout_seconds, use_cache=use_cache
        )
        if payload is None:
            break
        payloads.append(payload)
        rows = payload.get("setlist") or []
        total = _optional_int(payload.get("total"))
        per_page = _optional_int(payload.get("itemsPerPage")) or len(rows)
        if not rows or (total is not None and per_page and page * per_page >= total):
            break
    return payloads


def _optional_int(value: Any) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _event_date(value: Any) -> date | None:
    try:
        return datetime.strptime(str(value or "").strip(), "%d-%m-%Y").date()
    except ValueError:
        return None


def _setlist_url(value: Any) -> str | None:
    """Keep only https links to setlist.fm so the admin page never renders other schemes."""
    text = str(value or "").strip()
    parsed = urlparse(text)
    if parsed.scheme == "https" and parsed.hostname in SETLISTFM_WEB_HOSTS:
        return text
    return None


def is_medley(name: str, info: Any = None) -> bool:
    """Medleys and snippets name several songs or a fragment; they never resolve to one recording."""
    return " / " in name or bool(_MEDLEY_INFO.search(str(info or "")))


def _iter_songs(setlist: dict[str, Any]) -> Iterable[dict[str, Any]]:
    sets = setlist.get("sets")
    blocks = sets.get("set") if isinstance(sets, dict) else None
    if isinstance(blocks, dict):
        blocks = [blocks]
    for block in blocks if isinstance(blocks, list) else []:
        songs = block.get("song") if isinstance(block, dict) else None
        if isinstance(songs, dict):
            songs = [songs]
        for song in songs if isinstance(songs, list) else []:
            if isinstance(song, dict):
                yield song


def parse_setlists(payloads: Any, artist_mbid: str | None = None) -> dict[str, Any]:
    """Aggregate setlist.fm pages into per-song live-staple rows.

    Args:
        payloads: One decoded setlist.fm page or a list of pages.
        artist_mbid: The source artist, used when a setlist omits ``artist.mbid``.

    Returns:
        ``{"artist": {...}, "setlists_scanned": int, "skipped": {...}, "rows": [...]}``.
        Rows are ranked by play count (distinct setlists), then most recent play.
        Tape songs (intro/outro music from a tape) and empty names are skipped.

    Raises:
        SetlistfmError: ``schema_drift`` when no page has a ``setlist`` list.
    """
    pages = payloads if isinstance(payloads, list) else [payloads]
    if not pages or not all(
        isinstance(page, dict) and isinstance(page.get("setlist", []), list) for page in pages
    ):
        raise SetlistfmError("schema_drift", "setlist.fm response has no setlist list.")
    if not any("setlist" in page for page in pages):
        raise SetlistfmError("schema_drift", "setlist.fm response has no setlist list.")

    source_mbid = valid_mbid(artist_mbid)
    if not source_mbid:
        # Manually supplied pages: take the artist MBID from any setlist that has one, so
        # setlists that omit it still aggregate under the same song identity.
        source_mbid = next(
            (
                valid_mbid(setlist["artist"].get("mbid"))
                for page in pages
                for setlist in page.get("setlist") or []
                if isinstance(setlist, dict)
                and isinstance(setlist.get("artist"), dict)
                and valid_mbid(setlist["artist"].get("mbid"))
            ),
            None,
        )
    source_artist = {"mbid": source_mbid, "name": None}
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    seen_setlists: set[str] = set()
    skipped = {"tape": 0, "empty": 0}
    for page in pages:
        for setlist in page.get("setlist") or []:
            if not isinstance(setlist, dict):
                continue
            setlist_id = str(setlist.get("id") or setlist.get("url") or id(setlist))
            if setlist_id in seen_setlists:
                continue
            seen_setlists.add(setlist_id)
            artist = setlist.get("artist") if isinstance(setlist.get("artist"), dict) else {}
            performer_name = str(artist.get("name") or "").strip()
            performer_mbid = valid_mbid(artist.get("mbid")) or source_mbid
            if performer_name and not source_artist["name"]:
                source_artist["name"] = performer_name
            if performer_mbid and not source_artist["mbid"]:
                source_artist["mbid"] = performer_mbid
            played_on = _event_date(setlist.get("eventDate"))
            url = _setlist_url(setlist.get("url"))
            venue = setlist.get("venue") if isinstance(setlist.get("venue"), dict) else {}
            city = venue.get("city") if isinstance(venue.get("city"), dict) else {}
            country = city.get("country") if isinstance(city.get("country"), dict) else {}
            country_code = str(country.get("code") or "").strip().upper()
            counted_here: set[tuple[str, str]] = set()
            for song in _iter_songs(setlist):
                if song.get("tape") is True:
                    skipped["tape"] += 1
                    continue
                name = re.sub(r"\s+", " ", str(song.get("name") or "")).strip()
                if not name:
                    skipped["empty"] += 1
                    continue
                cover = song.get("cover") if isinstance(song.get("cover"), dict) else None
                if cover:
                    artist_name = str(cover.get("name") or "").strip()
                    song_artist_mbid = valid_mbid(cover.get("mbid"))
                else:
                    artist_name = performer_name
                    song_artist_mbid = performer_mbid
                artist_identity = song_artist_mbid or fold_identity(artist_name)
                key = (artist_identity, title_identity(name) or fold_identity(name))
                row = rows.get(key)
                if row is None:
                    row = rows[key] = {
                        "title": name,
                        "artist": artist_name,
                        "artist_mbid": song_artist_mbid,
                        "performer": performer_name,
                        "performer_mbid": performer_mbid,
                        "is_cover": bool(cover),
                        "is_medley": False,
                        "play_count": 0,
                        "last_played": None,
                        "example_setlists": [],
                        "countries": set(),
                        "song_key": f"{artist_identity}:{key[1]}",
                        "_examples": [],
                    }
                row["is_medley"] = row["is_medley"] or is_medley(name, song.get("info"))
                if key in counted_here:
                    continue
                counted_here.add(key)
                row["play_count"] += 1
                if played_on and (row["last_played"] is None or played_on > row["last_played"]):
                    row["last_played"] = played_on
                if country_code and re.fullmatch(r"[A-Z]{2}", country_code):
                    row["countries"].add(country_code)
                if url:
                    row["_examples"].append((played_on or date.min, url))

    ranked = sorted(
        rows.values(),
        key=lambda row: (
            -row["play_count"],
            -(row["last_played"] or date.min).toordinal(),
            row["title"].casefold(),
        ),
    )
    result_rows = []
    for rank, row in enumerate(ranked, start=1):
        examples = []
        for _played, url in sorted(row.pop("_examples"), key=lambda item: item[0], reverse=True):
            if url not in examples:
                examples.append(url)
        row["example_setlists"] = examples[:SETLISTFM_MAX_EXAMPLE_SETLISTS]
        row["countries"] = sorted(row["countries"])
        row["last_played"] = row["last_played"].isoformat() if row["last_played"] else None
        row["rank"] = rank
        result_rows.append(row)
    return {
        "artist": source_artist,
        "setlists_scanned": len(seen_setlists),
        "skipped": skipped,
        "rows": result_rows,
    }
