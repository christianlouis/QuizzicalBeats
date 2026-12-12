"""Tests for the guided start page and the simplified navigation."""
from datetime import datetime


def _login(app, client, username='starter'):
    from musicround.models import User, db

    with app.app_context():
        user = User(username=username, email=f'{username}@example.com', active=True)
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True
    return user_id


def _add_songs(app, count):
    from musicround.models import Song, db

    with app.app_context():
        for index in range(count):
            db.session.add(Song(title=f'Song {index}', artist=f'Artist {index}', deezer_id=5000 + index))
        db.session.commit()


def test_start_page_sends_empty_library_to_import_first(app, client):
    """With too few songs the single call to action is the import, not the builder."""
    _login(app, client)
    html = client.get('/').get_data(as_text=True)

    assert 'data-start-cta="import"' in html
    assert 'data-start-cta="build"' not in html
    assert 'First, add some songs' in html


def test_start_page_offers_builder_once_library_is_big_enough(app, client):
    """With enough songs the single call to action is building a round."""
    _login(app, client)
    _add_songs(app, 8)
    html = client.get('/').get_data(as_text=True)

    assert 'data-start-cta="build"' in html
    assert 'data-start-cta="import"' not in html
    assert 'Build your first music round' in html


def test_start_page_lists_only_visible_recent_rounds(app, client):
    """Recent rounds come from the same visibility rule as the rounds list."""
    from musicround.models import Round, User, db

    user_id = _login(app, client)
    _add_songs(app, 8)
    with app.app_context():
        other = User(username='other', email='other@example.com', active=True)
        db.session.add(other)
        db.session.commit()
        db.session.add(Round(name='Mine tonight', user_id=user_id, round_type='Random',
                             round_criteria_used='Random Selection', songs='1,2',
                             created_at=datetime.utcnow()))
        db.session.add(Round(name='Somebody elses', user_id=other.id, round_type='Random',
                             round_criteria_used='Random Selection', songs='1,2',
                             created_at=datetime.utcnow()))
        db.session.commit()
    html = client.get('/').get_data(as_text=True)

    assert 'Mine tonight' in html
    assert 'Somebody elses' not in html
    assert 'Build your next music round' in html


def test_navigation_has_one_new_round_action_and_quiet_logout(app, client):
    """The header keeps places as links and logging out is no longer the orange button."""
    _login(app, client)
    html = client.get('/rounds/').get_data(as_text=True)

    assert 'aria-label="Main navigation"' in html
    assert '>Rounds</a>' in html
    assert 'Add songs' in html
    assert 'Log out' in html
    logout_link = html.split('/users/logout"')[1].split('>')[0]
    assert 'bg-orange-500' not in logout_link


def test_rounds_list_empty_state_points_to_builder(app, client):
    """An empty rounds list is not a dead end."""
    _login(app, client)
    html = client.get('/rounds/').get_data(as_text=True)

    assert 'No rounds yet' in html
    assert 'Build a music round' in html


def test_error_flash_is_red_not_blue(app, client):
    """Flashes sent with the 'error' category must look like errors."""
    _login(app, client)
    with client.session_transaction() as sess:
        sess['_flashes'] = [('error', 'Something went wrong here.')]
    html = client.get('/').get_data(as_text=True)

    message_box = html.split('Something went wrong here.')[0].rsplit('<div role=', 1)[1]
    assert message_box.startswith('"alert"')
    assert 'bg-red-100' in message_box
    assert 'bg-blue-100' not in message_box


def test_register_link_hidden_when_signups_are_closed(app, client):
    """Closed registration must not show a link that leads nowhere."""
    from musicround.models import SystemSetting, User, db

    with app.app_context():
        user = User(username='existing', email='existing@example.com', active=True)
        db.session.add(user)
        db.session.commit()
        SystemSetting.set('allow_signups', 'false')
    html = client.get('/users/login').get_data(as_text=True)
    assert '/users/register' not in html
    assert 'by invitation' in html

    with app.app_context():
        SystemSetting.set('allow_signups', 'true')
    html = client.get('/users/login').get_data(as_text=True)
    assert '/users/register' in html


def test_login_page_survives_failing_signup_lookup(app, client, monkeypatch):
    """A broken settings lookup hides the Register link instead of breaking the page."""
    def _boom():
        raise RuntimeError('settings table unavailable')

    monkeypatch.setattr('musicround.helpers.auth_helpers.signups_allowed', _boom)
    response = client.get('/users/login')

    assert response.status_code == 200
    assert '/users/register' not in response.get_data(as_text=True)
