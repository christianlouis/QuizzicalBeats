"""Tests for the "one feel" UX round: MP3 jobs, round search/duplicate, imports, signup."""
import os
from datetime import datetime, timedelta

import pytest

from musicround.helpers.service_links import parse_item_id
from musicround.helpers.storage_health import round_mp3_path
from musicround.models import Round, RoundExport, RoundShare, Song, User, UserInvite, db
from musicround.routes import rounds as rounds_routes
from musicround.services.automation import AutomationError

PASSWORD = 'UxPass123!'


def _user(app, username, is_admin=False):
    with app.app_context():
        user = User.query.filter_by(username=username).first()
        if user is None:
            user = User(username=username, email=f'{username}@example.com', is_admin=is_admin)
            user.password = PASSWORD
            db.session.add(user)
            db.session.commit()
        return user.id


def _login(app, client, username, is_admin=False):
    user_id = _user(app, username, is_admin=is_admin)
    client.post('/users/login', data={'username': username, 'password': PASSWORD})
    return user_id


def _round(app, owner_id, name='Rover Night', criteria='Rock', song_count=8, **extra):
    with app.app_context():
        songs = []
        for index in range(song_count):
            song = Song(title=f'{name} song {index}', artist='Band', genre='Rock')
            db.session.add(song)
            songs.append(song)
        db.session.flush()
        round_ = Round(
            name=name,
            round_type='Genre',
            round_criteria_used=criteria,
            songs=','.join(str(song.id) for song in songs),
            user_id=owner_id,
            **extra,
        )
        db.session.add(round_)
        db.session.commit()
        return round_.id


# --- rounds list: search and duplicate ---------------------------------------

def test_rounds_list_search_filters_by_name_and_theme(app, client):
    owner = _login(app, client, 'searcher')
    _round(app, owner, name='Christmas Classics', criteria='Pop')
    _round(app, owner, name='Rover 17 December', criteria='Eighties')
    _round(app, owner, name='Another', criteria='Eighties')

    body = client.get('/rounds/?q=christmas').get_data(as_text=True)
    assert 'Christmas Classics' in body
    assert 'Rover 17 December' not in body

    body = client.get('/rounds/?q=eighties').get_data(as_text=True)
    assert 'Rover 17 December' in body and 'Another' in body
    assert 'Christmas Classics' not in body


def test_rounds_list_search_treats_wildcards_literally(app, client):
    owner = _login(app, client, 'wildcard')
    _round(app, owner, name='100% Hits')
    _round(app, owner, name='Plain round')

    body = client.get('/rounds/?q=%25').get_data(as_text=True)
    assert '100% Hits' in body
    assert 'Plain round' not in body


def test_rounds_list_search_does_not_leak_private_rounds(app, client):
    other = _user(app, 'other_owner')
    _round(app, other, name='Secret Theme Night')
    _login(app, client, 'nosy')

    body = client.get('/rounds/?q=secret').get_data(as_text=True)
    assert 'Secret Theme Night' not in body
    assert 'No rounds match' in body


def test_rounds_list_offers_duplicate_and_drops_internal_columns(app, client):
    owner = _login(app, client, 'lister')
    _round(app, owner, name='Listed Round')

    body = client.get('/rounds/').get_data(as_text=True)
    assert 'Duplicate' in body
    assert '>Criteria<' not in body
    assert '>ID<' not in body


def test_duplicate_round_creates_private_copy_for_current_user(app, client):
    owner = _user(app, 'original_owner')
    round_id = _round(app, owner, name='Shared Original', visibility='shared',
                      mp3_generated=True, pdf_generated=True)
    viewer = _login(app, client, 'copier')
    with app.app_context():
        db.session.add(RoundShare(round_id=round_id, user_id=viewer, role='viewer'))
        db.session.commit()

    response = client.post(f'/rounds/{round_id}/duplicate')

    assert response.status_code == 302
    with app.app_context():
        source = db.session.get(Round, round_id)
        copy = Round.query.filter(Round.id != round_id).one()
        assert copy.user_id == viewer
        assert copy.visibility == 'private'
        assert copy.name == 'Copy of Shared Original'
        assert copy.songs == source.songs
        assert not copy.mp3_generated and not copy.pdf_generated
        assert copy.public_token is None
        assert response.headers['Location'].endswith(f'/rounds/{copy.id}')


def test_duplicate_round_hides_rounds_the_user_cannot_see(app, client):
    other = _user(app, 'private_owner')
    round_id = _round(app, other, name='Not Yours')
    _login(app, client, 'intruder')

    response = client.post(f'/rounds/{round_id}/duplicate')

    assert response.status_code == 404
    with app.app_context():
        assert Round.query.count() == 1


def test_duplicate_round_requires_login(app, client):
    owner = _user(app, 'anon_owner')
    round_id = _round(app, owner)

    response = client.post(f'/rounds/{round_id}/duplicate')

    assert response.status_code in (302, 401)
    with app.app_context():
        assert Round.query.count() == 1


# --- background MP3 jobs ------------------------------------------------------

@pytest.fixture
def sync_jobs(monkeypatch):
    """Run MP3 jobs inline, in their own app context (own DB session) like the thread."""
    def run(app, work):
        with app.app_context():
            work()
    monkeypatch.setattr(rounds_routes, '_run_mp3_job_in_background', run)


def _fake_generate(app, round_id):
    def generate(rid, user_id=None, force_regenerate=True):
        path = round_mp3_path(rid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(b'ID3 fake mp3')
        round_ = db.session.get(Round, rid)
        round_.mp3_generated = True
        db.session.commit()
        return {'round_id': rid, 'path': path, 'bytes': 12}
    return generate


def test_mp3_job_runs_and_status_reports_ready(app, client, monkeypatch, sync_jobs):
    owner = _login(app, client, 'producer')
    round_id = _round(app, owner)
    calls = []

    def generate(rid, user_id=None, force_regenerate=True):
        calls.append((rid, user_id))
        return _fake_generate(app, round_id)(rid, user_id, force_regenerate)

    monkeypatch.setattr(rounds_routes.automation, 'generate_round_mp3', generate)

    response = client.post(f'/rounds/{round_id}/mp3/start',
                           headers={'X-Requested-With': 'XMLHttpRequest'})
    assert response.status_code == 202
    assert response.get_json()['status'] == 'running'
    assert calls == [(round_id, owner)]

    status = client.get(f'/rounds/{round_id}/mp3/status').get_json()
    assert status['status'] == 'ready'
    assert status['download_url'].endswith(f'/rounds/download/mp3/round_{round_id}')
    assert status['m4a_url']
    with app.app_context():
        job = RoundExport.query.filter_by(round_id=round_id, export_type='mp3').one()
        assert job.status == 'success'
        assert job.processed_at is not None


def test_mp3_job_reuses_existing_file_without_force(app, client, monkeypatch, sync_jobs):
    owner = _login(app, client, 'reuser')
    round_id = _round(app, owner, mp3_generated=True)
    path = round_mp3_path(round_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as handle:
        handle.write(b'ID3')
    monkeypatch.setattr(rounds_routes.automation, 'generate_round_mp3',
                        lambda *a, **k: pytest.fail('should not regenerate'))

    response = client.post(f'/rounds/{round_id}/mp3/start')

    assert response.status_code == 200
    assert response.get_json()['status'] == 'ready'


def test_mp3_job_joins_running_job_instead_of_starting_another(app, client, monkeypatch, sync_jobs):
    owner = _login(app, client, 'joiner')
    round_id = _round(app, owner)
    with app.app_context():
        db.session.add(RoundExport(round_id=round_id, user_id=owner, export_type='mp3',
                                   status='processing', timestamp=datetime.utcnow()))
        db.session.commit()
    monkeypatch.setattr(rounds_routes.automation, 'generate_round_mp3',
                        lambda *a, **k: pytest.fail('should not start a second job'))

    response = client.post(f'/rounds/{round_id}/mp3/start', data={'force': 'true'})

    assert response.status_code == 202
    assert response.get_json()['status'] == 'running'
    with app.app_context():
        assert RoundExport.query.filter_by(export_type='mp3').count() == 1


def test_mp3_job_failure_is_reported_with_safe_message(app, client, monkeypatch, sync_jobs):
    owner = _login(app, client, 'failer')
    round_id = _round(app, owner)

    def generate(*args, **kwargs):
        raise RuntimeError('boom token=secret-value')

    monkeypatch.setattr(rounds_routes.automation, 'generate_round_mp3', generate)

    client.post(f'/rounds/{round_id}/mp3/start')
    status = client.get(f'/rounds/{round_id}/mp3/status').get_json()

    assert status['status'] == 'failed'
    assert 'secret-value' not in status['error']
    assert status['error'] == rounds_routes.ROUND_MP3_EXPORT_ERROR


def test_mp3_job_reports_automation_error_text(app, client, monkeypatch, sync_jobs):
    owner = _login(app, client, 'previewless')
    round_id = _round(app, owner)

    def generate(*args, **kwargs):
        raise AutomationError(rounds_routes.ROUND_MP3_PREVIEW_MISSING_ERROR)

    monkeypatch.setattr(rounds_routes.automation, 'generate_round_mp3', generate)

    client.post(f'/rounds/{round_id}/mp3/start')
    status = client.get(f'/rounds/{round_id}/mp3/status').get_json()

    assert status['error'] == rounds_routes.ROUND_MP3_PREVIEW_MISSING_ERROR


def test_stale_mp3_job_is_closed_as_failed(app, client):
    owner = _login(app, client, 'stale')
    round_id = _round(app, owner)
    with app.app_context():
        db.session.add(RoundExport(round_id=round_id, user_id=owner, export_type='mp3',
                                   status='processing',
                                   timestamp=datetime.utcnow() - timedelta(hours=1)))
        db.session.commit()

    status = client.get(f'/rounds/{round_id}/mp3/status').get_json()

    assert status['status'] == 'failed'
    assert status['error'] == rounds_routes.ROUND_MP3_JOB_TIMEOUT_ERROR


def test_mp3_job_rejects_empty_round(app, client, sync_jobs):
    owner = _login(app, client, 'emptyround')
    round_id = _round(app, owner, song_count=0)

    response = client.post(f'/rounds/{round_id}/mp3/start')

    assert response.status_code == 400


def test_mp3_job_routes_check_access(app, client, monkeypatch, sync_jobs):
    owner = _user(app, 'mp3_owner')
    private_id = _round(app, owner, name='Private')
    viewer_round = _round(app, owner, name='Viewer only', visibility='shared')
    viewer = _login(app, client, 'mp3_viewer')
    with app.app_context():
        db.session.add(RoundShare(round_id=viewer_round, user_id=viewer, role='viewer'))
        db.session.commit()
    monkeypatch.setattr(rounds_routes.automation, 'generate_round_mp3',
                        lambda *a, **k: pytest.fail('no access, no job'))

    assert client.post(f'/rounds/{private_id}/mp3/start').status_code == 404
    assert client.get(f'/rounds/{private_id}/mp3/status').status_code == 404
    # Viewers may watch the status but not produce files.
    assert client.post(f'/rounds/{viewer_round}/mp3/start').status_code == 403
    assert client.get(f'/rounds/{viewer_round}/mp3/status').status_code == 200


def test_mp3_job_routes_require_login(app, client):
    owner = _user(app, 'anon_mp3_owner')
    round_id = _round(app, owner)

    assert client.post(f'/rounds/{round_id}/mp3/start').status_code in (302, 401)
    assert client.get(f'/rounds/{round_id}/mp3/status').status_code in (302, 401)


def test_round_page_uses_background_mp3_job(app, client):
    owner = _login(app, client, 'pageviewer')
    round_id = _round(app, owner)

    body = client.get(f'/rounds/{round_id}').get_data(as_text=True)

    assert f'/rounds/{round_id}/mp3/start' in body
    assert f'/rounds/{round_id}/mp3/status' in body
    assert 'mp3-job-status' in body


# --- static Tailwind ----------------------------------------------------------

def test_pages_load_built_tailwind_instead_of_cdn_script(app, client):
    body = client.get('/users/login').get_data(as_text=True)

    assert 'cdn.tailwindcss.com' not in body
    assert '/static/css/tailwind.css' in body
    css_path = os.path.join(app.static_folder, 'css', 'tailwind.css')
    assert os.path.exists(css_path)


# --- imports take links -------------------------------------------------------

@pytest.mark.parametrize('service,item_type,value,expected', [
    ('spotify', 'track', 'https://open.spotify.com/track/6rqhFgbbKwnb9MLmUQDhG6?si=abc',
     '6rqhFgbbKwnb9MLmUQDhG6'),
    ('spotify', 'playlist', 'https://open.spotify.com/intl-de/playlist/37i9dQZF1DXcBWIGoYBM5M',
     '37i9dQZF1DXcBWIGoYBM5M'),
    ('spotify', 'album', 'spotify:album:4aawyAB9vmqN3uQ7FjRGTy', '4aawyAB9vmqN3uQ7FjRGTy'),
    ('spotify', 'track', '6rqhFgbbKwnb9MLmUQDhG6', '6rqhFgbbKwnb9MLmUQDhG6'),
    ('spotify', 'album', 'https://open.spotify.com/track/6rqhFgbbKwnb9MLmUQDhG6', None),
    ('spotify', 'track', 'https://evil.example/track/6rqhFgbbKwnb9MLmUQDhG6', None),
    ('spotify', 'track', 'not an id', None),
    ('deezer', 'track', 'https://www.deezer.com/de/track/3135556', '3135556'),
    ('deezer', 'playlist', 'deezer.com/playlist/908622995?utm=x', '908622995'),
    ('deezer', 'album', '302127', '302127'),
    ('deezer', 'album', 'https://www.deezer.com/track/3135556', None),
    ('deezer', 'track', '', None),
])
def test_parse_item_id(service, item_type, value, expected):
    assert parse_item_id(service, item_type, value) == expected


def test_deezer_track_import_accepts_pasted_link(app, client, monkeypatch):
    _login(app, client, 'deezer_importer')
    captured = {}

    def import_item(service, item_type, item_id, *args, **kwargs):
        captured.update(service=service, item_type=item_type, item_id=item_id)
        return {'imported_count': 1, 'skipped_count': 0, 'error_count': 0}

    monkeypatch.setattr('musicround.routes.deezer_routes.ImportHelper.import_item', import_item)

    client.post('/import-deezer-track-result',
                data={'track_id': 'https://www.deezer.com/en/track/3135556'})

    assert captured == {'service': 'deezer', 'item_type': 'track', 'item_id': '3135556'}


def test_deezer_import_rejects_wrong_link(app, client, monkeypatch):
    _login(app, client, 'deezer_wrong')
    monkeypatch.setattr('musicround.routes.deezer_routes.ImportHelper.import_item',
                        lambda *a, **k: pytest.fail('must not import'))

    response = client.post('/import-deezer-album-result',
                           data={'album_id': 'https://www.deezer.com/track/3135556'},
                           follow_redirects=True)

    assert 'Paste a Deezer album link' in response.get_data(as_text=True)


def test_import_form_asks_for_a_link(app, client):
    _login(app, client, 'form_viewer')

    body = client.get('/import-deezer-playlist').get_data(as_text=True)

    assert 'Link to the playlist' in body
    assert 'Playlist ID' not in body


# --- profile wording ----------------------------------------------------------

def test_profile_hides_developer_token_tools_from_regular_users(app, client):
    _login(app, client, 'regular_profile')

    body = client.get('/users/profile').get_data(as_text=True)

    assert 'Direct Spotify Access' not in body
    assert 'bearer token' not in body.lower()


def test_profile_keeps_developer_token_tools_for_admins(app, client):
    _login(app, client, 'admin_profile', is_admin=True)

    body = client.get('/users/profile').get_data(as_text=True)

    assert 'Direct Spotify Access' in body


# --- signup and first admin -----------------------------------------------------

def test_invited_user_is_signed_in_after_registration(app, client):
    from musicround.helpers.invites import create_invite

    admin_id = _user(app, 'inviting_admin', is_admin=True)
    with app.app_context():
        admin = db.session.get(User, admin_id)
        _invite, token = create_invite('newbie@example.com', admin)

    response = client.post('/users/register', data={
        'invite_token': token,
        'username': 'newbie',
        'password': 'NewbiePass123!',
        'confirm_password': 'NewbiePass123!',
    })

    assert response.status_code == 302
    assert '/users/login' not in response.headers['Location']
    # Signed in: a login-only page renders instead of redirecting to login.
    assert client.get('/users/profile').status_code == 200
    with app.app_context():
        assert UserInvite.query.one().used_at is not None


def test_setup_sets_admin_flag_for_first_user(app, client):
    user_id = _login(app, client, 'first_user')

    client.get('/users/setup')

    with app.app_context():
        assert db.session.get(User, user_id).is_admin is True


def test_setup_refuses_when_an_admin_flag_already_exists(app, client):
    _user(app, 'flag_admin', is_admin=True)
    user_id = _login(app, client, 'late_user')

    client.get('/users/setup')

    with app.app_context():
        assert db.session.get(User, user_id).is_admin is False
