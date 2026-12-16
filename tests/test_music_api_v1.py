"""Contract tests for the versioned music API (/api/v1).

Every response is validated against the component schemas of
``musicround/contracts/music-api-v1.openapi.json``. Quizarium keeps a copy of
that document and a recorded sample for its consumer-side contract test,
so a change that fails here is a breaking change for Quizarium.
"""

import json
import os
import secrets
from pathlib import Path

import jsonschema
import pytest

from musicround.models import Round, RoundPlaylist, Song, Tag, User, db
from musicround.routes import api_v1
from musicround.services import music_api

SCHEMA_PATH = (Path(__file__).resolve().parents[1]
               / 'musicround' / 'contracts' / 'music-api-v1.openapi.json')
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding='utf-8'))
TEST_PASSWORD = secrets.token_urlsafe(16)
TOKEN = 'music-api-test-token'
AUDIO_TOKEN = 'music-api-audio-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}


def assert_contract(payload, definition):
    """Validate a payload against one ``$defs`` entry of the v1 schema."""
    schema = {'$ref': f'#/components/schemas/{definition}', 'components': SCHEMA['components']}
    jsonschema.validate(payload, schema)


@pytest.fixture(autouse=True)
def api_config(app):
    api_v1._AUTH_FAILURES.clear()
    api_v1._REQUESTS.clear()
    app.config.update(MUSIC_API_TOKEN=TOKEN, MUSIC_API_AUDIO_TOKEN=None, MCP_BEARER_TOKEN=None,
                      MUSIC_API_READ_TOKEN=None,
                      MUSIC_API_TOKENS=None, MUSIC_API_RATE_LIMIT_PER_MINUTE=120)
    yield
    api_v1._AUTH_FAILURES.clear()
    api_v1._REQUESTS.clear()


@pytest.fixture
def catalog(app):
    rock = Tag(name='rock')
    songs = [
        Song(title='Take on Me', artist='a-ha', year=1985, genre='Pop', spotify_id='2WfaOiMkCvy7F5fcp2zZ8L',
             deezer_id=664107, isrc='NOA008400010', preview_url='https://cdn.example/preview.mp3'),
        Song(title='Back In Black', artist='AC/DC', year=1980, genre='Rock', deezer_id=92720102),
        Song(title='Song 2', artist='Blur', year=1997, genre='Rock'),
    ]
    songs[1].tags.append(rock)
    db.session.add_all(songs)
    db.session.commit()
    sent = Round(name='Pub Night', round_type='manual', round_criteria_used='Manual',
                 songs=f'{songs[1].id},{songs[0].id}', review_status='sent')
    draft = Round(name='Draft', round_type='manual', round_criteria_used='Manual',
                  songs=f'{songs[2].id}')
    db.session.add_all([sent, draft])
    db.session.commit()
    return {'songs': songs, 'sent': sent, 'draft': draft}


def test_discovery_is_public_and_versioned(client):
    response = client.get('/api/v1')
    assert response.status_code == 200
    assert response.json['api_version'].startswith('1.')
    assert response.headers['X-Music-API-Version'] == response.json['api_version']


@pytest.mark.parametrize('path', ['/api/v1/songs?q=a', '/api/v1/catalog', '/api/v1/rounds/1',
                                  '/api/v1/rounds/1/playlist'])
def test_metadata_endpoints_require_bearer_token(client, path):
    response = client.get(path)
    assert response.status_code == 401
    assert response.headers['WWW-Authenticate'] == 'Bearer'
    assert_contract(response.json, 'Error')
    assert client.get(path, headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_failed_tokens_are_rate_limited(client, app):
    app.config['AUTOMATION_RATE_LIMIT_ATTEMPTS'] = 2
    for _ in range(2):
        client.get('/api/v1/catalog', headers={'Authorization': 'Bearer nope'})
    assert client.get('/api/v1/catalog', headers=AUTH).status_code == 429


def test_unconfigured_token_fails_closed(client, app):
    app.config.update(MUSIC_API_TOKEN=None, MCP_BEARER_TOKEN=None)
    assert client.get('/api/v1/catalog', headers=AUTH).status_code == 503


def test_mcp_bearer_token_is_accepted_when_music_token_is_unset(client, app, catalog):
    app.config.update(MUSIC_API_TOKEN=None, MCP_BEARER_TOKEN='shared-mcp-token')
    response = client.get('/api/v1/catalog', headers={'Authorization': 'Bearer shared-mcp-token'})
    assert response.status_code == 200


def test_search_songs_contract(client, catalog):
    response = client.get('/api/v1/songs?q=take&limit=5', headers=AUTH)
    assert response.status_code == 200
    assert_contract(response.json, 'SongSearchResult')
    song = response.json['songs'][0]
    assert (song['artist'], song['title']) == ('a-ha', 'Take on Me')
    assert song['has_preview'] is True
    assert 'preview_url' not in song
    assert song['links'] == {
        'spotify': 'https://open.spotify.com/track/2WfaOiMkCvy7F5fcp2zZ8L',
        'deezer': 'https://www.deezer.com/track/664107',
    }


def test_search_rejects_out_of_range_limit(client, catalog):
    response = client.get('/api/v1/songs?q=a&limit=1000', headers=AUTH)
    assert response.status_code == 400
    assert_contract(response.json, 'Error')


def test_catalog_paginates_with_stable_cursor(client, catalog):
    first = client.get('/api/v1/catalog?limit=2', headers=AUTH)
    assert first.status_code == 200
    assert_contract(first.json, 'CatalogPage')
    assert first.json['total'] == 3
    assert len(first.json['rows']) == 2
    cursor = first.json['next_cursor']
    assert cursor
    second = client.get(f'/api/v1/catalog?limit=2&cursor={cursor}', headers=AUTH)
    assert_contract(second.json, 'CatalogPage')
    assert second.json['next_cursor'] is None
    ids = [row['id'] for row in first.json['rows'] + second.json['rows']]
    assert ids == sorted(ids) and len(set(ids)) == 3


def test_catalog_sent_rounds_scope_replaces_snapshot(client, catalog):
    response = client.get('/api/v1/catalog?scope=sent_rounds', headers=AUTH)
    assert_contract(response.json, 'CatalogPage')
    pairs = {(row['artist'], row['title']) for row in response.json['rows']}
    assert pairs == {('a-ha', 'Take on Me'), ('AC/DC', 'Back In Black')}
    assert next(r for r in response.json['rows'] if r['artist'] == 'AC/DC')['tags'] == ['rock']


def test_catalog_etag_and_conditional_get(client, catalog):
    first = client.get('/api/v1/catalog', headers=AUTH)
    etag = first.headers['ETag']
    assert etag.startswith('"v1-')
    cached = client.get('/api/v1/catalog', headers={**AUTH, 'If-None-Match': etag})
    assert cached.status_code == 304
    assert cached.headers['ETag'] == etag

    db.session.add(Song(title='Everlong', artist='Foo Fighters'))
    db.session.commit()
    changed = client.get('/api/v1/catalog', headers={**AUTH, 'If-None-Match': etag})
    assert changed.status_code == 200
    assert changed.headers['ETag'] != etag


@pytest.mark.parametrize('query', ['scope=everything', 'cursor=abc', 'limit=0'])
def test_catalog_rejects_invalid_parameters(client, catalog, query):
    response = client.get(f'/api/v1/catalog?{query}', headers=AUTH)
    assert response.status_code == 400
    assert_contract(response.json, 'Error')


def test_get_round_and_playlist_links(client, catalog):
    rnd = catalog['sent']
    owner = User(username='qm', email='qm@example.test')
    owner.password = TEST_PASSWORD
    db.session.add(owner)
    db.session.commit()
    db.session.add(RoundPlaylist(round_id=rnd.id, user_id=owner.id, provider='spotify',
                                 account_id='acct', playlist_id='37i9dQZF1DX', status='ready'))
    db.session.add(RoundPlaylist(round_id=rnd.id, user_id=owner.id, provider='deezer',
                                 account_id='acct', playlist_id='123', status='creating'))
    db.session.commit()

    response = client.get(f'/api/v1/rounds/{rnd.id}', headers=AUTH)
    assert response.status_code == 200
    assert_contract(response.json, 'RoundResponse')
    tracks = response.json['round']['tracks']
    assert [(t['position'], t['artist']) for t in tracks] == [(1, 'AC/DC'), (2, 'a-ha')]
    assert response.json['round']['playlists'] == [{
        'provider': 'spotify', 'playlist_id': '37i9dQZF1DX',
        'url': 'https://open.spotify.com/playlist/37i9dQZF1DX',
    }]
    assert 'owner' not in response.json['round']

    playlist = client.get(f'/api/v1/rounds/{rnd.id}/playlist', headers=AUTH)
    assert_contract(playlist.json, 'RoundPlaylistResponse')
    assert playlist.json['tracks'][1]['links']['spotify'].startswith('https://open.spotify.com/track/')


def test_unknown_round_is_404(client):
    response = client.get('/api/v1/rounds/999', headers=AUTH)
    assert response.status_code == 404
    assert_contract(response.json, 'Error')


def test_build_round_with_explicit_songs(client, catalog):
    ids = [catalog['songs'][2].id, catalog['songs'][0].id]
    response = client.post('/api/v1/rounds', headers=AUTH,
                           json={'name': 'Kit Round', 'song_ids': ids})
    assert response.status_code == 201
    assert_contract(response.json, 'RoundResponse')
    assert response.headers['Location'] == f"/api/v1/rounds/{response.json['round']['id']}"
    assert [t['id'] for t in response.json['round']['tracks']] == ids
    assert response.json['round']['review_status'] == 'draft'


def test_build_random_round_and_validation(client, catalog):
    response = client.post('/api/v1/rounds', headers=AUTH, json={'count': 2})
    assert response.status_code == 201
    assert len(response.json['round']['tracks']) == 2
    assert client.post('/api/v1/rounds', headers=AUTH, json={'round_type': 'x'}).status_code == 400
    assert client.post('/api/v1/rounds', headers=AUTH, data='nope').status_code == 400
    assert client.post('/api/v1/rounds', json={'count': 2}).status_code == 401


def _write_mp3(app, round_id):
    from musicround.helpers.storage_health import round_mp3_path
    path = round_mp3_path(round_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as handle:
        handle.write(b'ID3fake')
    return path


def test_audio_is_not_unlocked_by_metadata_token(client, app, catalog):
    rnd = catalog['sent']
    _write_mp3(app, rnd.id)
    assert client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=AUTH).status_code == 503
    app.config['MUSIC_API_AUDIO_TOKEN'] = AUDIO_TOKEN
    response = client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=AUTH)
    assert response.status_code == 403
    assert response.json['error']['code'] == 'insufficient_scope'


def test_audio_with_audio_token(client, app, catalog):
    rnd = catalog['sent']
    app.config['MUSIC_API_AUDIO_TOKEN'] = AUDIO_TOKEN
    headers = {'Authorization': f'Bearer {AUDIO_TOKEN}'}
    assert client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=headers).status_code == 404
    _write_mp3(app, rnd.id)
    response = client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=headers)
    assert response.status_code == 200
    assert response.mimetype == 'audio/mpeg'
    assert response.headers['Cache-Control'] == 'private, no-store'
    # The audio token also works for metadata, so one own-use client needs one secret.
    assert client.get('/api/v1/catalog', headers=headers).status_code == 200


def test_audio_for_logged_in_owner(client, app, catalog):
    owner = User(username='owner', email='owner@example.test')
    owner.password = TEST_PASSWORD
    other = User(username='other', email='other@example.test')
    other.password = TEST_PASSWORD
    db.session.add_all([owner, other])
    db.session.commit()
    rnd = catalog['sent']
    rnd.user_id = owner.id
    db.session.commit()
    _write_mp3(app, rnd.id)

    client.post('/users/login', data={'username': 'other', 'password': TEST_PASSWORD})
    assert client.get(f'/api/v1/rounds/{rnd.id}/audio').status_code == 404
    client.get('/users/logout')
    client.post('/users/login', data={'username': 'owner', 'password': TEST_PASSWORD})
    assert client.get(f'/api/v1/rounds/{rnd.id}/audio').status_code == 200


def test_mcp_tools_share_the_v1_service_layer(app, catalog, monkeypatch):
    from musicround import mcp_server

    monkeypatch.setattr(mcp_server, '_app', lambda: app)
    page = mcp_server.music_catalog_page(scope='sent_rounds')
    assert_contract(page, 'CatalogPage')
    assert_contract(mcp_server.music_round(catalog['sent'].id), 'RoundResponse')
    # The legacy MCP find_songs shape Quizarium reads today stays intact.
    legacy = mcp_server.find_songs(query='Blur', limit=8)
    assert {'title', 'artist'} <= set(legacy['songs'][0])


def test_openapi_document_is_served_and_matches_version(client):
    response = client.get('/api/v1/openapi.json')
    assert response.status_code == 200
    assert response.json['openapi'].startswith('3.1')
    assert response.json['info']['version'] == music_api.API_VERSION
    jsonschema.Draft202012Validator.check_schema(
        {'$defs': response.json['components']['schemas']})
    routes = {rule.rule.removeprefix('/api/v1').replace('<int:round_id>', '{id}')
              for rule in client.application.url_map.iter_rules()
              if rule.rule.startswith('/api/v1/') and rule.rule != '/api/v1/'}
    assert routes - {'/openapi.json'} == set(response.json['paths'])


def test_scoped_tokens(client, app, catalog):
    app.config.update(MUSIC_API_TOKEN=None,
                      MUSIC_API_TOKENS='kits|read-only|songs:read, writer|rw|songs:read+rounds:write')
    read = {'Authorization': 'Bearer read-only'}
    assert client.get('/api/v1/catalog', headers=read).status_code == 200
    denied = client.post('/api/v1/rounds', headers=read, json={'count': 1})
    assert denied.status_code == 403
    assert 'insufficient_scope' in denied.headers['WWW-Authenticate']
    assert client.post('/api/v1/rounds', headers={'Authorization': 'Bearer rw'},
                       json={'count': 1}).status_code == 201


def test_requests_are_rate_limited_per_principal(client, app, catalog):
    app.config['MUSIC_API_RATE_LIMIT_PER_MINUTE'] = 3
    for _ in range(3):
        assert client.get('/api/v1/catalog', headers=AUTH).status_code == 200
    limited = client.get('/api/v1/catalog', headers=AUTH)
    assert limited.status_code == 429
    assert limited.headers['Retry-After'] == '60'
    assert_contract(limited.json, 'Error')


def test_read_token_reads_catalog_but_cannot_write_or_fetch_audio(client, app, catalog):
    app.config['MUSIC_API_READ_TOKEN'] = 'read-only-secret'
    headers = {'Authorization': 'Bearer read-only-secret'}
    assert client.get('/api/v1/catalog?scope=sent_rounds', headers=headers).status_code == 200
    denied = client.post('/api/v1/rounds', headers=headers, json={'count': 1})
    assert denied.status_code == 403
    assert denied.json['error']['code'] == 'insufficient_scope'
    rnd = catalog['sent']
    _write_mp3(app, rnd.id)
    app.config['MUSIC_API_AUDIO_TOKEN'] = AUDIO_TOKEN
    audio = client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=headers)
    assert audio.status_code == 403


def test_post_audio_starts_generation_and_get_reports_progress(client, app, catalog, monkeypatch):
    from musicround.services import automation

    admin = User(username='admin', email='admin@example.test', is_admin=True)
    admin.password = TEST_PASSWORD
    db.session.add(admin)
    db.session.commit()
    rnd = catalog['sent']
    app.config['MUSIC_API_AUDIO_TOKEN'] = AUDIO_TOKEN
    audio_headers = {'Authorization': f'Bearer {AUDIO_TOKEN}'}
    queued = []
    monkeypatch.setattr(music_api, '_run_in_background', lambda _app, work: queued.append(work))
    calls = []

    def fake_generate(round_id, user_id=None, force_regenerate=True):
        calls.append((round_id, user_id))
        return {'path': _write_mp3(app, round_id)}

    monkeypatch.setattr(automation, 'generate_round_mp3', fake_generate)
    music_api._AUDIO_GENERATING.clear()
    music_api._AUDIO_FAILED.clear()

    started = client.post(f'/api/v1/rounds/{rnd.id}/audio', headers=AUTH)
    assert started.status_code == 202
    assert_contract(started.json, 'AudioJob')
    assert started.json['status'] == 'generating'
    # A second request while it runs does not start another render.
    assert client.post(f'/api/v1/rounds/{rnd.id}/audio', headers=AUTH).status_code == 202
    assert len(queued) == 1
    pending = client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=audio_headers)
    assert pending.status_code == 409
    assert pending.json['error']['code'] == 'generating'

    queued.pop()()
    assert calls == [(rnd.id, admin.id)]
    assert client.get(f'/api/v1/rounds/{rnd.id}/audio', headers=audio_headers).status_code == 200
    ready = client.post(f'/api/v1/rounds/{rnd.id}/audio', headers=AUTH)
    assert ready.status_code == 200
    assert ready.json['status'] == 'ready'


def test_post_audio_reports_failures_and_needs_rounds_write(client, app, catalog, monkeypatch):
    from musicround.services import automation

    admin = User(username='admin2', email='admin2@example.test', is_admin=True)
    admin.password = TEST_PASSWORD
    db.session.add(admin)
    db.session.commit()
    rnd = catalog['sent']
    app.config.update(MUSIC_API_AUDIO_TOKEN=AUDIO_TOKEN, MUSIC_API_READ_TOKEN='read-only-secret')
    music_api._AUDIO_GENERATING.clear()
    music_api._AUDIO_FAILED.clear()
    denied = client.post(f'/api/v1/rounds/{rnd.id}/audio',
                         headers={'Authorization': 'Bearer read-only-secret'})
    assert denied.status_code == 403
    monkeypatch.setattr(music_api, '_run_in_background', lambda _app, work: work())

    def broken(*_args, **_kwargs):
        raise automation.AutomationError('no preview')

    monkeypatch.setattr(automation, 'generate_round_mp3', broken)
    assert client.post(f'/api/v1/rounds/{rnd.id}/audio', headers=AUTH).status_code == 202
    failed = client.get(f'/api/v1/rounds/{rnd.id}/audio',
                        headers={'Authorization': f'Bearer {AUDIO_TOKEN}'})
    assert failed.status_code == 502
    assert failed.json['error']['code'] == 'generation_failed'
    assert client.post('/api/v1/rounds/999999/audio', headers=AUTH).status_code == 404
