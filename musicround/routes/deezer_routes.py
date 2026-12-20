from flask import Blueprint, render_template, redirect, url_for, request, current_app, flash, session, jsonify
from flask_login import login_required, current_user
from datetime import datetime, timedelta, timezone
import secrets
import time
from urllib.parse import urlencode
from sqlalchemy.exc import SQLAlchemyError
from musicround.models import Song, db, DeezerAccount
from musicround.helpers.auth_helpers import get_oauth_redirect_uri
from musicround.helpers.deezer_account import DeezerAccountError, save_deezer_account
import deezer
import musicbrainzngs
import requests
import os
import json
from musicround.helpers.metadata import get_song_metadata_by_isrc
from musicround.helpers.import_helper import ImportHelper
from musicround.helpers.service_links import parse_item_id

deezer_bp = Blueprint('deezer', __name__)


def _same_oauth_state(expected, supplied):
    """Compare OAuth state as UTF-8 bytes so non-ASCII input cannot raise."""
    return secrets.compare_digest(str(expected).encode('utf-8'),
                                 str(supplied).encode('utf-8'))


def _deezer_return_url(round_id):
    if round_id:
        return url_for('rounds.round_detail', round_id=round_id, _anchor='streaming-playlists')
    return url_for('users.profile')


@deezer_bp.route('/deezer-link', methods=['POST'])
@login_required
def link_deezer():
    """Start the account-bound Deezer OAuth flow for playlist export."""
    app_id = current_app.config.get('DEEZER_APP_ID')
    round_id = request.form.get('round_id', type=int)
    if round_id is not None and not 0 < round_id < 2**63:
        round_id = None
    if not app_id or not current_app.config.get('DEEZER_APP_SECRET'):
        flash('Deezer integration is not configured.', 'danger')
        return redirect(_deezer_return_url(round_id))

    state = secrets.token_urlsafe(32)
    session['deezer_oauth_state'] = {
        'value': state,
        'user_id': current_user.id,
        'expires_at': time.time() + timedelta(minutes=10).total_seconds(),
        'round_id': round_id,
    }
    redirect_uri = (current_app.config.get('DEEZER_REDIRECT_URI')
                    or get_oauth_redirect_uri('deezer.deezer_callback'))
    query = urlencode({'app_id': app_id, 'redirect_uri': redirect_uri, 'state': state,
                       'perms': 'basic_access,manage_library,delete_library,offline_access'})
    return redirect(f'https://connect.deezer.com/oauth/auth.php?{query}')


@deezer_bp.route('/deezer-callback', methods=['GET'])
@login_required
def deezer_callback():
    """Validate and consume the one-time Deezer OAuth callback."""
    pending = session.pop('deezer_oauth_state', None)
    if (not pending or pending.get('user_id') != current_user.id or
            not _same_oauth_state(pending.get('value', ''), request.args.get('state', ''))):
        flash('Deezer connection could not be verified. Please try again.', 'danger')
        return redirect(url_for('users.profile'))
    try:
        expires_at = float(pending.get('expires_at', 0))
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at <= time.time():
        flash('The Deezer connection request expired. Please try again.', 'warning')
        return redirect(url_for('users.profile'))

    code = request.args.get('code', '').strip()
    if not code:
        flash('Deezer did not approve the connection.', 'warning')
        return redirect(_deezer_return_url(pending.get('round_id')))
    try:
        response = requests.get(
            'https://connect.deezer.com/oauth/access_token.php',
            params={'app_id': current_app.config['DEEZER_APP_ID'],
                    'secret': current_app.config['DEEZER_APP_SECRET'], 'code': code,
                    'output': 'json'}, timeout=10, allow_redirects=False)
        response.raise_for_status()
        token_payload = response.json()
        access_token = token_payload.get('access_token')
        if not isinstance(access_token, str) or not access_token.strip():
            raise ValueError('missing Deezer access token')
        profile_response = requests.get('https://api.deezer.com/user/me',
                                        params={'access_token': access_token}, timeout=10,
                                        allow_redirects=False)
        profile_response.raise_for_status()
        profile_payload = profile_response.json()
        account_id = profile_payload.get('id') if isinstance(profile_payload, dict) else None
        if isinstance(account_id, bool) or not str(account_id).isdigit() or int(account_id) <= 0:
            raise ValueError('missing Deezer account id')
        expires = token_payload.get('expires')
        expires_at = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=int(expires))
                      if expires and int(expires) > 0 else None)
        save_deezer_account(current_user.id, int(account_id), access_token, expires_at)
    except (requests.RequestException, ValueError, TypeError, KeyError,
            AttributeError, OverflowError, DeezerAccountError, SQLAlchemyError) as exc:
        db.session.rollback()
        current_app.logger.warning('Deezer account connection failed for user %s: %s',
                                    current_user.id, type(exc).__name__)
        flash('Deezer connection failed. Please try again.', 'danger')
        return redirect(url_for('users.profile'))

    flash('Deezer is connected for playlist export.', 'success')
    round_id = pending.get('round_id')
    return redirect(_deezer_return_url(round_id))


@deezer_bp.route('/deezer-disconnect', methods=['POST'])
@login_required
def disconnect_deezer():
    """Remove the current user's stored Deezer connection."""
    account = DeezerAccount.query.filter_by(user_id=current_user.id).first()
    if account:
        db.session.delete(account)
        db.session.commit()
    flash('Deezer has been disconnected.', 'success')
    return redirect(url_for('users.profile'))


def _safe_deezer_import_error(item_type):
    """Return a browser-safe Deezer import error message."""
    return (
        f'Error importing {item_type} from Deezer. '
        'Please check the link and try again.'
    )


@deezer_bp.route('/deezer-search', methods=['GET'])
@login_required
def deezer_search():
    """Display Deezer search form"""
    return render_template('service_search.html',
                         service_name='Deezer',
                         search_results_url=url_for('deezer.deezer_search_results'),
                         browse_playlists_url=url_for('deezer.browse_deezer_playlists'),
                         track_import_url=url_for('deezer.import_deezer_track_result'),
                         album_import_url=url_for('deezer.import_deezer_album_result'),
                         playlist_import_url=url_for('deezer.import_deezer_playlist_result'),
                         url_placeholder='https://www.deezer.com/...')

@deezer_bp.route('/deezer-search-results', methods=['POST'])
@login_required
def deezer_search_results():
    """Search for tracks, albums, and playlists on Deezer"""
    search_term = request.form['search_term']
    deezer_client = current_app.config['deezer']
    
    try:
        tracks = deezer_client.search_tracks(search_term)
        albums = deezer_client.search_albums(search_term)
        playlists = deezer_client.search_playlists(search_term)
        
        # Format tracks for the template
        formatted_tracks = []
        for track in tracks:
            if track:
                formatted_tracks.append({
                    'id': track.get('id'),
                    'name': track.get('title'),
                    'artist': track.get('artist', {}).get('name', 'Unknown Artist') if track.get('artist') else 'Unknown Artist',
                    'album': track.get('album', {}).get('title', '') if track.get('album') else '',
                    'image_url': track.get('album', {}).get('cover_medium') if track.get('album') else None,
                    'preview_url': track.get('preview')
                })
                
        # Format albums for the template
        formatted_albums = []
        for album in albums:
            if album:
                formatted_albums.append({
                    'id': album.get('id'),
                    'name': album.get('title'),
                    'artist': album.get('artist', {}).get('name', 'Unknown Artist') if album.get('artist') else 'Unknown Artist',
                    'image_url': album.get('cover_medium'),
                    'track_count': album.get('nb_tracks')
                })
                
        # Format playlists for the template
        formatted_playlists = []
        for playlist in playlists:
            if playlist:
                formatted_playlists.append({
                    'id': playlist.get('id'),
                    'name': playlist.get('title'),
                    'owner': playlist.get('user', {}).get('name', 'Unknown') if playlist.get('user') else 'Unknown',
                    'image_url': playlist.get('picture_medium'),
                    'track_count': playlist.get('nb_tracks')
                })
                
        # Use the standardized template for search results
        return render_template('service_search_results.html',
                             service_name='Deezer',
                             search_term=search_term,
                             tracks=formatted_tracks,
                             albums=formatted_albums,
                             playlists=formatted_playlists,
                             tracks_label='Tracks',
                             search_url=url_for('deezer.deezer_search'),
                             has_preview=True,
                             track_import_url=url_for('deezer.import_deezer_track_result'),
                             track_id_field='track_id',
                             album_import_url=url_for('deezer.import_deezer_album_result'),
                             album_id_field='album_id',
                             playlist_import_url=url_for('deezer.import_deezer_playlist_result'),
                             playlist_id_field='playlist_id')
                             
    except Exception as e:
        current_app.logger.error(f"Deezer search error: {e}")
        flash("Error searching Deezer. Please try again.", "danger")
        return redirect(url_for('deezer.deezer_search'))

@deezer_bp.route('/import-deezer-track', methods=['GET'])
@login_required
def import_deezer_track():
    """Display form to import a single track from Deezer"""
    return render_template('service_import.html',
                         service_name='Deezer',
                         item_type='Track',
                         url_example_prefix='https://www.deezer.com/track/',
                         url_example_id='12345678',
                         id_field='track_id',
                         form_action=url_for('deezer.import_deezer_track_result'),
                         back_url=url_for('deezer.deezer_search'))

@deezer_bp.route('/import-deezer-track-result', methods=['POST'])
@login_required
def import_deezer_track_result():
    """Process the import of a single track from Deezer using the unified ImportHelper"""
    track_id = parse_item_id('deezer', 'track', request.form.get('track_id'))
    if not track_id:
        flash('Paste a Deezer song link, for example from Share > Copy link.', 'danger')
        return redirect(url_for('deezer.import_deezer_track'))
    
    # Use the unified ImportHelper to handle track import
    result = ImportHelper.import_item('deezer', 'track', track_id)
    
    if result['imported_count'] > 0:
        flash(f'Successfully imported {result["imported_count"]} song from Deezer!', 'success')
    elif result['skipped_count'] > 0:
        flash('Song was already in the database.', 'info')
    else:
        flash(_safe_deezer_import_error('song'), 'danger')
    
    return redirect(url_for('core.view_songs'))

# Legacy function kept for backward compatibility
def import_deezer_track_result_helper(track_id):
    """Helper function to import a single track from Deezer"""
    result = ImportHelper.import_item('deezer', 'track', track_id)
    return result['imported_count'] > 0

@deezer_bp.route('/import-deezer-playlist', methods=['GET', 'POST'])
@login_required
def import_deezer_playlist():
    """Display form to import all tracks from a Deezer playlist"""
    if request.method == 'POST':
        playlist_id = parse_item_id('deezer', 'playlist', request.form.get('playlist_id'))
        if playlist_id:
            # Use the unified ImportHelper to handle playlist import
            result = ImportHelper.import_item('deezer', 'playlist', playlist_id)
            
            if result['imported_count'] > 0:
                flash(f'Successfully imported {result["imported_count"]} songs from Deezer playlist!', 'success')
            elif result['skipped_count'] > 0 and result['error_count'] == 0:
                flash(f'All {result["skipped_count"]} songs were already in the database.', 'info')
            elif result['error_count'] > 0:
                flash(f'Encountered {result["error_count"]} errors during import.', 'warning')
            else:
                flash(_safe_deezer_import_error('playlist'), 'danger')
                
            return redirect(url_for('core.view_songs'))
        else:
            flash('Paste a Deezer playlist link, for example from Share > Copy link.', 'error')

    return render_template('service_import.html',
                         service_name='Deezer',
                         item_type='Playlist',
                         url_example_prefix='https://www.deezer.com/playlist/',
                         url_example_id='9876543',
                         id_field='playlist_id',
                         form_action=url_for('deezer.import_deezer_playlist_result'),
                         back_url=url_for('deezer.deezer_search'))

@deezer_bp.route('/import-deezer-playlist-result', methods=['POST'])
@login_required
def import_deezer_playlist_result():
    """Process the import of all tracks from a Deezer playlist using the unified ImportHelper"""
    playlist_id = parse_item_id('deezer', 'playlist', request.form.get('playlist_id'))
    if not playlist_id:
        flash('Paste a Deezer playlist link, for example from Share > Copy link.', 'danger')
        return redirect(url_for('deezer.import_deezer_playlist'))
    
    # Use the unified ImportHelper to handle playlist import
    result = ImportHelper.import_item('deezer', 'playlist', playlist_id)
    
    if result['imported_count'] > 0:
        flash(f'Successfully imported {result["imported_count"]} songs from Deezer playlist!', 'success')
    elif result['skipped_count'] > 0 and result['error_count'] == 0:
        flash(f'All {result["skipped_count"]} songs were already in the database.', 'info')
    elif result['error_count'] > 0:
        flash(f'Encountered {result["error_count"]} errors during import.', 'warning')
    else:
        flash(_safe_deezer_import_error('playlist'), 'danger')
    
    return redirect(url_for('core.view_songs'))

@deezer_bp.route('/import-deezer-album', methods=['GET'])
@login_required
def import_deezer_album():
    """Display form to import all tracks from a Deezer album"""
    return render_template('service_import.html',
                         service_name='Deezer',
                         item_type='Album',
                         url_example_prefix='https://www.deezer.com/album/',
                         url_example_id='1234567',
                         id_field='album_id',
                         form_action=url_for('deezer.import_deezer_album_result'),
                         back_url=url_for('deezer.deezer_search'))

@deezer_bp.route('/import-deezer-album-result', methods=['POST'])
@login_required
def import_deezer_album_result():
    """Process the import of all tracks from a Deezer album using the unified ImportHelper"""
    album_id = parse_item_id('deezer', 'album', request.form.get('album_id'))
    if not album_id:
        flash('Paste a Deezer album link, for example from Share > Copy link.', 'danger')
        return redirect(url_for('deezer.import_deezer_album'))
    
    # Use the unified ImportHelper to handle album import
    result = ImportHelper.import_item('deezer', 'album', album_id)
    
    if result['imported_count'] > 0:
        flash(f'Successfully imported {result["imported_count"]} songs from Deezer album!', 'success')
    elif result['skipped_count'] > 0 and result['error_count'] == 0:
        flash(f'All {result["skipped_count"]} songs were already in the database.', 'info')
    elif result['error_count'] > 0:
        flash(f'Encountered {result["error_count"]} errors during import.', 'warning')
    else:
        flash(_safe_deezer_import_error('album'), 'danger')
    
    return redirect(url_for('core.view_songs'))

@deezer_bp.route('/browse-deezer-playlists')
@login_required
def browse_deezer_playlists():
    """Browse popular playlists on Deezer"""
    deezer_client = current_app.config['deezer']
    
    try:
        playlists = deezer_client.get_popular_playlists()
        return render_template('browse_deezer_playlists.html', playlists=playlists)
    except Exception as e:
        current_app.logger.error(f"Error browsing Deezer playlists: {e}")
        flash("Error loading Deezer playlists. Please try again.", "danger")
        return render_template('browse_deezer_playlists.html', playlists=[])
