"""Tests for Apple (iTunes) preview matching."""

from unittest.mock import MagicMock

from musicround.helpers.apple_previews import find_apple_preview, score_candidate


def _result(**overrides):
    base = {
        'kind': 'song',
        'artistName': 'a-ha',
        'trackName': 'Take On Me',
        'collectionName': 'Hunting High and Low',
        'previewUrl': 'https://audio-ssl.itunes.apple.com/itunes-assets/preview.m4a',
        'releaseDate': '1985-06-01T07:00:00Z',
        'trackTimeMillis': 225000,
    }
    base.update(overrides)
    return base


def _session(results):
    response = MagicMock()
    response.json.return_value = {'results': results}
    response.raise_for_status.return_value = None
    session = MagicMock()
    session.get.return_value = response
    return session


def test_original_beats_live_and_karaoke_versions():
    results = [
        _result(trackName='Take On Me (Live)', collectionName='MTV Unplugged', releaseDate='2017-10-06T07:00:00Z'),
        _result(artistName='Karaoke Stars', trackName='Take On Me'),
        _result(),
    ]
    match = find_apple_preview('a-ha', 'Take On Me', session=_session(results))
    assert match['collectionName'] == 'Hunting High and Low'


def test_title_with_suffix_and_feat_artist_matches():
    candidate = _result(
        artistName='Whitney Houston',
        trackName='I Wanna Dance with Somebody (Who Loves Me)',
        collectionName='Whitney',
    )
    assert score_candidate(candidate, artist='Whitney Houston', title='I Wanna Dance With Somebody') is not None
    slash = _result(artistName='Slash feat. Myles Kennedy & The Conspirators', trackName='Anastasia')
    assert score_candidate(slash, artist='Slash', title='Anastasia') is not None


def test_wrong_title_or_artist_is_rejected():
    assert score_candidate(_result(trackName='The Sun Always Shines on T.V.'), artist='a-ha', title='Take On Me') is None
    assert score_candidate(_result(artistName='Somebody Else'), artist='a-ha', title='Take On Me') is None


def test_non_apple_preview_host_is_rejected():
    candidate = _result(previewUrl='https://evil.example/preview.m4a')
    assert score_candidate(candidate, artist='a-ha', title='Take On Me') is None


def test_umlauts_match():
    candidate = _result(artistName='Helene Fischer', trackName='Was hast du mit mir gemacht', collectionName='Single')
    assert score_candidate(candidate, artist='Helene Fischer', title='Was hast du mit mir gemacht') is not None
    candidate = _result(artistName='Die Ärzte', trackName='Schrei nach Liebe')
    assert score_candidate(candidate, artist='Die Ärzte', title='Schrei nach Liebe') is not None


def test_no_results_returns_none():
    assert find_apple_preview('a-ha', 'Take On Me', session=_session([])) is None
    assert find_apple_preview('', 'Take On Me', session=_session([_result()])) is None


def test_search_uses_country_and_song_entity():
    session = _session([_result()])
    find_apple_preview('a-ha', 'Take On Me', country='DE', session=session)
    params = session.get.call_args.kwargs['params']
    assert params['entity'] == 'song'
    assert params['country'] == 'DE'
    assert 'a ha' in params['term'] and 'take on me' in params['term']


def test_artist_must_match_whole_words():
    candidate = _result(artistName='Queensryche', trackName="Don't Stop Me Now")
    assert score_candidate(candidate, artist='Queen', title="Don't Stop Me Now") is None


def test_live_versions_are_rejected_so_deezer_is_used():
    roxy = _result(
        artistName='Slash feat. Myles Kennedy & The Conspirators',
        trackName='World On Fire (Live at the Roxy 09.25.14)',
        collectionName='Live at the Roxy 09.25.14',
    )
    assert score_candidate(roxy, artist='Slash', title='World on Fire') is None
    kinks = _result(
        artistName='The Kinks',
        trackName='Lola (Live)',
        collectionName='In Concert at The Hippodrome Theatre, 1974 (At the BBC)',
    )
    assert score_candidate(kinks, artist='The Kinks', title='Lola') is None
    assert find_apple_preview('Slash', 'World on Fire', session=_session([roxy])) is None


def test_live_version_is_kept_when_the_stored_title_is_live():
    candidate = _result(trackName='Take On Me (Live)', collectionName='Live Album')
    assert score_candidate(candidate, artist='a-ha', title='Take On Me (Live)') is not None


def test_alternate_versions_and_takes_are_rejected():
    for name in ('Lola (Alternate Version)', 'Lola (Take 2)', 'Lola - Demo Version', 'Lola (Mono Mix, Alternate Take)',
                 'Lola (Extended Version)', 'Lola (Early Version)'):
        candidate = _result(artistName='The Kinks', trackName=name, collectionName='Lola Versus Powerman (Deluxe)')
        assert score_candidate(candidate, artist='The Kinks', title='Lola') is None, name


def test_plain_version_labels_and_take_in_core_title_are_kept():
    for name in ('Lola (Single Version)', 'Lola (Album Version)', 'Lola (Radio Version)', 'Lola (2020 Stereo Remaster)'):
        candidate = _result(artistName='The Kinks', trackName=name, collectionName='Lola Versus Powerman')
        assert score_candidate(candidate, artist='The Kinks', title='Lola') is not None, name
    assert score_candidate(_result(), artist='a-ha', title='Take On Me') is not None


def test_far_off_duration_is_rejected():
    candidate = _result(trackTimeMillis=225000)
    assert score_candidate(candidate, artist='a-ha', title='Take On Me', duration_ms=225000 + 31000) is None
    assert score_candidate(candidate, artist='a-ha', title='Take On Me', duration_ms=225000 + 20000) is not None


def test_remix_ep_and_extended_mix_are_rejected():
    """Kelly Clarkson "Underneath the Tree" matched a remix EP (Rover round, 2026-12-16)."""
    from musicround.helpers.apple_previews import score_candidate

    remix = {
        "kind": "song",
        "previewUrl": "https://audio-ssl.itunes.apple.com/x.m4a",
        "trackName": "Underneath the Tree (Cutmore Christmas Sleigh Ride Extended Mix)",
        "artistName": "Kelly Clarkson",
        "collectionName": "Underneath the Tree (Remixes) - EP",
    }
    original = dict(remix, trackName="Underneath the Tree", collectionName="Wrapped In Red")
    assert score_candidate(remix, artist="Kelly Clarkson", title="Underneath the Tree") is None
    assert score_candidate(original, artist="Kelly Clarkson", title="Underneath the Tree") is not None
