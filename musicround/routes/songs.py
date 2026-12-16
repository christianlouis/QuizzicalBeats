"""Song detail page: look at one library song and, as an admin, correct it.

The round page links every track here with ``?round=<id>`` so the page can
offer a way straight back to the round the user came from.
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from musicround.models import Round, Song, db

songs_bp = Blueprint('songs', __name__)

URL_FIELDS = ('cover_url', 'preview_url', 'apple_preview_url', 'deezer_preview_url')
TEXT_FIELDS = {
    'title': 200,
    'artist': 200,
    'album_name': 200,
    'genre': 100,
    'isrc': 20,
    'spotify_id': 100,
}
MAX_URL_LENGTH = 500
MAX_ROUNDS_LISTED = 50


def _rounds_with_song(song_id):
    """Return rounds the current user may see that contain ``song_id``, newest first."""
    from musicround.routes.rounds import _visible_rounds_query

    token = str(song_id)
    return (
        _visible_rounds_query()
        .filter(
            or_(
                Round.songs == token,
                Round.songs.like(f'{token},%'),
                Round.songs.like(f'%,{token},%'),
                Round.songs.like(f'%,{token}'),
            )
        )
        .order_by(Round.created_at.desc(), Round.id.desc())
        .limit(MAX_ROUNDS_LISTED)
        .all()
    )


def _back_round(song_id):
    """Return the round named in ``?round=`` if the user may see it and it holds the song."""
    from musicround.routes.rounds import _can_view_round

    round_id = request.args.get('round', type=int)
    if not round_id:
        return None
    round_obj = db.session.get(Round, round_id)
    if round_obj is None or not _can_view_round(round_obj):
        return None
    if song_id not in [song.id for song in round_obj.song_list]:
        return None
    return round_obj


def _parse_form(song):
    """Validate the edit form and return ``(values, errors)``.

    Empty optional fields clear the stored value; title and artist are required.
    """
    values, errors = {}, []
    form = request.form

    for field, max_length in TEXT_FIELDS.items():
        value = (form.get(field) or '').strip()
        if len(value) > max_length:
            errors.append(f'{field.replace("_", " ").capitalize()} is too long '
                          f'(max {max_length} characters).')
        values[field] = value or None
    if not values['title']:
        errors.append('Title is required.')
    if not values['artist']:
        errors.append('Artist is required.')
    if values['isrc']:
        values['isrc'] = values['isrc'].upper()

    year = (form.get('year') or '').strip()
    if year:
        if not year.isdigit() or not 1900 <= int(year) <= 2100:
            errors.append('Year must be a number between 1900 and 2100.')
        else:
            values['year'] = int(year)
    else:
        values['year'] = None

    deezer_id = (form.get('deezer_id') or '').strip()
    if deezer_id:
        if not deezer_id.isdigit():
            errors.append('Deezer ID must be a number.')
        else:
            values['deezer_id'] = int(deezer_id)
    else:
        values['deezer_id'] = None

    for field in URL_FIELDS:
        value = (form.get(field) or '').strip()
        is_local_path = value.startswith('/') and not value.startswith('//')
        if value and not (value.lower().startswith(('https://', 'http://')) or is_local_path):
            errors.append(f'{field.replace("_", " ").capitalize()} must start with https://.')
        elif len(value) > MAX_URL_LENGTH:
            errors.append(f'{field.replace("_", " ").capitalize()} is too long.')
        values[field] = value or None

    if values.get('spotify_id') and Song.query.filter(
        Song.spotify_id == values['spotify_id'], Song.id != song.id
    ).first():
        errors.append('Another song in the library already has this Spotify ID.')
    if values.get('deezer_id') and Song.query.filter(
        Song.deezer_id == values['deezer_id'], Song.id != song.id
    ).first():
        errors.append('Another song in the library already has this Deezer ID.')
    return values, errors


@songs_bp.route('/songs/<int:song_id>', methods=['GET', 'POST'])
@login_required
def song_page(song_id):
    """Show one song; admins can edit it. ``?round=<id>`` adds a way back to that round."""
    song = db.session.get(Song, song_id)
    if song is None:
        abort(404)
    back_round = _back_round(song.id)
    can_edit = bool(current_user.is_admin)
    form_values = None

    if request.method == 'POST':
        if not can_edit:
            abort(403)
        values, errors = _parse_form(song)
        if errors:
            for message in errors:
                flash(message, 'error')
            form_values = request.form
        else:
            for field, value in values.items():
                setattr(song, field, value)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash('Could not save: another song already uses one of these IDs.', 'error')
                form_values = request.form
            else:
                if back_round is not None:
                    flash('Song saved. Create the MP3 and answer sheet again so the round '
                          'files pick up the change.', 'success')
                else:
                    flash('Song saved.', 'success')
                return redirect(url_for('songs.song_page', song_id=song.id,
                                        round=back_round.id if back_round else None))

    return render_template(
        'song_detail.html',
        song=song,
        back_round=back_round,
        rounds=_rounds_with_song(song.id),
        can_edit=can_edit,
        form_values=form_values,
    ), (400 if form_values is not None else 200)
