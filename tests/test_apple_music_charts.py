"""Tests for the Apple Music public chart feed seed source (issue #250)."""
import json
from unittest.mock import patch

import pytest

from musicround.models import SeedSourceCandidate
from musicround.services import automation

DE_FEED_URL = "https://rss.marketingtools.apple.com/api/v2/de/music/most-played/100/songs.json"


def _feed(rows, country="de"):
    return {
        "feed": {
            "title": "Top-Titel",
            "country": country,
            "updated": "Thu, 10 Dec 2026 23:41:02 +0000",
            "results": rows,
        }
    }


def _row(apple_id, name, artist, release="1994-11-01", genres=("Pop",)):
    return {
        "artistName": artist,
        "id": str(apple_id),
        "name": name,
        "releaseDate": release,
        "kind": "songs",
        "artistId": "91853",
        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/x/100x100bb.jpg",
        "genres": [{"genreId": "14", "name": g, "url": "https://itunes.apple.com/"} for g in genres],
        "url": f"https://music.apple.com/de/album/x/1?i={apple_id}",
    }


def _response(payload, content_type="application/json"):
    response = type("Response", (), {})()
    response.status_code = 200
    response.headers = {"content-type": content_type}
    response.text = payload if isinstance(payload, str) else json.dumps(payload)
    return response


def test_default_sources_cover_de_uk_us_with_verified_capability(app):
    apple = [
        d for d in automation.DEFAULT_SEED_SOURCE_DEFINITIONS
        if d["provider"] == "apple-music-chart"
    ]
    storefronts = {automation._apple_music_storefront(d["url"]) for d in apple}
    assert storefronts == {"de", "gb", "us"}
    with app.app_context():
        for definition in apple:
            capability = automation.seed_source_capability(definition["provider"], definition["url"])
            assert capability["refreshable"] is True
            assert capability["status"] == "verified"


@pytest.mark.parametrize(
    "url",
    [
        None,
        "http://rss.marketingtools.apple.com/api/v2/de/music/most-played/100/songs.json",
        "https://evil.example/api/v2/de/music/most-played/100/songs.json",
        "https://rss.marketingtools.apple.com/api/v2/de/music/top-free/100/apps.json",
    ],
)
def test_capability_rejects_non_feed_urls(app, url):
    with app.app_context():
        capability = automation.seed_source_capability("apple-music-chart", url)
    assert capability["refreshable"] is False
    assert capability["status"] == "unsupported"


def test_parser_keeps_apple_identity_year_genres_and_chart_band():
    rows = [_row(1000 + i, f"Song {i}", f"Artist {i}") for i in range(1, 13)]
    rows[0] = _row(1439640318, "All I Want for Christmas Is You", "Mariah Carey")
    candidates = automation._seed_source_candidates_from_apple_music_chart(_feed(rows), 100)

    first = candidates[0]
    assert first["title"] == "All I Want for Christmas Is You"
    assert first["artist"] == "Mariah Carey"
    assert first["apple_song_id"] == "1439640318"
    assert first["year"] == 1994
    assert first["genres"] == ["Pop"]
    assert first["storefront"] == "de"
    assert first["source_rank"] == 1
    assert first["needs_review"] is True
    assert "isrc_requires_resolution" in first["issues"]
    assert first["evidence_tags"] == ["source:apple-music-chart", "country:de", "chart:top-10"]
    assert candidates[11]["evidence_tags"][-1] == "chart:top-40"


def test_parser_respects_limit_and_skips_rows_without_numeric_id():
    rows = [
        _row("not-an-id", "Broken", "Nobody"),
        _row(1, "One", "A"),
        _row(2, "Two", "B"),
        _row(3, "Three", "C"),
    ]
    candidates = automation._seed_source_candidates_from_apple_music_chart(_feed(rows), 2)
    assert [c["apple_song_id"] for c in candidates] == ["1", "2"]


@pytest.mark.parametrize(
    "payload",
    [
        {"feed": {"country": "de"}},
        {"results": []},
        [],
        _feed([{"kind": "albums", "id": "1", "name": "X", "artistName": "Y"}]),
    ],
)
def test_parser_fails_closed_on_schema_drift(payload):
    with pytest.raises(automation.AutomationError, match="schema drift"):
        automation._seed_source_candidates_from_apple_music_chart(payload, 100)


def test_fetch_persists_review_only_candidates_keyed_by_apple_id(app):
    with app.app_context():
        source = automation.register_seed_source(
            name="Apple Music Top Songs DE",
            source_type="chart",
            provider="apple-music-chart",
            url=DE_FEED_URL,
        )["seed_source"]
        payload = _feed([_row(1439640318, "All I Want for Christmas Is You", "Mariah Carey")])
        with patch(
            "musicround.services.automation.requests.get", return_value=_response(payload)
        ) as mock_get:
            result = automation.fetch_seed_source_candidates(source["id"])
            # A second read of the same chart updates instead of duplicating.
            automation.fetch_seed_source_candidates(source["id"])

        mock_get.assert_called_with(DE_FEED_URL, timeout=20.0, headers=mock_get.call_args.kwargs["headers"])
        assert result["count"] == 1
        assert result["run"]["status"] == "partial"
        stored = SeedSourceCandidate.query.filter_by(seed_source_id=source["id"]).all()
        assert len(stored) == 1
        assert stored[0].external_key == "apple_song_id:1439640318"
        assert stored[0].year == 1994
        assert stored[0].review_status == "pending"


def test_fetch_rejects_html_challenge_page(app):
    with app.app_context():
        source = automation.register_seed_source(
            name="Apple Music Top Songs DE",
            source_type="chart",
            provider="apple-music-chart",
            url=DE_FEED_URL,
        )["seed_source"]
        challenge = _response("<html><body>Please verify you are human</body></html>", "text/html")
        with patch("musicround.services.automation.requests.get", return_value=challenge):
            with pytest.raises(automation.AutomationError, match="verified HTML parser"):
                automation.fetch_seed_source_candidates(source["id"])
        assert SeedSourceCandidate.query.filter_by(seed_source_id=source["id"]).count() == 0


def test_add_missing_default_sources_is_create_only_and_allowlisted(app):
    from musicround.models import SeedSource, db

    with app.app_context():
        first = automation.add_missing_default_seed_sources()
        assert first["created_count"] == 3
        assert {s["provider"] for s in first["sources"]} == {"apple-music-chart"}
        # Operator disables one source; a later run must not re-enable or duplicate it.
        uk = SeedSource.query.filter_by(name="Apple Music Top Songs UK").one()
        uk.active = False
        db.session.commit()
        second = automation.add_missing_default_seed_sources()
        assert second["created_count"] == 0
        assert SeedSource.query.filter_by(provider="apple-music-chart").count() == 3
        assert SeedSource.query.filter_by(name="Apple Music Top Songs UK").one().active is False
        # Providers outside the allowlist are never created here.
        assert SeedSource.query.filter_by(provider="billboard").count() == 0


def test_signal_tags_use_storefront_country_and_rank_band(app):
    from musicround.models import Song, db

    with app.app_context():
        source_id = automation.register_seed_source(
            name="Apple Music Top Songs UK",
            source_type="chart",
            provider="apple-music-chart",
            url=DE_FEED_URL.replace("/de/", "/gb/"),
        )["seed_source"]["id"]
        payload = automation._seed_source_candidates_from_apple_music_chart(
            _feed([_row(42, "Song", "Artist", release="1985-05-01")], country="gb"), 10
        )
        source = db.session.get(automation.SeedSource, source_id)
        automation.persist_seed_source_candidates(source, None, payload)
        candidate = SeedSourceCandidate.query.filter_by(seed_source_id=source_id).one()
        song = Song(title="Song", artist="Artist", year=1985)
        tags = automation._candidate_signal_tags(candidate, song)
    assert {"source:apple-music-chart", "country:gb", "chart:top-10", "decade:1980s"} <= set(tags)
