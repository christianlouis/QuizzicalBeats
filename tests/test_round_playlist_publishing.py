"""Every round gets a Spotify playlist that turns public once the round is due."""

import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from musicround.helpers import playlist_providers as api
from musicround.models import PlannedQuizRound, Round, RoundPlaylist, Song, User, db
from musicround.services import round_playlists

PLAYLIST = 'P' * 22


def make_user(name, spotify=True):
    user = User(username=name, email=f'{name}@example.test')
    user.password = 'PlaylistPass123!'
    if spotify:
        user.spotify_id = f'spotify-{name}'
        user.spotify_token = f'token-{name}'
        user.spotify_token_expiry = datetime.now() + timedelta(hours=1)
    db.session.add(user)
    db.session.commit()
    return user


_COUNTER = iter(range(10, 10_000))


def make_round(owner, name='80s Music Quiz Round', created_days_ago=0, count=3):
    songs = []
    for _ in range(count):
        number = next(_COUNTER)
        songs.append(Song(title=f'Song {number}', artist='Band', spotify_id=f'{number:0>22}'))
    db.session.add_all(songs)
    db.session.flush()
    rnd = Round(name=name, round_type='genre', round_criteria_used='Pop',
                user_id=owner.id if owner else None,
                songs=','.join(str(song.id) for song in songs),
                created_at=datetime.utcnow() - timedelta(days=created_days_ago))
    db.session.add(rnd)
    db.session.commit()
    return rnd


@pytest.fixture
def provider(monkeypatch):
    gateway = Mock()
    gateway.resolve_track.side_effect = lambda service, token, song: song.spotify_id
    gateway.create_playlist.side_effect = lambda service, token, name, description=None: PLAYLIST
    for method in ('resolve_track', 'create_playlist', 'sync_tracks'):
        monkeypatch.setattr(api, method, getattr(gateway, method))
    round_playlists._deferred.clear()
    return gateway


def login(client, user):
    response = client.post('/users/login',
                           data={'username': user.username, 'password': 'PlaylistPass123!'})
    assert response.status_code == 302


@pytest.mark.parametrize(('name', 'title'), [
    ('80s Music Quiz Round', '80s'),
    ('Musikrunde 03.12. Rover', '03.12. Rover'),
    ('Quiz Answers', 'Mixtape #{id}'),
    (None, 'Mixtape #{id}'),
    ('Summer Hits', 'Summer Hits'),
])
def test_playlist_title_never_reads_like_an_answer_sheet(app, name, title):
    rnd = SimpleNamespace(id=7, name=name, playlist_title=None)
    assert round_playlists.playlist_title(rnd) == title.format(id=7)
    rnd.playlist_title = '  Mein Mix  '
    assert round_playlists.playlist_title(rnd) == 'Mein Mix'


def test_public_due_at_defaults_explicit_date_and_planned_quiz(app):
    owner = make_user('due')
    rnd = make_round(owner)
    assert rnd.created_at + timedelta(days=14) == round_playlists.public_due_at(rnd)

    quiz_date = datetime.utcnow() + timedelta(days=30)
    db.session.add(PlannedQuizRound(quiz_date=quiz_date, round_id=rnd.id, status='planned'))
    db.session.commit()
    assert round_playlists.public_due_at(rnd) == quiz_date + timedelta(days=1)

    rnd.playlist_public_after = datetime(2026, 1, 1)
    assert round_playlists.public_due_at(rnd) == datetime(2026, 1, 1)
    assert round_playlists.should_be_public(rnd)


def test_auto_sync_creates_private_then_updates_and_publishes(app, provider):
    owner = make_user('auto')
    rnd = make_round(owner)

    assert round_playlists.auto_sync_round(rnd) == 'synced'
    provider.create_playlist.assert_called_once_with(
        'spotify', 'token-auto', '80s', round_playlists.PLAYLIST_DESCRIPTION)
    assert provider.sync_tracks.call_args.kwargs['public'] is False
    row = round_playlists.owner_playlist(rnd)
    assert (row.status, row.is_public, row.synced_songs) == ('ready', False, rnd.songs)

    assert round_playlists.auto_sync_round(rnd) == 'current'
    assert provider.sync_tracks.call_count == 1

    rnd.songs = rnd.songs.split(',')[0]
    db.session.commit()
    assert round_playlists.auto_sync_round(rnd) == 'synced'
    assert provider.sync_tracks.call_count == 2

    rnd.playlist_public_after = datetime.utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert round_playlists.auto_sync_round(rnd) == 'synced'
    assert provider.sync_tracks.call_args.kwargs['public'] is True
    assert round_playlists.owner_playlist(rnd).is_public is True
    assert provider.create_playlist.call_count == 1


def test_only_the_owner_playlist_goes_public(app, provider):
    owner = make_user('owner-pub')
    other = make_user('other-pub')
    rnd = make_round(owner, created_days_ago=30)
    round_playlists.export_round_playlist(rnd, other.id, 'spotify', other.spotify_id, 'token')
    assert provider.sync_tracks.call_args.kwargs['public'] is False
    round_playlists.export_round_playlist(rnd, owner.id, 'spotify', owner.spotify_id, 'token')
    assert provider.sync_tracks.call_args.kwargs['public'] is True


def test_provider_error_is_recorded_and_retried_later(app, provider):
    owner = make_user('fails')
    rnd = make_round(owner)
    provider.sync_tracks.side_effect = api.PlaylistProviderError('Spotify said no.')
    assert round_playlists.auto_sync_round(rnd) == 'failed'
    row = round_playlists.owner_playlist(rnd)
    assert row.last_error == 'Spotify said no.'
    assert round_playlists.public_playlist_status(rnd)['last_error'] == 'Spotify said no.'

    provider.sync_tracks.side_effect = None
    assert round_playlists.auto_sync_round(rnd) == 'backoff'
    later = datetime.utcnow() + timedelta(hours=2)
    assert round_playlists.auto_sync_round(rnd, later) == 'synced'
    assert round_playlists.owner_playlist(rnd).last_error is None


def test_sweep_respects_limit_and_skips_unlinked_and_tokenless_owners(app, provider, monkeypatch):
    owner = make_user('sweeper')
    tokenless = make_user('tokenless')
    tokenless.spotify_token = None
    tokenless.spotify_refresh_token = None
    db.session.commit()
    unlinked = make_user('unlinked', spotify=False)
    rounds = [make_round(owner, name=f'Hits {i}') for i in range(3)]
    make_round(tokenless, name='No token')
    make_round(unlinked, name='No account')
    make_round(None, name='No owner')

    assert round_playlists.sweep(limit=2) == 2
    assert round_playlists.sweep(limit=2) == 1
    assert round_playlists.sweep(limit=2) == 0
    assert {r.round_id for r in RoundPlaylist.query.all()} == {r.id for r in rounds}


def test_unmatched_round_is_deferred_instead_of_retried_every_sweep(app, provider):
    owner = make_user('unmatched')
    rnd = make_round(owner)
    provider.resolve_track.side_effect = lambda service, token, song: None
    assert round_playlists.auto_sync_round(rnd) == 'unmatched'
    assert round_playlists.auto_sync_round(rnd) == 'current'
    assert round_playlists.sweep(limit=5) == 0


def test_round_page_shows_public_playlist_and_publish_now(app, client, provider):
    owner = make_user('page')
    rnd = make_round(owner)
    login(client, owner)
    page = client.get(f'/rounds/{rnd.id}')
    assert b'Public Spotify playlist' in page.data
    assert b'Make public now' in page.data
    assert b'Review State' not in page.data

    response = client.post(f'/rounds/{rnd.id}/public-playlist', data={'action': 'publish_now'},
                           follow_redirects=True)
    assert response.status_code == 200
    assert b'It is public now.' in response.data
    assert provider.sync_tracks.call_args.kwargs['public'] is True
    assert db.session.get(Round, rnd.id).playlist_public_after is not None

    response = client.post(f'/rounds/{rnd.id}/public-playlist', data={
        'action': 'save', 'playlist_title': 'Feierabend', 'playlist_public_after': '2099-01-01',
    }, follow_redirects=True)
    saved = db.session.get(Round, rnd.id)
    assert saved.playlist_title == 'Feierabend'
    assert saved.playlist_public_after == datetime(2099, 1, 1)
    assert provider.sync_tracks.call_args.kwargs == {
        'account_id': owner.spotify_id, 'public': False, 'name': 'Feierabend'}

    bad = client.post(f'/rounds/{rnd.id}/public-playlist',
                      data={'action': 'save', 'playlist_public_after': 'soon'})
    assert bad.status_code == 303
    assert db.session.get(Round, rnd.id).playlist_public_after == datetime(2099, 1, 1)


def test_review_route_is_gone(app, client):
    owner = make_user('noreview')
    rnd = make_round(owner)
    login(client, owner)
    response = client.post(f'/rounds/{rnd.id}/review', data={'review_status': 'approved'})
    assert response.status_code in (404, 405)


def _wire(monkeypatch, *responses):
    calls = []
    replies = iter(responses)

    class Response:
        def __init__(self, payload, status=200):
            self.payload, self.status_code = payload, status

        def json(self):
            if self.payload is None:
                raise ValueError('empty body')
            return self.payload

    def request(method, url, **kwargs):
        calls.append((method, urlsplit(url).path, kwargs))
        payload, status = next(replies)
        return Response(payload, status)

    monkeypatch.setattr(api.requests, 'request', request)
    return calls


def test_spotify_sync_updates_visibility_and_name_in_one_request(monkeypatch):
    calls = _wire(monkeypatch, ({'owner': {'id': 'self'}, 'public': False}, 200),
                  (None, 200), ({'snapshot_id': 's'}, 200))
    api.sync_tracks('spotify', 'token', PLAYLIST, ['A' * 22], account_id='self',
                    public=True, name='Mixtape')
    assert [(m, p) for m, p, _ in calls] == [
        ('GET', f'/v1/playlists/{PLAYLIST}'), ('PUT', f'/v1/playlists/{PLAYLIST}'),
        ('PUT', f'/v1/playlists/{PLAYLIST}/items'),
    ]
    assert calls[1][2]['json'] == {'public': True, 'name': 'Mixtape'}


def test_spotify_create_sends_neutral_description(monkeypatch):
    calls = _wire(monkeypatch, ({'id': PLAYLIST}, 201))
    assert api.create_playlist('spotify', 'token', 'Mix', 'Handpicked') == PLAYLIST
    assert calls[0][2]['json'] == {'name': 'Mix', 'public': False, 'description': 'Handpicked'}


def test_sweep_logs_a_heartbeat(app, caplog):
    import logging
    with app.app_context(), caplog.at_level(logging.INFO, logger=round_playlists.logger.name):
        assert round_playlists.sweep(limit=5) == 0
    assert 'Round playlist sweep: synced=0, failed=0' in caplog.text


def test_sweep_reports_rounds_waiting_to_retry(app, provider, caplog):
    import logging
    owner = make_user('waits')
    rnd = make_round(owner)
    provider.sync_tracks.side_effect = api.PlaylistProviderError('Gone.', request='PUT playlists/x/items')
    assert round_playlists.auto_sync_round(rnd) == 'failed'
    provider.sync_tracks.side_effect = None
    with caplog.at_level(logging.INFO, logger=round_playlists.logger.name):
        round_playlists.sweep(limit=5)
    assert 'backoff=1' in caplog.text
    assert f'{rnd.id}: Gone. (PUT playlists/x/items)' in caplog.text


def test_sweeper_disabled_in_tests(app):
    assert round_playlists.start_sweeper(app) is None


def test_publishing_migration_adds_columns(tmp_path, monkeypatch):
    from tests.test_migrations import _column_names, _legacy_app

    database_path = tmp_path / 'legacy-playlists.db'
    with sqlite3.connect(database_path) as conn:
        conn.execute('CREATE TABLE round (id INTEGER PRIMARY KEY, songs TEXT NOT NULL)')
        conn.execute('CREATE TABLE round_playlist (id INTEGER PRIMARY KEY, round_id INTEGER)')

    app = _legacy_app(database_path)
    with app.app_context():
        from migrations import add_round_playlist_publishing

        assert add_round_playlist_publishing.run_migration() is True
        assert add_round_playlist_publishing.run_migration() is None

    assert {'playlist_title', 'playlist_public_after'} <= set(_column_names(database_path, 'round'))
    assert {'is_public', 'synced_songs', 'synced_title', 'last_error', 'last_attempt_at'} <= set(
        _column_names(database_path, 'round_playlist'))
