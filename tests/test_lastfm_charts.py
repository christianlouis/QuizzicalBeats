"""Fixture-backed tests for the Last.fm chart source adapter (#251).

No test talks to the real Last.fm, MusicBrainz or Deezer APIs: HTTP calls are
replaced by recorded-shape JSON fixtures or fakes.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-testing-only")
os.environ.setdefault("AUTOMATION_TOKEN", "test-automation-token-for-testing")

from musicround.helpers import lastfm_charts  # noqa: E402
from musicround.models import SeedSource, SeedSourceCandidate, SeedSourceRun, Song, db  # noqa: E402
from musicround.services import automation  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "lastfm"
API_KEY = "fixture-lastfm-key-must-not-leak"
GLOBAL_URL = "https://ws.audioscrobbler.com/2.0/?method=chart.gettoptracks&limit=100"
ROCK_URL = "https://ws.audioscrobbler.com/2.0/?method=tag.gettoptracks&tag=rock&limit=50"


def _fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}

    def json(self):
        return json.loads(self.text)


@pytest.fixture(autouse=True)
def _isolated_lastfm_client():
    lastfm_charts.clear_cache()
    with patch.object(lastfm_charts, "_sleep") as sleep:
        yield sleep
    lastfm_charts.clear_cache()


class TestSourceUrl:
    def test_global_and_tag_urls_are_parsed_and_bounded(self):
        assert lastfm_charts.parse_lastfm_source_url(GLOBAL_URL) == {
            "method": "chart.gettoptracks",
            "tag": None,
            "limit": 100,
        }
        assert lastfm_charts.parse_lastfm_source_url(ROCK_URL)["tag"] == "rock"
        huge = GLOBAL_URL.replace("limit=100", "limit=5000")
        assert (
            lastfm_charts.parse_lastfm_source_url(huge)["limit"] == lastfm_charts.LASTFM_MAX_LIMIT
        )

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.last.fm/charts",
            "http://ws.audioscrobbler.com/2.0/?method=chart.gettoptracks",
            "https://ws.audioscrobbler.com/2.0/?method=track.search&track=x",
            "https://ws.audioscrobbler.com/2.0/?method=tag.gettoptracks&tag=seen%20live",
            "https://ws.audioscrobbler.com/2.0/?method=chart.gettoptracks&api_key=abc",
        ],
    )
    def test_unsupported_hosts_methods_noisy_tags_and_embedded_keys_are_rejected(self, url):
        with pytest.raises(lastfm_charts.LastfmChartError) as exc_info:
            lastfm_charts.parse_lastfm_source_url(url)
        assert exc_info.value.kind == "invalid_source"


class TestFetch:
    def test_successful_read_is_cached_and_sends_key_only_as_param(self):
        with patch.object(
            lastfm_charts.requests,
            "get",
            return_value=FakeResponse(_fixture("chart_gettoptracks.json")),
        ) as get:
            first = lastfm_charts.fetch_lastfm_chart(API_KEY, "chart.gettoptracks", limit=3)
            second = lastfm_charts.fetch_lastfm_chart(API_KEY, "chart.gettoptracks", limit=3)

        assert first is second
        get.assert_called_once()
        _args, kwargs = get.call_args
        assert kwargs["params"]["api_key"] == API_KEY
        assert kwargs["params"]["limit"] == 3
        assert kwargs["timeout"] == 20.0
        assert "QuizzicalBeats" in kwargs["headers"]["User-Agent"]

    def test_missing_key_fails_before_any_request(self):
        with patch.object(lastfm_charts.requests, "get") as get:
            with pytest.raises(lastfm_charts.LastfmChartError) as exc_info:
                lastfm_charts.fetch_lastfm_chart("", "chart.gettoptracks")
        assert exc_info.value.kind == "missing_key"
        get.assert_not_called()

    def test_invalid_key_is_access_denied_without_retry_or_key_leak(self):
        with patch.object(
            lastfm_charts.requests,
            "get",
            return_value=FakeResponse(_fixture("error_invalid_key.json"), status_code=403),
        ) as get:
            with pytest.raises(lastfm_charts.LastfmChartError) as exc_info:
                lastfm_charts.fetch_lastfm_chart(API_KEY, "chart.gettoptracks")
        assert exc_info.value.kind == "access_denied"
        assert API_KEY not in str(exc_info.value)
        get.assert_called_once()

    def test_rate_limit_retries_with_backoff_then_fails(self, _isolated_lastfm_client):
        with patch.object(
            lastfm_charts.requests,
            "get",
            return_value=FakeResponse(_fixture("error_rate_limit.json"), status_code=429),
        ) as get:
            with pytest.raises(lastfm_charts.LastfmChartError) as exc_info:
                lastfm_charts.fetch_lastfm_chart(API_KEY, "chart.gettoptracks")
        assert exc_info.value.kind == "rate_limited"
        assert get.call_count == lastfm_charts.LASTFM_MAX_ATTEMPTS
        backoffs = [call.args[0] for call in _isolated_lastfm_client.call_args_list]
        assert lastfm_charts.LASTFM_BACKOFF_SECONDS in backoffs
        assert lastfm_charts.LASTFM_BACKOFF_SECONDS * 2 in backoffs

    def test_transient_server_error_recovers_on_retry(self):
        responses = [
            requests.ConnectionError("boom"),
            FakeResponse("Service Unavailable", status_code=503),
            FakeResponse(_fixture("tag_gettoptracks_rock.json")),
        ]
        with patch.object(lastfm_charts.requests, "get", side_effect=responses) as get:
            payload = lastfm_charts.fetch_lastfm_chart(API_KEY, "tag.gettoptracks", tag="Rock")
        assert payload["tracks"]["@attr"]["tag"] == "rock"
        assert get.call_count == 3
        assert get.call_args.kwargs["params"]["tag"] == "rock"

    def test_non_json_success_is_schema_drift(self):
        with patch.object(lastfm_charts.requests, "get", return_value=FakeResponse("<html>")):
            with pytest.raises(lastfm_charts.LastfmChartError) as exc_info:
                lastfm_charts.fetch_lastfm_chart(API_KEY, "chart.gettoptracks")
        assert exc_info.value.kind == "schema_drift"

    def test_tag_outside_allowlist_is_never_requested(self):
        with patch.object(lastfm_charts.requests, "get") as get:
            with pytest.raises(lastfm_charts.LastfmChartError):
                lastfm_charts.fetch_lastfm_chart(API_KEY, "tag.gettoptracks", tag="favorites")
        get.assert_not_called()


class TestParsing:
    def test_chart_rows_keep_listener_evidence_and_drop_bad_identifiers(self):
        parsed = lastfm_charts.parse_lastfm_tracks(
            json.loads(_fixture("chart_gettoptracks.json")), 10
        )
        queen, pink, beyonce = parsed["rows"]

        assert parsed["tag"] is None
        assert queen["rank"] == 1
        assert queen["listeners"] == 2345678
        assert queen["playcount"] == 41234567
        assert queen["track_mbid"] == "b1a9c0e9-d987-4042-ae91-78d6a3267d69"
        assert pink["track_mbid"] is None
        assert pink["duration_seconds"] is None
        assert pink["artist_mbid"] == "f4d5cc07-3bc9-4836-9b15-88a08359bc63"
        assert beyonce["track_mbid"] is None
        assert beyonce["url"] is None

    def test_single_track_object_and_schema_drift(self):
        payload = json.loads(_fixture("tag_gettoptracks_rock.json"))
        payload["tracks"]["track"] = payload["tracks"]["track"][0]
        parsed = lastfm_charts.parse_lastfm_tracks(payload, 10)
        assert parsed["tag"] == "rock"
        assert parsed["tag_allowed"] is True
        assert parsed["rows"][0]["listeners"] is None

        with pytest.raises(lastfm_charts.LastfmChartError) as exc_info:
            lastfm_charts.parse_lastfm_tracks({"toptracks": {}}, 10)
        assert exc_info.value.kind == "schema_drift"

    @pytest.mark.parametrize(
        "variant",
        [
            "Bohemian Rhapsody - Remastered 2011",
            "Bohemian Rhapsody (Remastered 2011)",
            "Bohemian Rhapsody - 2011 Remaster",
            "Bohemian Rhapsody [Remastered]",
        ],
    )
    def test_remaster_suffixes_compare_equal(self, variant):
        assert lastfm_charts.title_identity(variant) == lastfm_charts.title_identity(
            "Bohemian Rhapsody"
        )

    def test_live_and_remix_versions_stay_distinct(self):
        base = lastfm_charts.title_identity("Bohemian Rhapsody")
        assert lastfm_charts.title_identity("Bohemian Rhapsody - Live Aid") != base
        assert lastfm_charts.title_identity("Bohemian Rhapsody (Remix)") != base
        assert lastfm_charts.fold_identity("Beyoncé") == lastfm_charts.fold_identity("Beyonce")


def _lastfm_source(url=GLOBAL_URL, name="Last.fm Global Top Tracks"):
    return automation.register_seed_source(
        name=name,
        source_type="chart",
        provider="lastfm",
        url=url,
        cadence="weekly",
        active=True,
    )["seed_source"]


class TestFetchSeedSource:
    def test_fetch_persists_review_only_candidates_with_raw_score(self, app):
        with app.app_context():
            app.config["LASTFM_API_KEY"] = API_KEY
            source = _lastfm_source()
            with patch.object(
                lastfm_charts.requests,
                "get",
                return_value=FakeResponse(_fixture("chart_gettoptracks.json")),
            ) as get:
                result = automation.fetch_seed_source_candidates(source["id"], limit=10)

            get.assert_called_once()
            assert result["imported"] is False
            assert result["ready_for_import"] is False
            assert result["run"]["status"] == "partial"
            queen, pink, _beyonce = result["candidates"]
            assert queen["source_score"] == 2345678
            assert queen["popularity"] is None
            assert queen["lastfm_playcount"] == 41234567
            assert "missing_mbid" not in queen["issues"]
            assert "missing_mbid" in pink["issues"]
            assert pink["recording_mbid"] is None

            stored = SeedSourceCandidate.query.order_by(SeedSourceCandidate.source_rank).all()
            assert [candidate.review_status for candidate in stored] == ["pending"] * 3
            assert all(candidate.needs_review for candidate in stored)
            assert stored[0].source_evidence == {
                "lastfm_chart": "global",
                "lastfm_listeners": 2345678,
                "lastfm_playcount": 41234567,
                "lastfm_url": (
                    "https://www.last.fm/music/Queen/_/Bohemian+Rhapsody+-+Remastered+2011"
                ),
                "resolution_state": "pending",
            }
            assert Song.query.count() == 0
            for candidate in stored:
                assert API_KEY not in (candidate.raw_metadata or "")

    def test_tag_chart_records_allowlisted_tag_context(self, app):
        with app.app_context():
            app.config["LASTFM_API_KEY"] = API_KEY
            source = _lastfm_source(ROCK_URL, "Last.fm Top Tracks: rock")
            with patch.object(
                lastfm_charts.requests,
                "get",
                return_value=FakeResponse(_fixture("tag_gettoptracks_rock.json")),
            ) as get:
                result = automation.fetch_seed_source_candidates(source["id"], limit=100)

            assert get.call_args.kwargs["params"]["limit"] == 50
            candidate = result["candidates"][0]
            assert candidate["lastfm_tag"] == "rock"
            assert candidate["lastfm_chart"] == "tag"
            assert candidate["source_score"] is None
            assert "lastfm_tag_signal" in candidate["issues"]

    def test_missing_key_is_reported_without_network(self, app):
        with app.app_context():
            app.config["LASTFM_API_KEY"] = None
            source = _lastfm_source()
            with patch.object(lastfm_charts.requests, "get") as get:
                with pytest.raises(automation.AutomationError, match="LASTFM_API_KEY"):
                    automation.fetch_seed_source_candidates(source["id"])
            get.assert_not_called()
            assert SeedSourceRun.query.one().status == "failed"
            capability = automation.seed_source_capability("lastfm", GLOBAL_URL)
            assert capability["status"] == "needs_credentials"

    @pytest.mark.parametrize(
        ("fixture", "status", "expected_kind"),
        [
            ("error_invalid_key.json", 403, "access_denied"),
            ("error_rate_limit.json", 429, "rate_limited"),
        ],
    )
    def test_api_errors_are_distinguishable_in_run_log(self, app, fixture, status, expected_kind):
        with app.app_context():
            app.config["LASTFM_API_KEY"] = API_KEY
            source = _lastfm_source()
            with patch.object(
                lastfm_charts.requests, "get", return_value=FakeResponse(_fixture(fixture), status)
            ):
                with pytest.raises(automation.AutomationError):
                    automation.fetch_seed_source_candidates(source["id"])
            run = SeedSourceRun.query.one()
            assert run.status == "failed"
            assert run.error_message.startswith(f"Last.fm {expected_kind}:")
            assert API_KEY not in run.error_message
            assert SeedSourceCandidate.query.count() == 0

    def test_manual_fixture_text_uses_the_same_parser(self, app):
        with app.app_context():
            source = _lastfm_source()
            payload = json.loads(_fixture("tag_gettoptracks_rock.json"))
            payload["tracks"]["@attr"]["tag"] = "seen live"
            result = automation.fetch_seed_source_candidates(source["id"], text=json.dumps(payload))
            candidate = result["candidates"][0]
            assert candidate["lastfm_tag"] is None
            assert "lastfm_tag_not_allowlisted" in candidate["issues"]

    def test_defaults_are_paused_and_scheduled_refresh_stays_review_only(self, app):
        with app.app_context():
            automation.seed_default_seed_sources()
            lastfm_sources = SeedSource.query.filter_by(provider="lastfm").all()
            assert len(lastfm_sources) >= 2
            assert not any(source.active for source in lastfm_sources)
            for source in lastfm_sources:
                lastfm_charts.parse_lastfm_source_url(source.url)

            app.config["LASTFM_API_KEY"] = API_KEY
            SeedSource.query.update({SeedSource.active: False})
            global_source = SeedSource.query.filter_by(name="Last.fm Global Top Tracks").one()
            global_source.active = True
            db.session.commit()
            with patch.object(
                lastfm_charts.requests,
                "get",
                return_value=FakeResponse(_fixture("chart_gettoptracks.json")),
            ) as get:
                first = automation.refresh_due_seed_sources()
                second = automation.refresh_due_seed_sources()

            get.assert_called_once()
            assert first["processed_count"] == 1
            assert first["imported"] is False
            assert second["processed_count"] == 0
            assert {"source_id": global_source.id, "reason": "not_due"} in second["skipped"]
            assert Song.query.count() == 0


class FakeDeezer:
    def __init__(self, isrc_rows=None, search_rows=None, details=None):
        self.isrc_rows = isrc_rows or {}
        self.search_rows = search_rows or []
        self.details = details or {}
        self.queries = []

    def _make_request(self, endpoint):
        return self.isrc_rows.get(endpoint, {"error": {"code": 800}})

    def search_tracks(self, query, limit=10):
        self.queries.append(query)
        return self.search_rows

    def get_track(self, track_id):
        return self.details.get(track_id, {"error": {"code": 800}})


def _candidate(**overrides):
    source = SeedSource.query.filter_by(provider="lastfm").first()
    if source is None:
        source = SeedSource(
            name="Last.fm fixture", source_type="chart", provider="lastfm", url=GLOBAL_URL
        )
        db.session.add(source)
        db.session.flush()
    evidence = overrides.pop("evidence", {})
    values = {
        "seed_source_id": source.id,
        "external_key": f"text:{overrides.get('title', 'x')}",
        "title": "Bohemian Rhapsody - Remastered 2011",
        "artist": "Queen",
        "source_rank": 1,
        "source_score": 2345678,
        "duration_seconds": 355,
        "raw_metadata": json.dumps(
            {
                "lastfm_chart": "global",
                "lastfm_listeners": 2345678,
                "lastfm_playcount": 41234567,
                "resolution_state": "pending",
                **evidence,
            }
        ),
    }
    values.update(overrides)
    candidate = SeedSourceCandidate(**values)
    db.session.add(candidate)
    db.session.commit()
    return candidate


def _no_spotify_archive():
    return patch(
        "musicround.services.automation.search_spotify_archive_catalog",
        return_value={"results": [], "snapshot": None, "query_mode": None},
    )


class TestResolution:
    def test_mbid_resolves_through_musicbrainz_isrc_and_keeps_raw_score(self, app):
        with app.app_context():
            candidate = _candidate(recording_mbid="b1a9c0e9-d987-4042-ae91-78d6a3267d69")
            app.config["deezer"] = FakeDeezer(
                isrc_rows={
                    "track/isrc:GBUM71029604": {
                        "id": 9997018,
                        "title": "Bohemian Rhapsody (Remastered 2011)",
                        "isrc": "GBUM71029604",
                        "duration": 354,
                        "rank": 950000,
                        "artist": {"name": "Queen"},
                        "album": {"title": "A Night At The Opera"},
                    },
                }
            )
            with patch.object(
                lastfm_charts,
                "musicbrainz_recording",
                return_value={
                    "id": candidate.recording_mbid,
                    "title": "Bohemian Rhapsody",
                    "isrcs": ["GBUM71029604"],
                    "artist_names": ["Queen"],
                    "length_seconds": 355,
                },
            ), patch.object(
                lastfm_charts, "musicbrainz_artist_aliases", return_value=[]
            ), _no_spotify_archive():
                result = automation.resolve_seed_source_candidate(candidate.id)

            resolved = result["candidate"]
            assert resolved["deezer_id"] == "9997018"
            assert resolved["isrc"] == "GBUM71029604"
            assert resolved["source_score"] == 2345678
            assert resolved["popularity"] == automation.normalize_deezer_rank(950000)
            assert resolved["review_status"] == "pending"
            evidence = json.loads(db.session.get(SeedSourceCandidate, candidate.id).raw_metadata)
            assert evidence["resolution_state"] == "resolved"
            assert evidence["lastfm_resolution"]["method"] == "musicbrainz_isrc"
            assert evidence["lastfm_listeners"] == 2345678

    def test_missing_mbid_uses_musicbrainz_artist_alias_for_exact_text_match(self, app):
        with app.app_context():
            candidate = _candidate(
                title="So What",
                artist="P!nk",
                duration_seconds=None,
                evidence={"lastfm_artist_mbid": "f4d5cc07-3bc9-4836-9b15-88a08359bc63"},
            )
            deezer = FakeDeezer(
                search_rows=[
                    {
                        "id": 1,
                        "title": "So What",
                        "artist": {"name": "Pink"},
                        "rank": 800000,
                        "isrc": "USLF20800001",
                        "duration": 215,
                        "album": {"title": "Funhouse"},
                    },
                    {
                        "id": 2,
                        "title": "So What",
                        "artist": {"name": "Miles Davis"},
                        "rank": 900000,
                        "isrc": "USSM15900001",
                        "duration": 562,
                    },
                ]
            )
            app.config["deezer"] = deezer
            with patch.object(
                lastfm_charts, "musicbrainz_artist_aliases", return_value=["P!nk", "Pink"]
            ) as aliases, _no_spotify_archive():
                result = automation.resolve_seed_source_candidate(candidate.id)

            aliases.assert_called_once_with("f4d5cc07-3bc9-4836-9b15-88a08359bc63")
            assert result["candidate"]["deezer_id"] == "1"
            assert deezer.queries == ['artist:"P!nk" track:"So What"']

    def test_title_only_match_stays_pending_and_not_approvable(self, app, client):
        with app.app_context():
            candidate = _candidate(title="So What", artist="P!nk", duration_seconds=None)
            app.config["deezer"] = FakeDeezer(
                search_rows=[
                    {
                        "id": 2,
                        "title": "So What",
                        "artist": {"name": "Miles Davis"},
                        "rank": 900000,
                        "isrc": "USSM15900001",
                    },
                ]
            )
            with pytest.raises(automation.AutomationError, match="stays pending"):
                automation.resolve_seed_source_candidate(candidate.id)

            stored = db.session.get(SeedSourceCandidate, candidate.id)
            assert stored.deezer_id is None
            assert stored.review_status == "pending"
            assert stored.source_evidence["resolution_state"] == "unresolved"

    def test_live_version_or_duration_mismatch_is_not_accepted(self, app):
        with app.app_context():
            candidate = _candidate()
            app.config["deezer"] = FakeDeezer(
                search_rows=[
                    {
                        "id": 3,
                        "title": "Bohemian Rhapsody - Live Aid",
                        "artist": {"name": "Queen"},
                        "rank": 1,
                        "isrc": "GBXXX0000001",
                        "duration": 355,
                    },
                    {
                        "id": 4,
                        "title": "Bohemian Rhapsody",
                        "artist": {"name": "Queen"},
                        "rank": 1,
                        "isrc": "GBXXX0000002",
                        "duration": 120,
                    },
                ]
            )
            with pytest.raises(automation.AutomationError):
                automation.resolve_seed_source_candidate(candidate.id)
            assert db.session.get(SeedSourceCandidate, candidate.id).deezer_id is None

    def test_stale_lastfm_mbid_falls_back_to_exact_text(self, app):
        with app.app_context():
            candidate = _candidate(recording_mbid="00000000-0000-0000-0000-000000000000")
            app.config["deezer"] = FakeDeezer(
                search_rows=[
                    {
                        "id": 5,
                        "title": "Bohemian Rhapsody",
                        "artist": {"name": "Queen"},
                        "rank": 10,
                        "duration": 355,
                    }
                ],
                details={
                    5: {
                        "id": 5,
                        "title": "Bohemian Rhapsody",
                        "artist": {"name": "Queen"},
                        "rank": 10,
                        "duration": 355,
                        "isrc": "GBUM71029604",
                    }
                },
            )
            with patch.object(
                lastfm_charts, "musicbrainz_recording", return_value=None
            ), _no_spotify_archive():
                result = automation.resolve_seed_source_candidate(candidate.id)
            assert result["candidate"]["deezer_id"] == "5"
            evidence = json.loads(db.session.get(SeedSourceCandidate, candidate.id).raw_metadata)
            assert evidence["lastfm_resolution"]["musicbrainz_recording"] == "not_found"
            assert evidence["lastfm_resolution"]["method"] == "deezer_exact_text"


class TestImportTags:
    def _import(self, app, evidence, rank):
        song = Song(title="Smells Like Teen Spirit", artist="Nirvana", deezer_id=77, year=1991)
        db.session.add(song)
        db.session.commit()
        candidate = _candidate(
            title=song.title,
            artist=song.artist,
            deezer_id="77",
            source_rank=rank,
            review_status="approved",
            needs_review=False,
            evidence=evidence,
        )
        with patch(
            "musicround.services.automation.import_catalog_item",
            return_value={"result": {"imported_count": 0, "skipped_count": 1}},
        ):
            return set(automation.import_seed_source_candidate(candidate.id)["tags"])

    def test_tag_chart_import_gets_source_and_tag_evidence_but_no_chart_rank(self, app):
        with app.app_context():
            tags = self._import(
                app, {"lastfm_chart": "tag", "lastfm_tag": "rock", "lastfm_listeners": None}, 1
            )
        assert {"source:lastfm", "signal:chart", "lastfm-tag:rock", "decade:1990s"}.issubset(tags)
        assert not any(tag.startswith("chart:") for tag in tags)

    def test_global_chart_import_gets_listener_signal_and_rank(self, app):
        with app.app_context():
            tags = self._import(app, {}, 5)
        assert {"source:lastfm", "signal:listeners", "chart:top-10"}.issubset(tags)
        assert not any(tag.startswith("lastfm-tag:") for tag in tags)


def test_candidate_page_shows_listener_evidence_and_resolution_state(app, client):
    with app.app_context():
        from musicround.models import User

        admin = User(username="lastfm_admin", email="lastfm-admin@example.com", is_admin=True)
        admin.password = "TestPass123!"
        db.session.add(admin)
        db.session.commit()
        _candidate(evidence={"lastfm_url": "https://www.last.fm/music/Queen"})
    client.post("/users/login", data={"username": "lastfm_admin", "password": "TestPass123!"})
    body = client.get("/users/seed-candidates").get_data(as_text=True)
    assert "Listeners 2,345,678" in body
    assert "Plays 41,234,567" in body
    assert "Resolution pending" in body
    assert 'href="https://www.last.fm/music/Queen"' in body
