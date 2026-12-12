"""Seed source candidates must fit the database column limits (Postgres enforces them)."""
from musicround.models import SeedSourceCandidate, db
from musicround.services import automation

MEDLEY = " / ".join(
    ["Back to Life", "Here Comes the Hotstepper", "Return of the Mack", "This Is How We Do It",
     "Get Low", "Poison", "Brick House", "Rock Your Body", "Wannabe", "Billie Jean", "Uptown Funk",
     "Cha Cha Slide", "September", "Celebrate", "I Want It That Way"] * 2
)


def test_long_setlistfm_key_is_hashed_and_stable():
    payload = {"setlistfm_song_key": f"596ffa74-3d08-44ef-b113-765d43d12738:{MEDLEY.replace(' ', '')}"}
    key = automation._seed_source_candidate_key(payload)
    assert len(key) <= automation.SEED_SOURCE_CANDIDATE_KEY_MAX_LENGTH
    assert key.startswith("setlistfm_song_key:sha256:")
    assert key == automation._seed_source_candidate_key(dict(payload))


def test_short_keys_are_unchanged():
    assert automation._seed_source_candidate_key({"isrc": "USUM71703861"}) == "isrc:usum71703861"


def test_persist_truncates_long_text(app):
    with app.app_context():
        source_id = automation.register_seed_source(
            name="setlist.fm live staples: Test Artist",
            source_type="setlist",
            provider="setlistfm",
            url="https://api.setlist.fm/rest/1.0/artist/596ffa74-3d08-44ef-b113-765d43d12738/setlists?pages=1",
        )["seed_source"]["id"]
        source = db.session.get(automation.SeedSource, source_id)
        long_title = MEDLEY * 2
        automation.persist_seed_source_candidates(source, None, [{
            "title": long_title,
            "artist": "A" * 400,
            "setlistfm_song_key": f"x:{long_title}",
        }])
        candidate = SeedSourceCandidate.query.filter_by(seed_source_id=source_id).one()
        assert len(candidate.title) == automation.SEED_SOURCE_CANDIDATE_TEXT_MAX_LENGTH
        assert len(candidate.artist) == automation.SEED_SOURCE_CANDIDATE_TEXT_MAX_LENGTH
        assert len(candidate.external_key) <= automation.SEED_SOURCE_CANDIDATE_KEY_MAX_LENGTH
