"""Regression tests for the security review fixes (auth gates, signups, legacy rounds)."""
import pytest

from musicround import errors as errors_module
from musicround.helpers.auth_helpers import find_or_create_user, signups_allowed
from musicround.models import Round, Song, SystemSetting, User, db

PASSWORD = 'HardeningPass123!'


def _create_user(app, username, is_admin=False):
    with app.app_context():
        user = User(username=username, email=f'{username}@example.com', is_admin=is_admin)
        user.password = PASSWORD
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(client, username):
    response = client.post('/users/login', data={'username': username, 'password': PASSWORD})
    assert response.status_code == 302


def _legacy_round(app, name='Legacy Round'):
    with app.app_context():
        song = Song(title='Legacy Song', artist='Legacy Artist', genre='Rock')
        db.session.add(song)
        db.session.commit()
        round_ = Round(name=name, round_type='genre', round_criteria_used='Rock',
                       songs=str(song.id))
        db.session.add(round_)
        db.session.commit()
        return round_.id


# --- S1/S4: Deezer blueprint and read API require login --------------------------------

DEEZER_GET_PATHS = [
    '/deezer-search',
    '/import-deezer-track',
    '/import-deezer-playlist',
    '/import-deezer-album',
    '/browse-deezer-playlists',
]
DEEZER_POST_PATHS = [
    ('/deezer-search-results', {'search_term': 'abba'}),
    ('/import-deezer-track-result', {'track_id': '1'}),
    ('/import-deezer-playlist', {'playlist_id': '1'}),
    ('/import-deezer-playlist-result', {'playlist_id': '1'}),
    ('/import-deezer-album-result', {'album_id': '1'}),
]


@pytest.mark.parametrize('path', DEEZER_GET_PATHS)
def test_deezer_pages_redirect_anonymous_users_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert '/users/login' in response.headers['Location']


@pytest.mark.parametrize('path,data', DEEZER_POST_PATHS)
def test_deezer_imports_reject_anonymous_users(client, monkeypatch, path, data):
    calls = []
    monkeypatch.setattr('musicround.routes.deezer_routes.ImportHelper.import_item',
                        lambda *args, **kwargs: calls.append(args))
    response = client.post(path, data=data)
    assert response.status_code == 302
    assert '/users/login' in response.headers['Location']
    assert calls == []


def test_deezer_import_still_works_for_logged_in_users(app, client, monkeypatch):
    _create_user(app, 'deezer_importer')
    _login(client, 'deezer_importer')
    calls = []

    def fake_import(service, item_type, item_id):
        calls.append((service, item_type, item_id))
        return {'imported_count': 1, 'skipped_count': 0, 'error_count': 0}

    monkeypatch.setattr('musicround.routes.deezer_routes.ImportHelper.import_item', fake_import)
    response = client.post('/import-deezer-track-result', data={'track_id': '42'})
    assert response.status_code == 302
    assert calls == [('deezer', 'track', '42')]


# --- S2: friendly error endpoint ----------------------------------------------------------

@pytest.fixture
def llm_calls(monkeypatch):
    calls = []

    def fake_generate(error_info, app_obj=None):
        calls.append(error_info)
        return 'Something went wrong, please try again.'

    monkeypatch.setattr('musicround.errors.generate_friendly_error_message', fake_generate)
    errors_module._FRIENDLY_ERROR_CALLS.clear()
    yield calls
    errors_module._FRIENDLY_ERROR_CALLS.clear()


def test_friendly_error_rejects_anonymous_users_without_llm_call(client, llm_calls):
    response = client.post('/api/friendly-error', json={'error_message': 'boom'})
    assert response.status_code == 401
    assert response.get_json()['success'] is False
    assert llm_calls == []


def test_friendly_error_truncates_input_for_logged_in_users(app, client, llm_calls):
    _create_user(app, 'friendly_user')
    _login(client, 'friendly_user')
    response = client.post('/api/friendly-error', json={
        'error_type': 'T' * 5000,
        'error_message': 'M' * 5000,
        'code': '5' * 100,
    })
    assert response.status_code == 200
    assert response.get_json()['success'] is True
    sent = llm_calls[0]
    assert len(sent['error_type']) == errors_module.FRIENDLY_ERROR_FIELD_LIMIT
    assert len(sent['error_message']) == errors_module.FRIENDLY_ERROR_FIELD_LIMIT
    assert len(sent['code']) == 16


def test_friendly_error_handles_non_json_body(app, client, llm_calls):
    _create_user(app, 'friendly_nonjson')
    _login(client, 'friendly_nonjson')
    response = client.post('/api/friendly-error', data='not json')
    assert response.status_code == 200
    assert llm_calls[0]['error_type'] == 'Unknown Error'


def test_friendly_error_is_rate_limited_per_user(app, client, llm_calls):
    app.config['FRIENDLY_ERROR_RATE_LIMIT'] = 2
    _create_user(app, 'friendly_limited')
    _login(client, 'friendly_limited')
    statuses = [client.post('/api/friendly-error', json={}).status_code for _ in range(3)]
    assert statuses == [200, 200, 429]
    assert len(llm_calls) == 2


def test_friendly_error_is_csrf_protected(app, client, llm_calls):
    _create_user(app, 'friendly_csrf')
    _login(client, 'friendly_csrf')
    app.config['WTF_CSRF_ENABLED'] = True
    try:
        response = client.post('/api/friendly-error', json={'error_message': 'boom'})
    finally:
        app.config['WTF_CSRF_ENABLED'] = False
    assert response.status_code == 400
    assert llm_calls == []


# --- S3: signups closed by default ---------------------------------------------------------

def test_signups_allowed_for_first_account_only_by_default(app):
    with app.app_context():
        assert app.config['ALLOW_SIGNUPS'] is False
        assert signups_allowed() is True  # bootstrap: empty user table
    _create_user(app, 'first_admin', is_admin=True)
    with app.app_context():
        assert signups_allowed() is False


def test_signups_follow_config_default_and_admin_setting(app):
    _create_user(app, 'existing_user')
    with app.app_context():
        app.config['ALLOW_SIGNUPS'] = True
        assert signups_allowed() is True
        SystemSetting.set('allow_signups', 'false')
        assert signups_allowed() is False
        app.config['ALLOW_SIGNUPS'] = False
        SystemSetting.set('allow_signups', 'true')
        assert signups_allowed() is True


def test_register_blocked_by_default_once_a_user_exists(app, client):
    _create_user(app, 'existing_member')
    response = client.post('/users/register', data={
        'username': 'intruder',
        'email': 'intruder@example.com',
        'password': 'SecurePass123!',
        'confirm_password': 'SecurePass123!',
    })
    assert response.status_code == 302
    assert '/users/login' in response.headers['Location']
    with app.app_context():
        assert User.query.filter_by(username='intruder').first() is None


def test_oauth_signup_blocked_by_default_once_a_user_exists(app):
    _create_user(app, 'existing_oauth_member')
    with app.app_context():
        user = find_or_create_user(
            {'id': 'new-oauth-id', 'email': 'newcomer@example.com', 'name': 'Newcomer'},
            'authentik',
        )
        assert user is None
        assert User.query.filter_by(email='newcomer@example.com').first() is None


# --- S3: ownerless legacy rounds --------------------------------------------------------------

def test_non_admin_cannot_rename_or_delete_legacy_round(app, client):
    round_id = _legacy_round(app)
    _create_user(app, 'legacy_member')
    _login(client, 'legacy_member')

    assert client.get(f'/rounds/{round_id}').status_code == 200
    rename = client.post(f'/rounds/{round_id}/update-name', data={'round_name': 'Hijacked'})
    delete = client.post(f'/rounds/{round_id}/delete')
    assert rename.status_code == 403
    assert delete.status_code in (302, 403)
    with app.app_context():
        round_ = db.session.get(Round, round_id)
        assert round_ is not None
        assert round_.name == 'Legacy Round'


def test_admin_can_rename_and_delete_legacy_round(app, client):
    round_id = _legacy_round(app)
    _create_user(app, 'legacy_admin', is_admin=True)
    _login(client, 'legacy_admin')

    client.post(f'/rounds/{round_id}/update-name', data={'round_name': 'Renamed'})
    with app.app_context():
        assert db.session.get(Round, round_id).name == 'Renamed'
    client.post(f'/rounds/{round_id}/delete')
    with app.app_context():
        assert db.session.get(Round, round_id) is None
