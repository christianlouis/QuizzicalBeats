"""Fixture-backed tests for the setlist.fm "live staples" source adapter (#252).

No test talks to the real setlist.fm, MusicBrainz or Deezer APIs: HTTP calls are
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

from musicround.helpers import lastfm_charts, setlistfm  # noqa: E402
from musicround.models import SeedSource, SeedSourceCandidate, SeedSourceRun, Song, db  # noqa: E402
from musicround.services import automation  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "setlistfm"
API_KEY = "fixture-setlistfm-key-must-not-leak"
FOO_MBID = "67f66c07-6e61-4026-ade5-7e782fad3a5d"
QUEEN_MBID = "0383dadf-2a4e-4d10-a46a-e9e041da8eb3"
SOURCE_URL = f"https://api.setlist.fm/rest/1.0/artist/{FOO_MBID}/setlists?pages=3"
URL_BERLIN = (
    "https://www.setlist.fm/setlist/foo-fighters/2026/olympiastadion-berlin-germany-63a8b2f3.html"
)
URL_VIENNA = (
    "https://www.setlist.fm/setlist/foo-fighters/2026/"
    "ernst-happel-stadion-vienna-austria-53a8b2f7.html"
)


def _fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _pages():
    return [
        json.loads(_fixture("artist_setlists_p1.json")),
        json.loads(_fixture("artist_setlists_p2.json")),
    ]


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}

    def json(self):
        return json.loads(self.text)


def _page_responses():
    return [
        FakeResponse(_fixture("artist_setlists_p1.json")),
        FakeResponse(_fixture("artist_setlists_p2.json")),
    ]


@pytest.fixture(autouse=True)
def _isolated_setlistfm_client():
    setlistfm.clear_cache()
    with patch.object(setlistfm, "_sleep") as sleep:
        yield sleep
    setlistfm.clear_cache()


class TestSourceUrl:
    def test_artist_url_is_parsed_and_pages_are_capped(self):
        assert setlistfm.parse_setlistfm_source_url(SOURCE_URL) == {
            "artist_mbid": FOO_MBID,
            "pages": 3,
        }
        no_pages = SOURCE_URL.split("?")[0]
        assert setlistfm.parse_setlistfm_source_url(no_pages)["pages"] == 3
        huge = SOURCE_URL.replace("pages=3", "pages=50")
        assert setlistfm.parse_setlistfm_source_url(huge)["pages"] == setlistfm.SETLISTFM_MAX_PAGES
        upper = SOURCE_URL.replace(FOO_MBID, FOO_MBID.upper())
        assert setlistfm.parse_setlistfm_source_url(upper)["artist_mbid"] == FOO_MBID
        assert setlistfm.artist_setlists_url(FOO_MBID) == SOURCE_URL

    @pytest.mark.parametrize(
        "url",
        [
            None,
            "https://www.setlist.fm/setlists/foo-fighters-bd6bd12.html",
            f"http://api.setlist.fm/rest/1.0/artist/{FOO_MBID}/setlists",
            f"https://api.setlist.fm.evil.example/rest/1.0/artist/{FOO_MBID}/setlists",
            "https://api.setlist.fm/rest/1.0/artist/not-a-mbid/setlists",
            f"https://api.setlist.fm/rest/1.0/artist/{FOO_MBID}",
            "https://api.setlist.fm/rest/1.0/search/setlists?artistName=Foo",
            f"https://api.setlist.fm/rest/1.0/artist/{FOO_MBID}/setlists?x-api-key=abc",
            f"https://api.setlist.fm/rest/1.0/artist/{FOO_MBID}/setlists?api_key=abc",
            f"https://user:pw@api.setlist.fm/rest/1.0/artist/{FOO_MBID}/setlists",
            "https://api.setlist.fm/docs/1.0/index.html",
        ],
    )
    def test_other_hosts_paths_bad_mbids_and_embedded_keys_are_rejected(self, url):
        with pytest.raises(setlistfm.SetlistfmError) as exc_info:
            setlistfm.parse_setlistfm_source_url(url)
        assert exc_info.value.kind == "invalid_source"


class TestFetch:
    def test_pages_are_read_with_header_key_throttled_and_cached(self, _isolated_setlistfm_client):
        with patch.object(setlistfm.requests, "get", side_effect=_page_responses()) as get:
            first = setlistfm.fetch_artist_setlists(API_KEY, FOO_MBID, pages=5)
            second = setlistfm.fetch_artist_setlists(API_KEY, FOO_MBID, pages=5)

        # total=3, itemsPerPage=2: two pages answer the source, page 3 is never requested.
        assert get.call_count == 2
        assert [page["page"] for page in first] == [1, 2]
        assert second[0] is first[0]
        args, kwargs = get.call_args_list[0]
        assert args[0] == f"https://api.setlist.fm/rest/1.0/artist/{FOO_MBID}/setlists"
        assert API_KEY not in args[0]
        assert kwargs["params"] == {"p": 1}
        assert get.call_args_list[1].kwargs["params"] == {"p": 2}
        assert kwargs["headers"]["x-api-key"] == API_KEY
        assert kwargs["headers"]["Accept"] == "application/json"
        assert "QuizzicalBeats" in kwargs["headers"]["User-Agent"]
        throttles = [call.args[0] for call in _isolated_setlistfm_client.call_args_list]
        assert throttles and all(0 < wait <= setlistfm.SETLISTFM_MIN_REQUEST_INTERVAL
                                 for wait in throttles)

    def test_missing_key_fails_before_any_request(self):
        with patch.object(setlistfm.requests, "get") as get:
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.fetch_artist_setlists(None, FOO_MBID)
        assert exc_info.value.kind == "missing_key"
        assert "SETLISTFM_API_KEY" in str(exc_info.value)
        get.assert_not_called()

    def test_rate_limit_retries_with_backoff_then_fails(self, _isolated_setlistfm_client):
        with patch.object(
            setlistfm.requests,
            "get",
            return_value=FakeResponse(_fixture("error_rate_limit.json"), status_code=429),
        ) as get:
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 1)
        assert exc_info.value.kind == "rate_limited"
        assert get.call_count == setlistfm.SETLISTFM_MAX_ATTEMPTS
        backoffs = [call.args[0] for call in _isolated_setlistfm_client.call_args_list]
        assert setlistfm.SETLISTFM_BACKOFF_SECONDS in backoffs
        assert setlistfm.SETLISTFM_BACKOFF_SECONDS * 2 in backoffs

    def test_429_then_success_recovers(self):
        responses = [
            FakeResponse(_fixture("error_rate_limit.json"), status_code=429),
            requests.ConnectionError("boom"),
            FakeResponse(_fixture("artist_setlists_p1.json")),
        ]
        with patch.object(setlistfm.requests, "get", side_effect=responses) as get:
            payload = setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 1)
        assert payload["page"] == 1
        assert get.call_count == 3

    def test_forbidden_key_is_access_denied_without_retry_or_key_leak(self):
        with patch.object(
            setlistfm.requests,
            "get",
            return_value=FakeResponse(_fixture("error_unauthorized.json"), status_code=403),
        ) as get:
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 1)
        assert exc_info.value.kind == "access_denied"
        assert API_KEY not in str(exc_info.value)
        get.assert_called_once()

    def test_unknown_artist_and_short_history(self):
        with patch.object(
            setlistfm.requests, "get", return_value=FakeResponse("{}", status_code=404)
        ):
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 1)
            assert exc_info.value.kind == "invalid_source"
            assert setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 2) is None

        page1 = json.loads(_fixture("artist_setlists_p1.json"))
        page1["total"] = 99
        responses = [FakeResponse(json.dumps(page1)), FakeResponse("{}", status_code=404)]
        with patch.object(setlistfm.requests, "get", side_effect=responses) as get:
            pages = setlistfm.fetch_artist_setlists(API_KEY, FOO_MBID, pages=3)
        assert len(pages) == 1
        assert get.call_count == 2

    @pytest.mark.parametrize("body", ["<html>", '{"setlist": "nope"}', "[]"])
    def test_non_json_or_wrong_shape_is_schema_drift(self, body):
        with patch.object(setlistfm.requests, "get", return_value=FakeResponse(body)):
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 1)
        assert exc_info.value.kind == "schema_drift"

    def test_server_error_is_retried_then_unavailable(self):
        with patch.object(
            setlistfm.requests, "get", return_value=FakeResponse("oops", status_code=503)
        ) as get:
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.fetch_setlist_page(API_KEY, FOO_MBID, 1)
        assert exc_info.value.kind == "unavailable"
        assert get.call_count == setlistfm.SETLISTFM_MAX_ATTEMPTS


class TestParsing:
    def test_songs_are_aggregated_across_setlists_and_ranked(self):
        parsed = setlistfm.parse_setlists(_pages(), artist_mbid=FOO_MBID)
        titles = [row["title"] for row in parsed["rows"]]

        assert parsed["setlists_scanned"] == 3
        assert parsed["skipped"] == {"tape": 1, "empty": 1}
        assert parsed["artist"] == {"mbid": FOO_MBID, "name": "Foo Fighters"}
        assert titles == [
            "All My Life",
            "Everlong",
            "Enter Sandman",
            "Rope / Stacked Actors",
            "Under Pressure",
            "Ace of Spades",
            "My Hero",
        ]
        all_my_life = parsed["rows"][0]
        assert all_my_life["play_count"] == 3
        assert all_my_life["rank"] == 1
        assert all_my_life["last_played"] == "2026-06-21"
        assert all_my_life["countries"] == ["AT", "DE", "GB"]
        # Newest first; the non-https link from page 2 is dropped.
        assert all_my_life["example_setlists"] == [URL_BERLIN, URL_VIENNA]
        assert all_my_life["artist_mbid"] == FOO_MBID
        assert all_my_life["is_cover"] is False

    def test_duplicate_names_count_once_per_setlist_and_merge_case(self):
        everlong = setlistfm.parse_setlists(_pages(), FOO_MBID)["rows"][1]
        # Played twice in Berlin (reprise) and as "everlong" in Vienna: three setlists.
        assert everlong["title"] == "Everlong"
        assert everlong["play_count"] == 3
        assert everlong["is_medley"] is False

    def test_covers_keep_original_artist_and_missing_mbids(self):
        rows = {row["title"]: row for row in setlistfm.parse_setlists(_pages(), FOO_MBID)["rows"]}
        under_pressure = rows["Under Pressure"]
        assert under_pressure["artist"] == "Queen"
        assert under_pressure["artist_mbid"] == QUEEN_MBID
        assert under_pressure["performer"] == "Foo Fighters"
        assert under_pressure["is_cover"] is True
        ace = rows["Ace of Spades"]
        assert ace["artist"] == "Motörhead"
        assert ace["artist_mbid"] is None
        # Setlist without artist.mbid falls back to the source artist.
        assert rows["My Hero"]["artist_mbid"] == FOO_MBID
        assert rows["My Hero"]["example_setlists"] == []

    def test_medleys_and_snippets_are_flagged(self):
        rows = {row["title"]: row for row in setlistfm.parse_setlists(_pages(), FOO_MBID)["rows"]}
        assert rows["Rope / Stacked Actors"]["is_medley"] is True
        assert rows["Enter Sandman"]["is_medley"] is True
        assert setlistfm.is_medley("Song", "Medley with Other Song")
        assert not setlistfm.is_medley("AC/DC Song", None)

    def test_single_set_objects_and_schema_drift(self):
        page = {
            "setlist": [
                {
                    "id": "1",
                    "eventDate": "not-a-date",
                    "artist": {"name": "Band"},
                    "sets": {"set": {"song": {"name": "Only Song"}}},
                }
            ]
        }
        parsed = setlistfm.parse_setlists(page)
        assert parsed["rows"][0]["title"] == "Only Song"
        assert parsed["rows"][0]["last_played"] is None
        assert parsed["rows"][0]["artist_mbid"] is None
        assert setlistfm.parse_setlists({"setlist": []})["rows"] == []
        for bad in ({"items": []}, {"setlist": "x"}, "nope", []):
            with pytest.raises(setlistfm.SetlistfmError) as exc_info:
                setlistfm.parse_setlists(bad)
            assert exc_info.value.kind == "schema_drift"


def _setlist_source(url=SOURCE_URL, name="setlist.fm: Foo Fighters"):
    return automation.register_seed_source(
        name=name,
        source_type="setlist",
        provider="setlistfm",
        url=url,
        cadence="weekly",
        active=True,
    )["seed_source"]


class TestCapability:
    def test_capability_needs_key_then_verified(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = None
            capability = automation.seed_source_capability("setlistfm", SOURCE_URL)
            assert capability["refreshable"] is False
            assert capability["status"] == "needs_credentials"
            assert "SETLISTFM_API_KEY" in capability["detail"]

            app.config["SETLISTFM_API_KEY"] = API_KEY
            capability = automation.seed_source_capability("setlistfm", SOURCE_URL)
            assert capability["refreshable"] is True
            assert capability["status"] == "verified"
            assert FOO_MBID in capability["detail"]
            assert API_KEY not in capability["detail"]

            bad = automation.seed_source_capability(
                "setlistfm", "https://api.setlist.fm/docs/1.0/index.html"
            )
            assert bad == {
                "refreshable": False,
                "status": "unsupported",
                "detail": "setlist.fm sources must point at /rest/1.0/artist/<mbid>/setlists",
            }

    def test_no_refreshable_default_sources_are_created(self, app):
        with app.app_context():
            automation.seed_default_seed_sources()
            assert SeedSource.query.filter_by(provider="setlistfm").count() == 0
            research = SeedSource.query.filter_by(provider="setlist-fm").one()
            assert research.active is False


class TestFetchSeedSource:
    def test_fetch_persists_review_only_live_staples(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = API_KEY
            source = _setlist_source()
            with patch.object(setlistfm.requests, "get", side_effect=_page_responses()) as get:
                result = automation.fetch_seed_source_candidates(source["id"], limit=10)

            assert get.call_count == 2
            assert result["imported"] is False
            assert result["ready_for_import"] is False
            assert result["run"]["status"] == "partial"
            assert result["count"] == 7
            by_title = {candidate["title"]: candidate for candidate in result["candidates"]}

            first = result["candidates"][0]
            assert first["title"] == "All My Life"
            assert first["artist"] == "Foo Fighters"
            assert first["source_score"] == 3
            assert first["source_rank"] == 1
            assert first["popularity"] is None
            assert first["issues"] == ["recording_requires_resolution"]
            assert first["evidence_tags"] == ["source:setlist-fm", "live-staple"]

            cover = by_title["Under Pressure"]
            assert cover["artist"] == "Queen"
            assert "setlist_cover" in cover["issues"]
            assert "setlist_medley" in by_title["Rope / Stacked Actors"]["issues"]
            assert {"setlist_cover", "setlist_medley"} <= set(by_title["Enter Sandman"]["issues"])
            assert "missing_artist_mbid" in by_title["Ace of Spades"]["issues"]

            stored = SeedSourceCandidate.query.order_by(SeedSourceCandidate.source_rank).all()
            assert len(stored) == 7
            assert all(candidate.review_status == "pending" for candidate in stored)
            assert all(candidate.needs_review for candidate in stored)
            assert all(candidate.deezer_id is None for candidate in stored)
            evidence = json.loads(stored[0].raw_metadata)
            assert evidence["setlist_count"] == 3
            assert evidence["setlists_scanned"] == 3
            assert evidence["last_played"] == "2026-06-21"
            assert evidence["artist_mbid"] == FOO_MBID
            assert evidence["example_setlists"] == [URL_BERLIN, URL_VIENNA]
            assert stored[0].source_evidence["setlist_count"] == 3
            assert Song.query.count() == 0
            for candidate in stored:
                assert API_KEY not in (candidate.raw_metadata or "")

    def test_repeat_reads_update_instead_of_duplicating(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = API_KEY
            source = _setlist_source()
            with patch.object(setlistfm.requests, "get", side_effect=_page_responses()):
                first = automation.fetch_seed_source_candidates(source["id"], limit=10)
            # Second read is served from the in-process cache: no HTTP at all.
            with patch.object(setlistfm.requests, "get") as get:
                second = automation.fetch_seed_source_candidates(source["id"], limit=10)
            get.assert_not_called()
            assert first["created_candidate_count"] == 7
            assert second["created_candidate_count"] == 0
            assert second["updated_candidate_count"] == 7
            assert SeedSourceCandidate.query.count() == 7

            # A spelling change of the newest occurrence keeps the same identity.
            pages = _pages()
            pages[0]["setlist"][0]["sets"]["set"][0]["song"][1]["name"] = "ALL MY LIFE"
            pages[0]["setlist"][1]["sets"]["set"][0]["song"][0]["name"] = "ALL MY LIFE"
            pages[1]["setlist"][0]["sets"]["set"][0]["song"][0]["name"] = "ALL MY LIFE"
            third = automation.fetch_seed_source_candidates(
                source["id"], text=json.dumps(pages), limit=10
            )
            assert third["created_candidate_count"] == 0
            assert SeedSourceCandidate.query.count() == 7

    def test_missing_key_is_reported_without_network(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = None
            source = _setlist_source()
            with patch.object(setlistfm.requests, "get") as get:
                with pytest.raises(automation.AutomationError, match="SETLISTFM_API_KEY"):
                    automation.fetch_seed_source_candidates(source["id"])
            get.assert_not_called()
            assert SeedSourceRun.query.one().status == "failed"

    @pytest.mark.parametrize(
        ("fixture", "status", "expected_kind"),
        [
            ("error_unauthorized.json", 403, "access_denied"),
            ("error_rate_limit.json", 429, "rate_limited"),
        ],
    )
    def test_api_errors_are_distinguishable_in_run_log(self, app, fixture, status, expected_kind):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = API_KEY
            source = _setlist_source()
            with patch.object(
                setlistfm.requests, "get", return_value=FakeResponse(_fixture(fixture), status)
            ):
                with pytest.raises(automation.AutomationError):
                    automation.fetch_seed_source_candidates(source["id"])
            run = SeedSourceRun.query.one()
            assert run.status == "failed"
            assert run.error_message.startswith(f"setlist.fm {expected_kind}:")
            assert API_KEY not in run.error_message
            assert SeedSourceCandidate.query.count() == 0

    def test_manual_fixture_text_uses_the_same_parser(self, app):
        with app.app_context():
            source = _setlist_source()
            result = automation.fetch_seed_source_candidates(
                source["id"], text=_fixture("artist_setlists_p2.json")
            )
            assert [c["title"] for c in result["candidates"]] == [
                "All My Life", "Everlong", "My Hero",
            ]
            # No source MBID is passed for manual text and the setlist omits it.
            assert "missing_artist_mbid" in result["candidates"][0]["issues"]

    def test_scheduled_refresh_reads_once_and_stays_review_only(self, app):
        with app.app_context():
            app.config["SETLISTFM_API_KEY"] = API_KEY
            source = _setlist_source()
            with patch.object(setlistfm.requests, "get", side_effect=_page_responses()):
                first = automation.refresh_due_seed_sources()
                second = automation.refresh_due_seed_sources()
            assert first["processed_count"] == 1
            assert first["imported"] is False
            assert {"source_id": source["id"], "reason": "not_due"} in second["skipped"]
            assert Song.query.count() == 0


class FakeDeezer:
    def __init__(self, search_rows=None, details=None):
        self.search_rows = search_rows or []
        self.details = details or {}
        self.queries = []

    def _make_request(self, endpoint):
        return {"error": {"code": 800}}

    def search_tracks(self, query, limit=10):
        self.queries.append(query)
        return self.search_rows

    def get_track(self, track_id):
        return self.details.get(track_id, {"error": {"code": 800}})


def _candidate(title="Under Pressure", artist="Queen", **evidence):
    source = SeedSource.query.filter_by(provider="setlistfm").first()
    if source is None:
        source = SeedSource(
            name="setlist.fm fixture", source_type="setlist", provider="setlistfm", url=SOURCE_URL
        )
        db.session.add(source)
        db.session.flush()
    metadata = {
        "setlist_count": 4,
        "last_played": "2026-06-21",
        "artist_mbid": QUEEN_MBID,
        "setlist_cover": True,
        "setlist_medley": False,
        "resolution_state": "pending",
    }
    metadata.update(evidence)
    candidate = SeedSourceCandidate(
        seed_source_id=source.id,
        external_key=f"setlistfm_song_key:{title}",
        title=title,
        artist=artist,
        source_rank=1,
        source_score=4,
        raw_metadata=json.dumps(metadata),
    )
    db.session.add(candidate)
    db.session.commit()
    return candidate


class TestResolution:
    def test_cover_resolves_to_original_artist_with_musicbrainz_aliases(self, app):
        with app.app_context():
            candidate = _candidate()
            deezer = FakeDeezer(
                search_rows=[
                    {
                        "id": 11,
                        "title": "Under Pressure",
                        "artist": {"name": "Queen"},
                        "rank": 900000,
                        "isrc": "GBUM71029605",
                        "duration": 248,
                        "album": {"title": "Hot Space"},
                    },
                    {
                        "id": 12,
                        "title": "Under Pressure",
                        "artist": {"name": "Foo Fighters"},
                        "rank": 100,
                        "isrc": "USXXX0000001",
                    },
                ]
            )
            app.config["deezer"] = deezer
            with patch.object(
                lastfm_charts, "musicbrainz_artist_aliases", return_value=["Queen"]
            ) as aliases:
                result = automation.resolve_seed_source_candidate(candidate.id)

            aliases.assert_called_once_with(QUEEN_MBID)
            assert deezer.queries == ['artist:"Queen" track:"Under Pressure"']
            resolved = result["candidate"]
            assert resolved["deezer_id"] == "11"
            assert resolved["source_score"] == 4
            assert resolved["review_status"] == "pending"
            evidence = json.loads(db.session.get(SeedSourceCandidate, candidate.id).raw_metadata)
            assert evidence["resolution_state"] == "resolved"
            assert evidence["setlistfm_resolution"]["method"] == "deezer_exact_text"
            assert "lastfm_resolution" not in evidence

    def test_no_exact_match_stays_pending_and_not_approvable(self, app, client):
        with app.app_context():
            candidate = _candidate(title="My Hero", artist="Foo Fighters", setlist_cover=False)
            app.config["deezer"] = FakeDeezer(
                search_rows=[
                    {
                        "id": 13,
                        "title": "My Hero (Live)",
                        "artist": {"name": "Foo Fighters"},
                        "rank": 1,
                        "isrc": "USXXX0000002",
                    }
                ]
            )
            with patch.object(lastfm_charts, "musicbrainz_artist_aliases", return_value=[]):
                with pytest.raises(automation.AutomationError, match="setlist.fm song"):
                    automation.resolve_seed_source_candidate(candidate.id)
            stored = db.session.get(SeedSourceCandidate, candidate.id)
            assert stored.deezer_id is None
            assert stored.review_status == "pending"
            assert stored.source_evidence["resolution_state"] == "unresolved"

    def test_medley_is_never_resolved_or_approvable(self, app, client):
        with app.app_context():
            from musicround.models import User

            admin = User(username="setlist_admin", email="setlist-admin@example.com", is_admin=True)
            admin.password = "TestPass123!"
            db.session.add(admin)
            db.session.commit()
            candidate = _candidate(
                title="Rope / Stacked Actors", artist="Foo Fighters", setlist_medley=True
            )
            deezer = FakeDeezer()
            app.config["deezer"] = deezer
            with pytest.raises(automation.AutomationError, match="medleys"):
                automation.resolve_seed_source_candidate(candidate.id)
            assert deezer.queries == []
            candidate_id = candidate.id
            stored = db.session.get(SeedSourceCandidate, candidate_id)
            assert stored.deezer_id is None
            assert stored.source_evidence["resolution_state"] == "not_resolvable"

        client.post("/users/login", data={"username": "setlist_admin", "password": "TestPass123!"})
        client.post(
            f"/users/seed-candidates/{candidate_id}/review", data={"review_status": "approved"}
        )
        with app.app_context():
            assert db.session.get(SeedSourceCandidate, candidate_id).review_status == "pending"


def test_import_tags_mark_live_staples_without_chart_rank(app):
    with app.app_context():
        song = Song(title="Everlong", artist="Foo Fighters", deezer_id=78, year=1997)
        db.session.add(song)
        db.session.commit()
        candidate = _candidate(title="Everlong", artist="Foo Fighters", setlist_cover=False)
        candidate.deezer_id = "78"
        candidate.review_status = "approved"
        candidate.needs_review = False
        db.session.commit()
        with patch(
            "musicround.services.automation.import_catalog_item",
            return_value={"result": {"imported_count": 0, "skipped_count": 1}},
        ):
            tags = set(automation.import_seed_source_candidate(candidate.id)["tags"])
    assert {"source:setlist-fm", "signal:setlist", "live-staple", "decade:1990s"} <= tags
    assert "source:setlistfm" not in tags
    assert not any(tag.startswith("chart:") for tag in tags)


def test_candidate_page_shows_live_staple_evidence(app, client):
    with app.app_context():
        from musicround.models import User

        admin = User(username="setlist_viewer", email="setlist-viewer@example.com", is_admin=True)
        admin.password = "TestPass123!"
        db.session.add(admin)
        db.session.commit()
        _candidate(example_setlists=[URL_BERLIN], setlist_medley=True)
    client.post("/users/login", data={"username": "setlist_viewer", "password": "TestPass123!"})
    body = client.get("/users/seed-candidates").get_data(as_text=True)
    assert "Live plays 4" in body
    assert "Last played 2026-06-21" in body
    assert "Cover (original artist shown)" in body
    assert "Medley or snippet, not approvable" in body
    assert f'href="{URL_BERLIN}"' in body
