"""Tests for the guided build -> check -> save -> files flow."""
from datetime import datetime


def _login(app, client, username='builder'):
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
        ids = []
        for index in range(count):
            song = Song(title=f'Song {index}', artist=f'Artist {index}', deezer_id=7000 + index,
                        year=1980 + index, genre='Rock')
            db.session.add(song)
            db.session.flush()
            ids.append(song.id)
        db.session.commit()
    return ids


def _create_round(app, user_id, song_ids, **kwargs):
    from musicround.models import Round, db

    with app.app_context():
        round_obj = Round(name='Flow round', user_id=user_id, round_type='Random',
                          round_criteria_used='Random Selection',
                          songs=','.join(str(song_id) for song_id in song_ids),
                          created_at=datetime.utcnow(), **kwargs)
        db.session.add(round_obj)
        db.session.commit()
        return round_obj.id


def test_builder_with_empty_library_points_to_import(app, client):
    """An empty library must not offer buttons that produce an empty round."""
    _login(app, client)
    html = client.get('/build-music-round').get_data(as_text=True)

    assert 'data-builder-state="empty"' in html
    assert 'value="Random"' not in html
    assert '/import-playlist' in html


def test_builder_has_one_main_choice(app, client):
    """With songs available, 'Surprise me' is the only orange button."""
    _login(app, client)
    _add_songs(app, 8)
    html = client.get('/build-music-round').get_data(as_text=True)
    form = html.split('data-builder-state="ready"')[1].split('</form>')[0]

    assert 'Surprise me' in form
    assert form.count('bg-orange-500') == 1


def test_tag_round_without_tag_explains_instead_of_silently_reloading(app, client):
    """Picking the tag round without a tag gives a reason."""
    _login(app, client)
    _add_songs(app, 8)
    response = client.post('/build-music-round', data={'round_type': 'Tag', 'tag_name': ''})
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'Choose a tag first' in html


def test_empty_pick_returns_to_chooser_with_reason(app, client):
    """A pick without songs must not show an empty review page with a save button."""
    _login(app, client)
    response = client.post('/build-music-round', data={'round_type': 'Random'})
    html = response.get_data(as_text=True)

    assert 'No songs matched that pick' in html
    assert 'Save round' not in html


def test_review_page_offers_save_and_shuffle_again(app, client):
    """The review keeps the pick type so one click shuffles again."""
    _login(app, client)
    _add_songs(app, 10)
    response = client.post('/build-music-round', data={'round_type': 'Random', 'round_name': 'Rover night'})
    html = response.get_data(as_text=True)

    assert 'Check your round' in html
    assert 'Save round' in html
    assert 'Shuffle again' in html
    assert 'name="round_type" value="Random"' in html
    assert 'value="Rover night"' in html
    assert html.count('name="song_id"') == 8


def test_saving_lands_on_the_round_with_next_step(app, client):
    """Saving goes to the round itself, where the files are created."""
    from musicround.models import Round

    _login(app, client)
    song_ids = _add_songs(app, 8)
    response = client.post('/save_round', data={
        'round_criteria': 'Random',
        'round_name': 'Straight to goal',
        'song_id': [str(song_id) for song_id in song_ids],
    })

    with app.app_context():
        saved = Round.query.filter_by(name='Straight to goal').one()
    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/rounds/{saved.id}')

    html = client.get(response.headers['Location']).get_data(as_text=True)
    assert 'Round saved. Next: create the MP3 and the answer sheet.' in html
    assert 'data-next-step="mp3"' in html


def test_round_page_puts_songs_and_files_before_secondary_sections(app, client):
    """Songs and file buttons come first; sharing and checks are folded away."""
    user_id = _login(app, client)
    round_id = _create_round(app, user_id, _add_songs(app, 8))
    html = client.get(f'/rounds/{round_id}').get_data(as_text=True)

    assert html.index('id="generate-mp3-btn"') < html.index('id="songs-table"')
    assert html.index('id="songs-table"') < html.index('Share and comments')
    assert html.index('id="songs-table"') < html.index('Quality check and email history')
    assert '<details class="round-more' in html
    next_step = html.split('id="round-next-step"')[1].split('</section>')[0]
    assert next_step.count('bg-orange-500') == 1
    assert 'Next: create the MP3' in next_step


def test_round_page_next_step_follows_existing_files(app, client):
    """The orange button moves to the answer sheet, then disappears when all is ready."""
    user_id = _login(app, client)
    song_ids = _add_songs(app, 8)
    mp3_only = _create_round(app, user_id, song_ids, mp3_generated=True)
    both = _create_round(app, user_id, song_ids, mp3_generated=True, pdf_generated=True)

    html = client.get(f'/rounds/{mp3_only}').get_data(as_text=True)
    next_step = html.split('id="round-next-step"')[1].split('</section>')[0]
    assert 'data-next-step="pdf"' in html
    assert 'Download MP3' in next_step
    assert next_step.count('bg-orange-500') == 1

    html = client.get(f'/rounds/{both}').get_data(as_text=True)
    next_step = html.split('id="round-next-step"')[1].split('</section>')[0]
    assert 'data-next-step="done"' in html
    assert 'Ready to play' in next_step
    assert 'Download answer sheet' in next_step
    assert 'bg-orange-500' not in next_step
