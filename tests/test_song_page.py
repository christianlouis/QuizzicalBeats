"""Tests for the song detail page linked from the round page."""
from datetime import datetime


def _login(app, client, username='host', admin=False):
    from musicround.models import User, db

    with app.app_context():
        user = User(username=username, email=f'{username}@example.com', active=True,
                    is_admin=admin)
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True
    return user_id


def _add_song(app, **kwargs):
    from musicround.models import Song, db

    values = {'title': 'Feliz Navidad', 'artist': 'José Feliciano', 'year': 2005,
              'genre': 'Classical', 'deezer_id': 9100}
    values.update(kwargs)
    with app.app_context():
        song = Song(**values)
        db.session.add(song)
        db.session.commit()
        return song.id


def _create_round(app, user_id, song_ids, name='Rover 17.12.', visibility='private'):
    from musicround.models import Round, db

    with app.app_context():
        round_obj = Round(name=name, user_id=user_id, round_type='Random',
                          round_criteria_used='Explicit song selection',
                          songs=','.join(str(song_id) for song_id in song_ids),
                          visibility=visibility, created_at=datetime.utcnow())
        db.session.add(round_obj)
        db.session.commit()
        return round_obj.id


def test_round_page_links_each_track_to_song_page(app, client):
    user_id = _login(app, client, admin=True)
    song_id = _add_song(app)
    round_id = _create_round(app, user_id, [song_id])

    html = client.get(f'/rounds/{round_id}').get_data(as_text=True)

    assert f'href="/songs/{song_id}?round={round_id}"' in html
    assert html.count(f'/songs/{song_id}?round={round_id}') >= 3  # cover, title, artist


def test_song_page_offers_way_back_to_round(app, client):
    user_id = _login(app, client, admin=True)
    song_id = _add_song(app)
    round_id = _create_round(app, user_id, [song_id])

    response = client.get(f'/songs/{song_id}?round={round_id}')
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'data-back-link="round"' in html
    assert f'/rounds/{round_id}#song-{song_id}' in html
    assert 'Back to Rover 17.12.' in html
    assert 'Save song' in html


def test_back_link_ignores_round_without_the_song(app, client):
    user_id = _login(app, client, admin=True)
    song_id = _add_song(app)
    other_id = _add_song(app, title='Snowman', artist='Sia', deezer_id=9200)
    round_id = _create_round(app, user_id, [other_id])

    html = client.get(f'/songs/{song_id}?round={round_id}').get_data(as_text=True)

    assert 'data-back-link="songs"' in html


def test_back_link_and_round_list_hide_other_users_private_rounds(app, client):
    from musicround.models import User, db

    with app.app_context():
        owner = User(username='owner', email='owner@example.com', active=True)
        db.session.add(owner)
        db.session.commit()
        owner_id = owner.id
    song_id = _add_song(app)
    round_id = _create_round(app, owner_id, [song_id], name='Secret round')
    _login(app, client, username='viewer')

    html = client.get(f'/songs/{song_id}?round={round_id}').get_data(as_text=True)

    assert 'Secret round' not in html
    assert 'data-back-link="songs"' in html


def test_admin_saves_song_and_returns_to_same_page(app, client):
    from musicround.models import Song, db

    user_id = _login(app, client, admin=True)
    song_id = _add_song(app)
    round_id = _create_round(app, user_id, [song_id])

    response = client.post(f'/songs/{song_id}?round={round_id}', data={
        'title': 'Feliz Navidad', 'artist': 'José Feliciano', 'year': '1970',
        'genre': 'Holiday', 'album_name': '', 'isrc': 'usrc17000001',
        'cover_url': 'https://example.com/c.jpg', 'preview_url': '',
        'apple_preview_url': '', 'deezer_preview_url': '', 'spotify_id': '', 'deezer_id': '9100',
    })

    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/songs/{song_id}?round={round_id}')
    with app.app_context():
        song = db.session.get(Song, song_id)
        assert song.year == 1970
        assert song.genre == 'Holiday'
        assert song.isrc == 'USRC17000001'
        assert song.cover_url == 'https://example.com/c.jpg'


def test_invalid_input_is_rejected_without_saving(app, client):
    from musicround.models import Song, db

    _login(app, client, admin=True)
    song_id = _add_song(app)
    _add_song(app, title='Other', artist='Other', deezer_id=9300)

    response = client.post(f'/songs/{song_id}', data={
        'title': '', 'artist': 'X', 'year': '19x', 'deezer_id': '9300',
        'cover_url': 'javascript:alert(1)',
    })
    html = response.get_data(as_text=True)

    assert response.status_code == 400
    assert 'Title is required.' in html
    assert 'Year must be a number' in html
    assert 'already has this Deezer ID' in html
    assert 'must start with https://' in html
    with app.app_context():
        assert db.session.get(Song, song_id).title == 'Feliz Navidad'


def test_non_admin_sees_song_read_only_and_cannot_post(app, client):
    _login(app, client)
    song_id = _add_song(app)

    html = client.get(f'/songs/{song_id}').get_data(as_text=True)
    assert 'Only admins can change library songs.' in html
    assert 'Save song' not in html

    response = client.post(f'/songs/{song_id}', data={'title': 'Hacked', 'artist': 'X'})
    assert response.status_code == 403


def test_unknown_song_is_404(app, client):
    _login(app, client)
    assert client.get('/songs/999999').status_code == 404
