"""Find Apple (iTunes) 30 second previews for songs.

Apple previews are AAC files at roughly 256 kbps, which sound clearly better
in a round MP3 than Deezer's 128 kbps MP3 previews. The iTunes Search API is
public and needs no key: https://itunes.apple.com/search
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

import requests

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_PREVIEW_HOSTS = (".apple.com", ".mzstatic.com")

# Versions a quiz never wants unless the stored title asks for them. Such
# Apple results are rejected so the round falls back to Deezer, which plays
# the track the song was imported with (usually the studio version).
_UNWANTED_VERSION_WORDS = (
    "live",
    "in concert",
    "concert",
    "bbc",
    "session",
    "sessions",
    "karaoke",
    "remix",
    "remixes",
    "extended mix",
    "club mix",
    "dance mix",
    "dub mix",
    "instrumental",
    "cover",
    "tribute",
    "unplugged",
    "acoustic",
    "sped up",
    "slowed",
    "re-recorded",
    "rerecorded",
    "demo",
    "made famous",
    "originally performed",
    "alternate",
    "alternative",
    "outtake",
    "rehearsal",
)
# "... Version" labels that still mean the well-known recording.
_ALLOWED_VERSION_LABELS = ("single", "album", "radio", "original", "stereo", "mono", "lp", "7", "remastered", "remaster")
# Apple tracks this much longer or shorter than the stored song are a
# different recording (extended, edit, alternate take), not the one we want.
MAX_DURATION_DIFF_S = 30
_COMPILATION_WORDS = ("hits", "best of", "greatest", "collection", "compilation", "soundtrack", "various")


def _normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    text = text.casefold().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _core_title(value: Any) -> str:
    """Title without bracketed parts and feat./remaster suffixes."""
    text = re.sub(r"[\(\[].*?[\)\]]", " ", str(value or ""))
    text = re.split(r"\s+-\s+|\s+feat\.?\s+|\s+ft\.?\s+", text, flags=re.IGNORECASE)[0]
    return _normalize(text)


def _primary_artist(value: Any) -> str:
    text = re.split(
        r"\s+(?:feat\.?|ft\.?|featuring|with|x|vs\.?)\s+|,|&|\band\b",
        str(value or ""),
        flags=re.IGNORECASE,
    )[0]
    return _normalize(text)


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"\b{re.escape(word)}\b", text) is not None


def _title_extras(value: Any) -> str:
    """The bracketed and " - " suffix parts of a track name, normalized."""
    text = str(value or "")
    parts = re.findall(r"[\(\[](.*?)[\)\]]", text)
    dash = re.split(r"\s+-\s+", re.sub(r"[\(\[].*?[\)\]]", " ", text), maxsplit=1)
    if len(dash) > 1:
        parts.append(dash[1])
    return _normalize(" ".join(parts))


def _is_unwanted_variant(extras: str, wanted_extras: str) -> bool:
    """True for alternate takes and odd "... Version" labels in the title suffix."""
    if re.search(r"\b(?:take|takes)\b", extras) and not re.search(r"\btakes?\b", wanted_extras):
        return True
    for label in re.findall(r"\b([a-z0-9]+)\s+version\b", extras):
        if label not in _ALLOWED_VERSION_LABELS and not _has_word(wanted_extras, f"{label} version"):
            return True
    return False


def _is_apple_preview_url(url: Any) -> bool:
    match = re.match(r"^https://([^/]+)/", str(url or ""))
    return bool(match) and match.group(1).lower().endswith(ITUNES_PREVIEW_HOSTS)


def score_candidate(candidate: dict, *, artist: str, title: str, duration_ms: int | None = None) -> float | None:
    """Return a match score for an iTunes result, or None if it does not match."""
    if candidate.get("kind") not in (None, "song") or not _is_apple_preview_url(candidate.get("previewUrl")):
        return None

    wanted_title = _core_title(title)
    wanted_artist = _primary_artist(artist)
    found_title = _core_title(candidate.get("trackName"))
    found_artist = _normalize(candidate.get("artistName"))
    if not wanted_title or not wanted_artist:
        return None
    if found_title != wanted_title:
        return None
    if not _has_word(found_artist, wanted_artist) and _primary_artist(candidate.get("artistName")) != wanted_artist:
        return None

    score = 100.0
    full_wanted = _normalize(title)
    version_text = _normalize(f"{candidate.get('trackName')} {candidate.get('collectionName')}")
    for word in _UNWANTED_VERSION_WORDS:
        if _has_word(version_text, _normalize(word)) and not _has_word(full_wanted, _normalize(word)):
            return None
    if _is_unwanted_variant(_title_extras(candidate.get("trackName")), _title_extras(title)):
        return None
    if duration_ms and candidate.get("trackTimeMillis"):
        if abs(int(candidate["trackTimeMillis"]) - int(duration_ms)) / 1000 > MAX_DURATION_DIFF_S:
            return None
    if _normalize(candidate.get("artistName")) == wanted_artist:
        score += 10
    collection = _normalize(candidate.get("collectionName"))
    if any(_has_word(collection, word) for word in _COMPILATION_WORDS):
        score -= 10
    if candidate.get("collectionArtistName") and _normalize(candidate.get("collectionArtistName")) != found_artist:
        score -= 10
    if duration_ms and candidate.get("trackTimeMillis"):
        diff_s = abs(int(candidate["trackTimeMillis"]) - int(duration_ms)) / 1000
        score -= min(diff_s, 60) / 2
    # Earlier releases are more likely the original recording.
    release = str(candidate.get("releaseDate") or "")[:4]
    if release.isdigit():
        score -= (int(release) - 1900) / 100
    return score


def find_apple_preview(
    artist: str,
    title: str,
    *,
    duration_ms: int | None = None,
    country: str = "DE",
    timeout: float = 10,
    session: Any = None,
) -> dict | None:
    """Return the best matching iTunes result with a preview, or None."""
    if not artist or not title:
        return None
    http = session or requests
    term = f"{_primary_artist(artist)} {_core_title(title)}"
    response = http.get(
        ITUNES_SEARCH_URL,
        params={"term": term, "entity": "song", "media": "music", "country": country or "DE", "limit": 25},
        timeout=timeout,
    )
    response.raise_for_status()
    results = (response.json() or {}).get("results") or []
    best = None
    best_score = None
    for candidate in results:
        if not isinstance(candidate, dict):
            continue
        score = score_candidate(candidate, artist=artist, title=title, duration_ms=duration_ms)
        if score is not None and (best_score is None or score > best_score):
            best, best_score = candidate, score
    return best
