"""Tests for admin-managed, database-stored music API tokens."""
import re

import pytest

from musicround.models import ApiToken, User, db
from musicround.routes import api_v1

PASSWORD = 'TokenPass123!'


@pytest.fixture(autouse=True)
def _no_env_tokens(app):
    api_v1._AUTH_FAILURES.clear()
    api_v1._REQUESTS.clear()
    app.config.update(MUSIC_API_TOKEN=None, MUSIC_API_AUDIO_TOKEN=None, MCP_BEARER_TOKEN=None,
                      MUSIC_API_READ_TOKEN=None, MUSIC_API_TOKENS=None,
                      MUSIC_API_RATE_LIMIT_PER_MINUTE=120)
    yield
    api_v1._AUTH_FAILURES.clear()
    api_v1._REQUESTS.clear()


def _user(username, is_admin=False):
    user = User(username=username, email=f'{username}@example.com', is_admin=is_admin)
    user.password = PASSWORD
    db.session.add(user)
    db.session.commit()
    return user


def _login(client, username):
    assert client.post('/users/login', data={'username': username, 'password': PASSWORD}).status_code == 302


def _create(client, name='quizarium', scopes=('songs:read', 'rounds:write', 'audio:read')):
    response = client.post('/users/api-tokens', data={'name': name, 'scopes': list(scopes)})
    assert response.status_code == 201
    assert response.headers['Cache-Control'] == 'no-store'
    match = re.search(r'value="(qb_[A-Za-z0-9_\-]+)"', response.get_data(as_text=True))
    assert match, 'plain token must be shown once'
    return match.group(1)


def test_admin_creates_token_stored_hashed_and_shown_once(app, client):
    _user('admin', is_admin=True)
    _login(client, 'admin')
    plain = _create(client)

    token = ApiToken.query.one()
    assert token.token_hash == api_v1.hash_token(plain)
    assert plain not in token.token_hash
    assert token.scope_list == ['songs:read', 'rounds:write', 'audio:read']
    assert token.created_by.username == 'admin'
    listing = client.get('/users/api-tokens').get_data(as_text=True)
    assert 'quizarium' in listing
    assert plain not in listing


def test_database_token_scopes_are_enforced_and_revocation_is_immediate(app, client):
    _user('admin', is_admin=True)
    _login(client, 'admin')
    plain = _create(client, name='reader', scopes=('songs:read',))
    writer = _create(client, name='writer', scopes=('songs:read', 'rounds:write'))
    headers = {'Authorization': f'Bearer {plain}'}

    assert client.get('/api/v1/catalog', headers=headers).status_code == 200
    assert ApiToken.query.filter_by(name='reader').one().last_used_at is not None
    denied = client.post('/api/v1/rounds', headers=headers, json={'count': 1})
    assert denied.status_code == 403
    assert denied.json['error']['code'] == 'insufficient_scope'
    assert client.post('/api/v1/rounds', headers={'Authorization': f'Bearer {writer}'},
                       json={'count': 1}).status_code != 401

    token = ApiToken.query.filter_by(name='reader').one()
    assert client.post(f'/users/api-tokens/{token.id}/revoke').status_code == 302
    assert db.session.get(ApiToken, token.id).revoked_at is not None
    assert client.get('/api/v1/catalog', headers=headers).status_code == 401


def test_unknown_scopes_are_dropped_and_non_admins_are_refused(app, client):
    _user('admin', is_admin=True)
    _user('player')
    _login(client, 'player')
    refused = client.post('/users/api-tokens', data={'name': 'x', 'scopes': ['songs:read']})
    assert refused.status_code in (302, 403)
    assert ApiToken.query.count() == 0

    client.get('/users/logout')
    _login(client, 'admin')
    bad = client.post('/users/api-tokens', data={'name': 'x', 'scopes': ['admin:all']})
    assert bad.status_code == 400
    assert ApiToken.query.count() == 0


def test_database_token_overrides_scopes_of_same_env_secret(app, client):
    app.config['MUSIC_API_READ_TOKEN'] = 'shared-secret'
    headers = {'Authorization': 'Bearer shared-secret'}
    assert client.post('/api/v1/rounds', headers=headers, json={'count': 1}).status_code in (403, 503)

    db.session.add(ApiToken(name='quizarium', token_hash=api_v1.hash_token('shared-secret'),
                            token_prefix='shared-sec', scopes='songs:read+rounds:write+audio:read'))
    db.session.commit()
    assert client.post('/api/v1/rounds', headers=headers, json={'count': 1}).status_code not in (401, 403, 503)
