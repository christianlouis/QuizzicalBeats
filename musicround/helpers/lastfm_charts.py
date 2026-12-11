"""Bounded, cached client for Last.fm chart signals used as review-only seed sources.

Only the official Last.fm web service (https://www.last.fm/api) is used. No web pages
are scraped. Every read is one bounded API call (``limit`` <= ``LASTFM_MAX_LIMIT``),
cached in-process, throttled to at most one request per ``LASTFM_MIN_REQUEST_INTERVAL``
seconds and retried with exponential backoff only for transient failures.

Last.fm listener counts are a discovery signal. They are never used as the catalog's
normalized 0-100 popularity; callers store them as the raw ``source_score``.
"""

from __future__ import annotations

import re
import time
import unicodedata
from threading import RLock
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

LASTFM_API_ROOT = "https://ws.audioscrobbler.com/2.0/"
LASTFM_API_HOSTS = {"ws.audioscrobbler.com"}
LASTFM_MAX_LIMIT = 200
LASTFM_DEFAULT_LIMIT = 100
LASTFM_MAX_ATTEMPTS = 3
LASTFM_BACKOFF_SECONDS = 2.0
LASTFM_MIN_REQUEST_INTERVAL = 1.0
LASTFM_CACHE_TTL_SECONDS = 1800.0
LASTFM_CACHE_MAX_ENTRIES = 32
LASTFM_USER_AGENT = "QuizzicalBeats/1.0 (+https://github.com/christianlouis/QuizzicalBeats)"

LASTFM_CHART_METHODS = {"chart.gettoptracks", "tag.gettoptracks"}

# Curated genre/decade tags. Free-form Last.fm user tags ("seen live", "favorites",
# "awesome") are noise for quiz planning and are never read or attached to songs.
LASTFM_ALLOWED_TAGS = frozenset(
    {
        "50s",
        "60s",
        "70s",
        "80s",
        "90s",
        "00s",
        "10s",
        "blues",
        "classic rock",
        "country",
        "dance",
        "disco",
        "electronic",
        "folk",
        "funk",
        "german",
        "grunge",
        "hard rock",
        "heavy metal",
        "hip-hop",
        "indie",
        "jazz",
        "metal",
        "new wave",
        "pop",
        "punk",
        "rap",
        "reggae",
        "rnb",
        "rock",
        "schlager",
        "soul",
        "soundtrack",
    }
)

# Last.fm error codes: https://www.last.fm/api/errorcodes
_ACCESS_DENIED_CODES = {4, 9, 10, 14, 26}
_TRANSIENT_CODES = {8, 11, 16, 29}

_MBID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REMASTER_PATTERN = re.compile(
    r"\s*(?:"
    r"[-–—]\s*(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+(?:version|\d{4}))?"
    r"|[(\[]\s*(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+(?:version|\d{4}))?\s*[)\]]"
    r")\s*$",
    flags=re.IGNORECASE,
)

_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_LOCK = RLock()
_LAST_REQUEST_AT = 0.0
_sleep = time.sleep
_monotonic = time.monotonic


class LastfmChartError(Exception):
    """A Last.fm read failed in a way operators must be able to tell apart.

    Attributes:
        kind: One of ``missing_key``, ``invalid_source``, ``access_denied``,
            ``rate_limited``, ``unavailable`` or ``schema_drift``.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def clear_cache() -> None:
    """Drop cached Last.fm responses (used by tests and manual re-reads)."""
    global _LAST_REQUEST_AT  # pylint: disable=global-statement
    with _LOCK:
        _CACHE.clear()
        _LAST_REQUEST_AT = 0.0


def normalize_tag(value: Any) -> str:
    """Return the canonical lower-case form of a Last.fm tag."""
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


def parse_lastfm_source_url(url: str | None) -> dict[str, Any]:
    """Validate a seed-source URL and return the chart it describes.

    The URL names the API method, tag and limit only. The API key is never stored
    in the URL; it is injected from ``LASTFM_API_KEY`` at request time.

    Raises:
        LastfmChartError: ``invalid_source`` for unsupported hosts, methods,
            non-allowlisted tags or an embedded API key.
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in LASTFM_API_HOSTS:
        raise LastfmChartError("invalid_source", "Last.fm sources must use the official API host.")
    query = {key.casefold(): values[-1] for key, values in parse_qs(parsed.query).items()}
    if "api_key" in query:
        raise LastfmChartError(
            "invalid_source", "Do not store the Last.fm API key in the source URL."
        )
    method = (query.get("method") or "").strip().casefold()
    if method not in LASTFM_CHART_METHODS:
        raise LastfmChartError(
            "invalid_source",
            "Last.fm sources support chart.gettoptracks and tag.gettoptracks only.",
        )
    tag = None
    if method == "tag.gettoptracks":
        tag = normalize_tag(query.get("tag"))
        if tag not in LASTFM_ALLOWED_TAGS:
            raise LastfmChartError(
                "invalid_source", "This Last.fm tag is not on the curated allowlist."
            )
    try:
        limit = int(query.get("limit") or LASTFM_DEFAULT_LIMIT)
    except ValueError:
        limit = LASTFM_DEFAULT_LIMIT
    return {"method": method, "tag": tag, "limit": max(1, min(LASTFM_MAX_LIMIT, limit))}


def _throttle() -> None:
    global _LAST_REQUEST_AT  # pylint: disable=global-statement
    wait = LASTFM_MIN_REQUEST_INTERVAL - (_monotonic() - _LAST_REQUEST_AT)
    if _LAST_REQUEST_AT and wait > 0:
        _sleep(wait)
    _LAST_REQUEST_AT = _monotonic()


def _error_from_payload(payload: dict[str, Any]) -> LastfmChartError:
    try:
        code = int(payload.get("error"))
    except (TypeError, ValueError):
        code = 0
    if code in _ACCESS_DENIED_CODES:
        return LastfmChartError(
            "access_denied", f"Last.fm denied access (error {code}). Check LASTFM_API_KEY."
        )
    if code == 29:
        return LastfmChartError("rate_limited", "Last.fm rate limit exceeded (error 29).")
    if code in _TRANSIENT_CODES:
        return LastfmChartError(
            "unavailable", f"Last.fm is temporarily unavailable (error {code})."
        )
    if code == 6:
        return LastfmChartError(
            "invalid_source", "Last.fm rejected the chart parameters (error 6)."
        )
    return LastfmChartError("schema_drift", f"Last.fm returned an unexpected error (error {code}).")


def fetch_lastfm_chart(
    api_key: str | None,
    method: str,
    tag: str | None = None,
    limit: int = LASTFM_DEFAULT_LIMIT,
    timeout_seconds: float = 20.0,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Fetch one Last.fm chart page with caching, throttling and bounded retries.

    Args:
        api_key: The configured Last.fm API key.
        method: ``chart.gettoptracks`` or ``tag.gettoptracks``.
        tag: Allowlisted tag for ``tag.gettoptracks``.
        limit: Number of tracks, clamped to ``LASTFM_MAX_LIMIT``.
        timeout_seconds: Per-request timeout.
        use_cache: Reuse a response younger than ``LASTFM_CACHE_TTL_SECONDS``.

    Returns:
        The decoded JSON payload.

    Raises:
        LastfmChartError: With a ``kind`` describing the failure. Messages never
            include the API key or the provider response body.
    """
    if not api_key:
        raise LastfmChartError("missing_key", "LASTFM_API_KEY is not configured.")
    method = (method or "").casefold()
    if method not in LASTFM_CHART_METHODS:
        raise LastfmChartError("invalid_source", "Unsupported Last.fm chart method.")
    if method == "tag.gettoptracks" and normalize_tag(tag) not in LASTFM_ALLOWED_TAGS:
        raise LastfmChartError(
            "invalid_source", "This Last.fm tag is not on the curated allowlist."
        )
    limit = max(1, min(LASTFM_MAX_LIMIT, int(limit)))
    cache_key = (method, normalize_tag(tag) if tag else None, limit)
    with _LOCK:
        cached = _CACHE.get(cache_key)
        if use_cache and cached and _monotonic() - cached[0] < LASTFM_CACHE_TTL_SECONDS:
            return cached[1]

        params: dict[str, Any] = {
            "method": method,
            "api_key": api_key,
            "format": "json",
            "limit": limit,
            "page": 1,
        }
        if method == "tag.gettoptracks":
            params["tag"] = normalize_tag(tag)

        last_error: LastfmChartError | None = None
        for attempt in range(LASTFM_MAX_ATTEMPTS):
            if attempt:
                _sleep(LASTFM_BACKOFF_SECONDS * (2 ** (attempt - 1)))
            _throttle()
            try:
                response = requests.get(
                    LASTFM_API_ROOT,
                    params=params,
                    timeout=timeout_seconds,
                    headers={"Accept": "application/json", "User-Agent": LASTFM_USER_AGENT},
                )
            except requests.RequestException:
                last_error = LastfmChartError("unavailable", "Last.fm could not be reached.")
                continue
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("error") is not None:
                last_error = _error_from_payload(payload)
            elif response.status_code == 429:
                last_error = LastfmChartError(
                    "rate_limited", "Last.fm rate limit exceeded (HTTP 429)."
                )
            elif response.status_code in {401, 403}:
                last_error = LastfmChartError(
                    "access_denied", f"Last.fm denied access (HTTP {response.status_code})."
                )
            elif response.status_code >= 500:
                last_error = LastfmChartError(
                    "unavailable",
                    f"Last.fm is temporarily unavailable (HTTP {response.status_code}).",
                )
            elif response.status_code >= 400:
                last_error = LastfmChartError(
                    "invalid_source", f"Last.fm rejected the request (HTTP {response.status_code})."
                )
            elif not isinstance(payload, dict):
                raise LastfmChartError("schema_drift", "Last.fm returned a non-JSON response.")
            else:
                _CACHE[cache_key] = (_monotonic(), payload)
                while len(_CACHE) > LASTFM_CACHE_MAX_ENTRIES:
                    _CACHE.pop(min(_CACHE, key=lambda key: _CACHE[key][0]))
                return payload
            if last_error.kind not in {"rate_limited", "unavailable"}:
                raise last_error
        raise last_error or LastfmChartError("unavailable", "Last.fm could not be reached.")


def _optional_int(value: Any) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _lastfm_url(value: Any) -> str | None:
    """Keep only https links to last.fm so the admin page never renders other schemes."""
    text = str(value or "").strip()
    parsed = urlparse(text)
    if parsed.scheme == "https" and parsed.hostname in {"www.last.fm", "last.fm"}:
        return text
    return None


def valid_mbid(value: Any) -> str | None:
    """Return a lower-case MusicBrainz ID, or None for empty/malformed values."""
    text = str(value or "").strip().casefold()
    return text if _MBID_PATTERN.match(text) else None


def parse_lastfm_tracks(payload: Any, limit: int, tag: str | None = None) -> dict[str, Any]:
    """Parse a chart.getTopTracks or tag.getTopTracks payload into evidence rows.

    Args:
        payload: Decoded Last.fm JSON.
        limit: Maximum number of rows to return.
        tag: Tag the source was configured with; falls back to the payload's
            ``@attr.tag`` for manually supplied fixtures.

    Returns:
        ``{"tag": str | None, "tag_allowed": bool, "rows": [...]}``. Each row has
        title, artist, rank, listeners, playcount, duration, URLs and MBIDs.

    Raises:
        LastfmChartError: ``schema_drift`` when the expected structure is missing.
    """
    if isinstance(payload, dict) and payload.get("error") is not None:
        raise _error_from_payload(payload)
    tracks = payload.get("tracks") if isinstance(payload, dict) else None
    if not isinstance(tracks, dict) or "track" not in tracks:
        raise LastfmChartError("schema_drift", "Last.fm response has no tracks.track list.")
    rows = tracks.get("track")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise LastfmChartError("schema_drift", "Last.fm tracks.track is not a list.")
    attr = tracks.get("@attr") if isinstance(tracks.get("@attr"), dict) else {}
    tag_name = normalize_tag(tag or attr.get("tag")) or None

    parsed_rows = []
    for index, row in enumerate(rows, start=1):
        if len(parsed_rows) >= limit:
            break
        if not isinstance(row, dict):
            continue
        artist = row.get("artist") if isinstance(row.get("artist"), dict) else {}
        row_attr = row.get("@attr") if isinstance(row.get("@attr"), dict) else {}
        title = str(row.get("name") or "").strip()
        artist_name = str(artist.get("name") or artist.get("#text") or "").strip()
        if not title and not artist_name:
            continue
        duration = _optional_int(row.get("duration"))
        parsed_rows.append(
            {
                "title": title,
                "artist": artist_name,
                "rank": _optional_int(row_attr.get("rank")) or index,
                "listeners": _optional_int(row.get("listeners")),
                "playcount": _optional_int(row.get("playcount")),
                "duration_seconds": duration if duration else None,
                "url": _lastfm_url(row.get("url")),
                "track_mbid": valid_mbid(row.get("mbid")),
                "artist_mbid": valid_mbid(artist.get("mbid")),
                "artist_url": _lastfm_url(artist.get("url")),
            }
        )
    return {
        "tag": tag_name,
        "tag_allowed": tag_name is None or tag_name in LASTFM_ALLOWED_TAGS,
        "rows": parsed_rows,
    }


def fold_identity(value: Any) -> str:
    """Accent-fold and strip punctuation for conservative name comparisons."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def title_identity(value: Any) -> str:
    """Compare titles with remaster suffixes removed, but keep live/remix/edit markers."""
    return fold_identity(_REMASTER_PATTERN.sub("", str(value or "")).strip())


def base_title(value: Any) -> str:
    """Return the title without a trailing remaster marker, for provider searches."""
    return _REMASTER_PATTERN.sub("", str(value or "")).strip()


def _musicbrainz():
    import musicbrainzngs  # pylint: disable=import-outside-toplevel

    from musicround.version import VERSION_INFO  # pylint: disable=import-outside-toplevel

    # musicbrainzngs enforces MusicBrainz's one-request-per-second limit itself.
    musicbrainzngs.set_useragent(
        "QuizzicalBeats",
        VERSION_INFO["version"],
        "https://github.com/christianlouis/QuizzicalBeats",
    )
    return musicbrainzngs


def musicbrainz_recording(recording_mbid: str) -> dict[str, Any] | None:
    """Look up ISRCs and credited artist names for one MusicBrainz recording.

    Returns None when the recording does not exist or MusicBrainz is unreachable.
    """
    mbid = valid_mbid(recording_mbid)
    if not mbid:
        return None
    try:
        result = _musicbrainz().get_recording_by_id(mbid, includes=["isrcs", "artists"])
    except Exception:  # pylint: disable=broad-except
        return None
    recording = result.get("recording") if isinstance(result, dict) else None
    if not isinstance(recording, dict):
        return None
    artist_names = []
    for credit in recording.get("artist-credit") or []:
        if not isinstance(credit, dict):
            continue
        artist = credit.get("artist") if isinstance(credit.get("artist"), dict) else {}
        for name in (credit.get("name"), artist.get("name")):
            if name and name not in artist_names:
                artist_names.append(str(name))
    return {
        "id": mbid,
        "title": str(recording.get("title") or ""),
        "isrcs": [str(isrc).strip().upper() for isrc in recording.get("isrc-list") or [] if isrc][
            :5
        ],
        "artist_names": artist_names,
        "length_seconds": (_optional_int(recording.get("length")) or 0) // 1000 or None,
    }


def musicbrainz_artist_aliases(artist_mbid: str) -> list[str]:
    """Return an artist's MusicBrainz name, sort name and aliases (bounded to 25)."""
    mbid = valid_mbid(artist_mbid)
    if not mbid:
        return []
    try:
        result = _musicbrainz().get_artist_by_id(mbid, includes=["aliases"])
    except Exception:  # pylint: disable=broad-except
        return []
    artist = result.get("artist") if isinstance(result, dict) else None
    if not isinstance(artist, dict):
        return []
    names = [artist.get("name"), artist.get("sort-name")]
    names.extend(
        alias.get("alias") for alias in artist.get("alias-list") or [] if isinstance(alias, dict)
    )
    unique: list[str] = []
    for name in names:
        if name and str(name) not in unique:
            unique.append(str(name))
    return unique[:25]


def musicbrainz_find_artist(
    name: str,
    artist_type: str | None = None,
    country: str | None = None,
) -> str | None:
    """Return the MBID of the artist whose name matches exactly, or None.

    Only exact (accent/punctuation-folded) name or alias matches with a search score
    of at least 90 count. ``artist_type`` ("Person"/"Group") and ``country`` (ISO code)
    narrow homonyms such as the many bands called "Queen". Ambiguity returns None.
    """
    wanted = fold_identity(name)
    if not wanted:
        return None
    try:
        result = _musicbrainz().search_artists(artist=name, limit=10)
    except Exception:  # pylint: disable=broad-except
        return None
    matches = []
    for artist in (result or {}).get("artist-list") or []:
        if not isinstance(artist, dict):
            continue
        try:
            score = int(artist.get("ext:score") or 0)
        except (TypeError, ValueError):
            score = 0
        names = [artist.get("name"), artist.get("sort-name")]
        names.extend(
            alias.get("alias") for alias in artist.get("alias-list") or [] if isinstance(alias, dict)
        )
        if score < 90 or wanted not in {fold_identity(item) for item in names if item}:
            continue
        if artist_type and str(artist.get("type") or "").casefold() != artist_type.casefold():
            continue
        if country and str(artist.get("country") or "").upper() != country.upper():
            continue
        mbid = valid_mbid(artist.get("id"))
        if mbid:
            matches.append((score, mbid))
    if not matches:
        return None
    matches.sort(reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None
    return matches[0][1]
