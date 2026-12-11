"""Tests for the curated evergreen artist list that seeds setlist.fm sources."""

import os
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-testing-only")
os.environ.setdefault("AUTOMATION_TOKEN", "test-automation-token-for-testing")

from musicround.helpers import lastfm_charts, setlistfm_artists  # noqa: E402
from musicround.models import SeedSource, SystemSetting, db  # noqa: E402
from musicround.services import automation  # noqa: E402

QUEEN_MBID = "0383dadf-2a4e-4d10-a46a-e9e041da8eb3"
OTHER_MBID = "11111111-2222-3333-4444-555555555555"


def _fake_mb(artist_list):
    class _Client:
        def search_artists(self, artist, limit):
            return {"artist-list": artist_list}

    return _Client()


class TestCuratedList:
    def test_lists_are_merged_and_deduplicated(self):
        artists = setlistfm_artists.curated_artists()
        names = [artist["name"] for artist in artists]
        assert len(names) == len(set(names))
        assert len(setlistfm_artists.ROLLING_STONE_GREATEST) == 99
        assert len(setlistfm_artists.BEST_SELLING_ARTISTS) == 100
        beatles = next(artist for artist in artists if artist["name"] == "The Beatles")
        assert beatles["lists"] == "rolling-stone,best-selling"
        assert "Phil Spector" not in names
        assert "R. Kelly" not in names
        assert all(artist["type"] in {"Person", "Group"} for artist in artists)


class TestMusicbrainzFindArtist:
    def test_exact_match_narrowed_by_type_and_country(self):
        artists = [
            {"id": OTHER_MBID, "name": "Queen", "type": "Group", "country": "US", "ext:score": "100"},
            {"id": QUEEN_MBID, "name": "Queen", "type": "Group", "country": "GB", "ext:score": "100"},
        ]
        with patch.object(lastfm_charts, "_musicbrainz", return_value=_fake_mb(artists)):
            assert lastfm_charts.musicbrainz_find_artist("Queen", "Group", "GB") == QUEEN_MBID

    def test_tie_without_filter_is_ambiguous(self):
        artists = [
            {"id": OTHER_MBID, "name": "Queen", "type": "Group", "ext:score": "100"},
            {"id": QUEEN_MBID, "name": "Queen", "type": "Group", "ext:score": "100"},
        ]
        with patch.object(lastfm_charts, "_musicbrainz", return_value=_fake_mb(artists)):
            assert lastfm_charts.musicbrainz_find_artist("Queen") is None

    def test_alias_match_and_low_score_rejected(self):
        artists = [
            {"id": OTHER_MBID, "name": "2Pac", "type": "Person", "ext:score": "80"},
            {"id": QUEEN_MBID, "name": "浜崎あゆみ", "type": "Person", "country": "JP",
             "ext:score": "95", "alias-list": [{"alias": "Ayumi Hamasaki"}]},
        ]
        with patch.object(lastfm_charts, "_musicbrainz", return_value=_fake_mb(artists)):
            assert lastfm_charts.musicbrainz_find_artist("2Pac") is None
            assert lastfm_charts.musicbrainz_find_artist("Ayumi Hamasaki", "Person", "JP") == QUEEN_MBID

    def test_errors_return_none(self):
        class _Broken:
            def search_artists(self, artist, limit):
                raise RuntimeError("down")

        with patch.object(lastfm_charts, "_musicbrainz", return_value=_Broken()):
            assert lastfm_charts.musicbrainz_find_artist("Queen") is None


class TestSyncCuratedSources:
    ARTISTS = [
        {"name": "Queen", "type": "Group", "country": "GB", "lists": "rolling-stone"},
        {"name": "Unknown Act", "type": "Group", "country": "US", "lists": "best-selling"},
        {"name": "ABBA", "type": "Group", "country": "SE", "lists": "best-selling"},
    ]

    @staticmethod
    def _finder(name, artist_type=None, country=None):
        return {"Queen": QUEEN_MBID, "ABBA": OTHER_MBID}.get(name)

    def test_skips_without_key(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = None
            result = automation.sync_setlistfm_curated_artist_sources()
            assert result["status"] == "skipped"
            assert SeedSource.query.filter_by(provider="setlistfm").count() == 0

    def test_creates_weekly_sources_create_only_and_waits_a_week(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = "key"
            now = datetime(2026, 12, 11, 13, 0, 0)
            with patch("musicround.helpers.setlistfm_artists.curated_artists",
                       return_value=self.ARTISTS), \
                    patch.object(lastfm_charts, "musicbrainz_find_artist",
                                 side_effect=self._finder) as finder:
                first = automation.sync_setlistfm_curated_artist_sources(now=now)
                assert first["status"] == "synced"
                assert first["created"] == ["Queen", "ABBA"]
                assert first["unresolved"] == ["Unknown Act"]
                queen = SeedSource.query.filter_by(
                    name="setlist.fm live staples: Queen", provider="setlistfm"
                ).one()
                assert queen.url == (
                    f"https://api.setlist.fm/rest/1.0/artist/{QUEEN_MBID}/setlists?pages=3"
                )
                assert queen.cadence == "weekly"
                assert queen.source_type == "setlist"
                queen.active = False
                db.session.commit()

                again = automation.sync_setlistfm_curated_artist_sources(
                    now=now + timedelta(days=1)
                )
                assert again["reason"] == "not_due"

                finder.reset_mock()
                later = automation.sync_setlistfm_curated_artist_sources(
                    now=now + timedelta(days=8)
                )
                # Only the unresolved artist is looked up again; paused source untouched.
                assert [call.args[0] for call in finder.call_args_list] == ["Unknown Act"]
                assert later["created_count"] == 0
                assert db.session.get(SeedSource, queen.id).active is False

    def test_lookup_cap_finishes_over_several_runs(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = "key"
            now = datetime(2026, 12, 11, 13, 0, 0)
            with patch("musicround.helpers.setlistfm_artists.curated_artists",
                       return_value=self.ARTISTS), \
                    patch.object(lastfm_charts, "musicbrainz_find_artist",
                                 side_effect=self._finder):
                first = automation.sync_setlistfm_curated_artist_sources(now=now, max_lookups=1)
                assert first["status"] == "partial"
                assert SystemSetting.get(automation.SETLISTFM_CURATED_SETTING) is None
                second = automation.sync_setlistfm_curated_artist_sources(now=now, max_lookups=5)
                assert second["status"] == "synced"
                assert second["created"] == ["ABBA"]
