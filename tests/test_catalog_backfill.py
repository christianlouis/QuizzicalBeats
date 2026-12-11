import pytest
from unittest.mock import patch

from musicround.models import db, Song
from musicround.helpers.catalog_backfill import run_backfill


@pytest.fixture
def test_songs(app):
    """Create test songs with varied catalog metadata states.

    Args:
        app: Flask application fixture with a configured test database.

    Returns:
        list: IDs for the five created songs.
    """
    # A: Has deezer_id, missing isrc
    s1 = Song(title="Song 1", artist="Artist 1", deezer_id="d1")

    # B: Has isrc, missing spotify_id
    s2 = Song(title="Song 2", artist="Artist 2", isrc="ISRC1")

    # C: Has nothing but title
    s3 = Song(title="Song 3", artist="Artist 3")

    # D: Has both deezer_id and isrc, but missing spotify_id
    s4 = Song(title="Song 4", artist="Artist 4", deezer_id="d2", isrc="ISRC2")

    # E: Fully populated
    s5 = Song(
        title="Song 5",
        artist="Artist 5",
        isrc="ISRC3",
        spotify_id="s3",
        deezer_id="d3",
        danceability=0.8)

    db.session.add_all([s1, s2, s3, s4, s5])
    db.session.commit()

    return [s1.id, s2.id, s3.id, s4.id, s5.id]


@patch('musicround.helpers.catalog_backfill.get_deezer_track_metadata')
def test_run_backfill(mock_deezer, app, test_songs):
    """Test committed Deezer ISRC and metadata backfill."""
    mock_deezer.side_effect = lambda did, app, album_cache=None: {
        "d1": {"isrc": "ISRC0", "popularity": 50, "year": "2020", "genre": "Pop"},
        "d2": {"isrc": "ISRC2", "popularity": 60}
    }.get(did, {})

    result = run_backfill(dry_run=False, limit=None, chunk_size=10, sleep_sec=0)

    # Assert coverage before
    assert result["coverage_before"]["total_songs"] == 5
    assert result["coverage_before"]["with_isrc"] == 3  # ISRC1, ISRC2, ISRC3

    # Assert coverage after
    assert result["coverage_after"]["total_songs"] == 5
    assert result["coverage_after"]["with_isrc"] == 4  # +ISRC0 from Stage A
    assert result["coverage_after"]["with_spotify_id"] == 1  # s5 existing only
    assert result["coverage_after"]["with_audio_features"] == 1  # s5 existing only

    # Assert stage A
    assert result["stage_a"]["processed"] == 1  # only s1 matches
    assert result["stage_a"]["updated"] == 1  # s1 got updated
    assert "stage_b" not in result
    assert "stage_c" not in result

    # Assert final states
    s1 = db.session.get(Song, test_songs[0])
    assert s1.isrc == "ISRC0"
    assert s1.popularity == 50
    assert s1.year == 2020
    assert s1.genre == "Pop"

    # Songs with an ISRC but no Spotify ID are left untouched.
    s2 = db.session.get(Song, test_songs[1])
    assert s2.spotify_id is None
    s4 = db.session.get(Song, test_songs[3])
    assert s4.spotify_id is None


@patch('musicround.helpers.catalog_backfill.get_deezer_track_metadata')
def test_run_backfill_dry_run(mock_deezer, app, test_songs):
    """Test dry-run reporting without persisting catalog changes."""
    mock_deezer.side_effect = lambda did, app, album_cache=None: {
        "d1": {"isrc": "ISRC0", "popularity": 50, "year": "2020", "genre": "Pop"}
    }.get(did, {})

    result = run_backfill(dry_run=True, limit=None, chunk_size=10, sleep_sec=0)

    assert result["stage_a"]["updated"] == 1
    assert result["coverage_after"]["with_isrc"] == result["coverage_before"]["with_isrc"] + 1

    # Assert nothing was actually saved
    db.session.rollback()  # Clear identity map if any

    s1 = db.session.get(Song, test_songs[0])
    assert s1.isrc is None


@patch('musicround.helpers.catalog_backfill.get_deezer_track_metadata')
def test_run_backfill_json_output(mock_deezer, app, test_songs):
    """Test that backfill results remain JSON serializable."""
    import json

    mock_deezer.return_value = {}

    result = run_backfill(dry_run=True, limit=None, chunk_size=10, sleep_sec=0)

    # Verify the result can be serialized to JSON properly
    try:
        json_output = json.dumps(result, indent=2)
        assert "stage_a" in json_output
        assert "coverage_before" in json_output
    except TypeError as exc:
        pytest.fail(f"run_backfill result is not JSON serializable: {exc}")


@patch('musicround.helpers.catalog_backfill.get_deezer_track_metadata')
def test_run_backfill_respects_limit(mock_deezer, app, test_songs):
    """Test that the Deezer backfill respects the configured limit."""
    mock_deezer.side_effect = lambda did, app, album_cache=None: {
        "d1": {"isrc": "ISRC0", "popularity": 50}
    }.get(did, {})

    result = run_backfill(dry_run=False, limit=1, chunk_size=1, sleep_sec=0)

    assert result["stage_a"]["processed"] == 1
    assert result["stage_a"]["updated"] == 1
    assert mock_deezer.call_count == 1

    s1 = db.session.get(Song, test_songs[0])
    s4 = db.session.get(Song, test_songs[3])
    assert s1.isrc == "ISRC0"
    assert s4.popularity is None
