"""
Core routes for the Music Round application
"""
import os
import json
import time
from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app, session, jsonify, abort, send_from_directory
from flask_login import login_required, current_user
from musicround.models import db, Round, Song
from musicround.config import Config
import requests
import traceback
from musicround.helpers.auth_helpers import oauth, update_oauth_tokens
from musicround.helpers.paths import app_data_dir, app_data_path
from musicround.helpers.audio_store import restore_data_audio
from musicround.helpers.spotify_helper import get_spotify_token, get_spotify_user_info
from datetime import datetime
from authlib.integrations.base_client.errors import OAuthError
from sqlalchemy import func, or_

core_bp = Blueprint('core', __name__)

HEALTHZ_CACHE_SECONDS_DEFAULT = 60
HEALTHZ_FAILURE_CACHE_SECONDS = 10


def _healthz_detail_authorized():
    """Return True for admins or callers presenting the automation token."""
    from hmac import compare_digest

    if current_user.is_authenticated and getattr(current_user, 'is_admin', False):
        return True
    provided = request.headers.get('X-Automation-Token', '').strip()
    expected = current_app.config.get('AUTOMATION_TOKEN') or ''
    return bool(provided and expected and compare_digest(provided, expected))


def _cached_public_health_ok():
    """Return the cached overall health flag, recomputing at most every ~60 s.

    The full check writes a probe object to S3 when that backend is active, so
    unauthenticated callers must not trigger it on every request.  Failures
    are cached for a shorter period so probes recover quickly.
    """
    from musicround.helpers.service_health import application_health_payload

    cache = current_app.extensions.setdefault('healthz_cache', {})
    now = time.monotonic()
    if cache and now < cache['expires_at']:
        return cache['ok']

    ok = bool(application_health_payload()['ok'])
    ttl = int(current_app.config.get('HEALTHZ_CACHE_SECONDS', HEALTHZ_CACHE_SECONDS_DEFAULT))
    if not ok:
        ttl = min(ttl, HEALTHZ_FAILURE_CACHE_SECONDS)
    cache.update(ok=ok, expires_at=now + max(ttl, 0))
    return ok


@core_bp.route('/healthz')
def healthz():
    """Health endpoint for uptime checks and Kubernetes probes.

    Anonymous callers get only ``{"status": "ok", "ok": true}`` (200) or
    ``{"status": "degraded", "ok": false}`` (503), computed from a cached
    result.  Admins and callers with a valid ``X-Automation-Token`` header get
    the full, freshly computed service report.
    """
    from musicround.helpers.service_health import application_health_payload

    if _healthz_detail_authorized():
        payload = application_health_payload()
        response = jsonify(payload)
        response.headers['Cache-Control'] = 'no-store'
        return response, 200 if payload["ok"] else 503

    ok = _cached_public_health_ok()
    response = jsonify({"status": "ok" if ok else "degraded", "ok": ok})
    response.headers['Cache-Control'] = 'no-store'
    return response, 200 if ok else 503


@core_bp.route('/')
def index():
    """
    If user is not logged in, show login.
    Otherwise, show homepage with user info.
    """
    if not current_user.is_authenticated:
        return redirect(url_for('users.login'))
    
    return render_template(
        'homepage.html',
        user_info={'display_name': current_user.username},
        **_start_page_context(),
    )


def _start_page_context():
    """Collect what the start page needs to point at the single next step.

    Returns:
        Dictionary with the library size, the songs needed for one round and
        the user's most recent rounds (newest first).
    """
    from musicround.routes.rounds import _visible_rounds_query

    from musicround.routes.generate import songs_per_round as songs_needed
    recent_rounds = (
        _visible_rounds_query()
        .order_by(Round.created_at.desc(), Round.id.desc())
        .limit(3)
        .all()
    )
    return {
        'song_count': Song.query.count(),
        'songs_needed': songs_needed,
        'recent_rounds': recent_rounds,
        'has_rounds': bool(recent_rounds),
    }

@core_bp.route('/search', methods=['GET'])
@login_required
def search():
    """
    Show search page for Spotify
    """
    return render_template('service_search.html', 
                          service_name='Spotify',
                          search_results_url=url_for('core.search_results'),
                          track_import_url=url_for('import_songs.import_song'),
                          album_import_url=url_for('import_songs.import_album'),
                          playlist_import_url=url_for('import_songs.import_playlist'),
                          url_placeholder="https://open.spotify.com/track/...")

@core_bp.route('/search-results', methods=['POST'])
@login_required
def search_results():
    """Process Spotify search and display results using Authlib"""
    # Resolve the best available Spotify token: a manually-supplied bearer
    # token (see users.update_bearer_token) takes priority, then the logged-in
    # user's own token, then the system fallback account.
    access_token, token_source = get_spotify_token()
    if not access_token:
        current_app.logger.warning(f"User {current_user.id} does not have a Spotify token for search.")
        flash("Please connect your Spotify account to search.", "warning")
        return redirect(url_for('users.spotify_link'))

    # Only the user's own token carries a refresh_token Authlib can use to
    # auto-refresh; a manually-supplied or system fallback token is used as-is
    # and must not be persisted onto (or clear) the user's own linked account.
    authlib_token = {
        'access_token': access_token,
        'refresh_token': None,
        'token_type': 'Bearer',
        'expires_at': None
    }
    if token_source == 'user':
        expires_at_timestamp = None
        if current_user.spotify_token_expiry:
            if isinstance(current_user.spotify_token_expiry, datetime):
                expires_at_timestamp = int(current_user.spotify_token_expiry.timestamp())
            else:
                try: # Should be a datetime object from DB, but being defensive
                    expires_at_timestamp = int(datetime.fromisoformat(str(current_user.spotify_token_expiry)).timestamp())
                except ValueError:
                    current_app.logger.warning(f"Could not parse spotify_token_expiry for user {current_user.id}.")

        authlib_token['refresh_token'] = current_user.spotify_refresh_token
        authlib_token['expires_at'] = expires_at_timestamp

        if current_user.spotify_token_expiry and current_user.spotify_token_expiry < datetime.now():
            current_app.logger.info(f"User {current_user.id}'s Spotify token appears expired. Authlib will attempt refresh.")

    search_api_url = 'https://api.spotify.com/v1/search'
    search_term = request.form.get('search_term', '')
    if not search_term:
        return redirect(url_for('core.search'))
    
    try:
        current_app.logger.info(f"Searching Spotify for: '{search_term}' for user {current_user.id}")
        
        search_strategies = [
            {'q': search_term, 'type': 'track,album,playlist', 'limit': 10},
            {'q': f'artist:{search_term}', 'type': 'track,album,playlist', 'limit': 10},
            {'q': f'track:{search_term}', 'type': 'track,album,playlist', 'limit': 10},
            {'q': search_term, 'type': 'track,album,playlist', 'limit': 10, 'market': 'US'},
            {'q': f'{search_term}', 'type': 'track,album,playlist', 'limit': 20, 'include_external': 'audio'}
        ]
        
        tracks = []
        albums = []
        playlists = []
        results_found = False

        for strategy_params in search_strategies:
            current_app.logger.info(f"Trying search strategy: {strategy_params} for user {current_user.id}")
            try:
                response = oauth.spotify.get(search_api_url, params=strategy_params, token=authlib_token)
                response.raise_for_status()
                results = response.json()
                
                # Check if the token was refreshed by Authlib (only possible when
                # using the user's own token, since that's the only one with a
                # refresh_token attached above).
                if (token_source == 'user' and oauth.spotify.token
                        and oauth.spotify.token.get('access_token') != authlib_token.get('access_token')):
                    current_app.logger.info(f"Spotify token refreshed for user {current_user.id}.")
                    refreshed_token = dict(oauth.spotify.token)
                    refreshed_token.setdefault('refresh_token', current_user.spotify_refresh_token)
                    if update_oauth_tokens(current_user, refreshed_token, 'spotify'):
                        # Update the local authlib_token variable to use the new token for subsequent requests in this function
                        authlib_token = refreshed_token
                        current_app.logger.info(f"Refreshed Spotify token saved and authlib_token updated for user {current_user.id}.")
                    else:
                        current_app.logger.error(f"Failed to save refreshed Spotify token for user {current_user.id}.")

                if results:
                    if 'tracks' in results and results['tracks']['items']:
                        results_found = True
                        for item in results['tracks']['items']:
                            if item is None or 'id' not in item or 'artists' not in item or 'album' not in item:
                                continue
                            try:    
                                artist_names = [artist['name'] for artist in item['artists']]
                                image_url = None
                                if 'album' in item and item['album'] and 'images' in item['album'] and item['album']['images']:
                                    image_url = item['album']['images'][0]['url']
                                album_name = item['album']['name'] if 'album' in item and item['album'] and 'name' in item['album'] else 'Unknown Album'
                                tracks.append({
                                    'id': item['id'], 'name': item['name'], 'artist': ', '.join(artist_names),
                                    'album': album_name, 'image_url': image_url,
                                    'preview_url': item.get('preview_url'), 'duration_ms': item.get('duration_ms', 0)
                                })
                            except Exception as item_error:
                                current_app.logger.error(f"Error processing track item: {str(item_error)} for item {item}")

                    if 'albums' in results and results['albums']['items']:
                        results_found = True
                        for item in results['albums']['items']:
                            if item is None or 'id' not in item or 'artists' not in item:
                                continue
                            try:
                                artist_names = [artist['name'] for artist in item['artists']]
                                image_url = None
                                if 'images' in item and item['images']:
                                    image_url = item['images'][0]['url']
                                albums.append({
                                    'id': item['id'], 'name': item['name'], 'artist': ', '.join(artist_names),
                                    'image_url': image_url, 'total_tracks': item.get('total_tracks', 0)
                                })
                            except Exception as item_error:
                                current_app.logger.error(f"Error processing album item: {str(item_error)} for item {item}")
                    
                    if 'playlists' in results and results['playlists']['items']:
                        results_found = True
                        for item in results['playlists']['items']:
                            if item is None or 'id' not in item or 'owner' not in item:
                                continue
                            try:
                                image_url = None
                                if 'images' in item and item['images']:
                                    image_url = item['images'][0]['url']
                                track_count = item['tracks']['total'] if 'tracks' in item and item['tracks'] else 0
                                owner_name = item['owner'].get('display_name') or item['owner'].get('id', 'Unknown')
                                playlists.append({
                                    'id': item['id'], 'name': item['name'], 'owner': owner_name,
                                    'image_url': image_url, 'tracks': track_count
                                })
                            except Exception as item_error:
                                current_app.logger.error(f"Error processing playlist item: {str(item_error)} for item {item}")
                
                if results_found:
                    current_app.logger.info(f"Results found with strategy: {strategy_params}")
                    break 
            
            except OAuthError as oauth_err:
                current_app.logger.error(f"OAuth error with search strategy {strategy_params} for user {current_user.id}: {oauth_err}")
                if oauth_err.error == 'invalid_grant':
                    current_app.logger.warning(
                        f"Spotify refresh token revoked/expired (invalid_grant) for user {current_user.id} during search. Clearing tokens."
                    )
                    # invalid_grant can only occur here when Authlib attempted a
                    # refresh, which only happens for the user's own token (see
                    # authlib_token construction above) - so token_source == 'user'.
                    # spotify_id is kept so the linked-account identity survives;
                    # the user only needs to reconnect, not re-link from scratch.
                    current_user.spotify_token = None
                    current_user.spotify_refresh_token = None
                    current_user.spotify_token_expiry = None
                    db.session.commit()
                    flash("Your Spotify connection has expired. Please reconnect your Spotify account.", "warning")
                    return redirect(url_for('users.spotify_link'))
                continue
            except requests.exceptions.HTTPError as http_err:
                current_app.logger.error(f"HTTP error with search strategy {strategy_params} for user {current_user.id}: {http_err}")
                if hasattr(http_err, 'response') and http_err.response is not None:
                    current_app.logger.error(f"Response status: {http_err.response.status_code}, Response text: {http_err.response.text}")
                    if http_err.response.status_code == 401:
                        if token_source == 'user':
                            current_app.logger.warning(f"Spotify token invalid/expired for user {current_user.id} during search. Clearing tokens.")
                            current_user.spotify_token = None
                            current_user.spotify_refresh_token = None
                            current_user.spotify_token_expiry = None
                            db.session.commit()
                            flash("Your Spotify session has expired or is invalid. Please reconnect your Spotify account.", "warning")
                        else:
                            current_app.logger.warning(
                                f"Spotify {token_source} token rejected (401) for user {current_user.id} during search."
                            )
                            flash("The Spotify token in use has expired or is invalid.", "warning")
                        return redirect(url_for('users.spotify_link'))
                continue
            except Exception as search_error:
                current_app.logger.error(f"Error with search strategy {strategy_params} for user {current_user.id}: {str(search_error)}")
                current_app.logger.error(traceback.format_exc())
                continue
        
        if not results_found:
            current_app.logger.info(f"No results from primary searches for user {current_user.id}, trying fallback approaches")
            fallback_strategies = [
                {'q': search_term, 'type': 'track,album,playlist', 'limit': 20, 'market': 'US'},
                {'q': f'{search_term}*', 'type': 'track', 'limit': 20},
                {'q': search_term, 'type': 'track', 'limit': 50}
            ]
            for strategy_params in fallback_strategies:
                current_app.logger.info(f"Trying fallback strategy: {strategy_params} for user {current_user.id}")
                try:
                    response = oauth.spotify.get(search_api_url, params=strategy_params, token=authlib_token)
                    response.raise_for_status()
                    results = response.json()

                    # Check if the token was refreshed by Authlib (user tokens only, see above)
                    if (token_source == 'user' and oauth.spotify.token
                            and oauth.spotify.token.get('access_token') != authlib_token.get('access_token')):
                        current_app.logger.info(f"Spotify token refreshed during fallback for user {current_user.id}.")
                        refreshed_token = dict(oauth.spotify.token)
                        refreshed_token.setdefault('refresh_token', current_user.spotify_refresh_token)
                        if update_oauth_tokens(current_user, refreshed_token, 'spotify'):
                            # Update the local authlib_token variable
                            authlib_token = refreshed_token
                            current_app.logger.info(f"Refreshed Spotify token saved (fallback) and authlib_token updated for user {current_user.id}.")
                        else:
                             current_app.logger.error(f"Failed to save refreshed Spotify token (fallback) for user {current_user.id}.")

                    if results:
                        if 'tracks' in results and results['tracks']['items']:
                            results_found = True
                            for item in results['tracks']['items']:
                                if item is None or 'id' not in item or 'artists' not in item:
                                    continue
                                try:
                                    artist_names = [artist.get('name', 'Unknown Artist') for artist in item.get('artists', [])]
                                    album_name = "Unknown Album"
                                    image_url = None
                                    if 'album' in item and item['album']:
                                        album_name = item['album'].get('name', 'Unknown Album')
                                        if 'images' in item['album'] and item['album']['images']:
                                            image_url = item['album']['images'][0].get('url')
                                    tracks.append({
                                        'id': item['id'], 'name': item.get('name', 'Unknown Track'),
                                        'artist': ', '.join(artist_names), 'album': album_name, 'image_url': image_url,
                                        'preview_url': item.get('preview_url'), 'duration_ms': item.get('duration_ms', 0)
                                    })
                                except Exception as item_error:
                                     current_app.logger.error(f"Error processing fallback track item: {str(item_error)} for item {item}")
                        if results_found:
                            current_app.logger.info(f"Results found with fallback strategy: {strategy_params}")
                            break 
                except OAuthError as oauth_err:
                    current_app.logger.error(f"OAuth error with fallback strategy {strategy_params} for user {current_user.id}: {oauth_err}")
                    if oauth_err.error == 'invalid_grant':
                        current_app.logger.warning(
                            f"Spotify refresh token revoked/expired (invalid_grant) for user {current_user.id} during fallback. Clearing tokens."
                        )
                        # Only reachable for token_source == 'user' (see note above).
                        # spotify_id is kept so the linked-account identity survives.
                        current_user.spotify_token = None
                        current_user.spotify_refresh_token = None
                        current_user.spotify_token_expiry = None
                        db.session.commit()
                        flash("Your Spotify connection has expired. Please reconnect your Spotify account.", "warning")
                        return redirect(url_for('users.spotify_link'))
                    continue
                except requests.exceptions.HTTPError as http_err:
                    current_app.logger.error(f"HTTP error with fallback strategy {strategy_params} for user {current_user.id}: {http_err}")
                    if hasattr(http_err, 'response') and http_err.response is not None:
                        current_app.logger.error(f"Response status: {http_err.response.status_code}, Response text: {http_err.response.text}")
                        if http_err.response.status_code == 401:
                            if token_source == 'user':
                                current_app.logger.warning(f"Spotify token invalid/expired for user {current_user.id} during fallback. Clearing tokens.")
                                current_user.spotify_token = None
                                current_user.spotify_refresh_token = None
                                current_user.spotify_token_expiry = None
                                db.session.commit()
                                flash("Your Spotify session has expired or is invalid. Please reconnect your Spotify account.", "warning")
                            else:
                                current_app.logger.warning(
                                    f"Spotify {token_source} token rejected (401) for user {current_user.id} during fallback."
                                )
                                flash("The Spotify token in use has expired or is invalid.", "warning")
                            return redirect(url_for('users.spotify_link'))
                    continue
                except Exception as fallback_error:
                    current_app.logger.error(f"Error with fallback strategy {strategy_params} for user {current_user.id}: {str(fallback_error)}")
                    current_app.logger.error(traceback.format_exc())
                    continue
        
        unique_tracks = list({track['id']: track for track in tracks}.values())
        unique_albums = list({album['id']: album for album in albums}.values())
        unique_playlists = list({playlist['id']: playlist for playlist in playlists}.values())
        
        current_app.logger.info(f"Search for '{search_term}' by user {current_user.id} yielded: {len(unique_tracks)} tracks, {len(unique_albums)} albums, {len(unique_playlists)} playlists")
        
        return render_template('service_search_results.html',
                             service_name='Spotify', search_term=search_term,
                             tracks=unique_tracks, albums=unique_albums, playlists=unique_playlists,
                             track_import_url=url_for('import_songs.import_song'),
                             album_import_url=url_for('import_songs.import_album'),
                             playlist_import_url=url_for('import_songs.import_playlist'),
                             track_id_field='song_id', album_id_field='album_id',
                             playlist_id_field='playlist_id', tracks_label='Tracks',
                             has_preview=True, search_url=url_for('core.search'))
    
    except Exception as e:
        current_app.logger.error(f"Generic Spotify search error for user {current_user.id} ({search_term}): {str(e)}")
        current_app.logger.error(traceback.format_exc())
        if "token" in str(e).lower() or "auth" in str(e).lower() or "401" in str(e):
             flash("An authentication error occurred with Spotify. Please try reconnecting your account.", "danger")
             return redirect(url_for('users.spotify_link'))
        return render_template(
            'error.html',
            message=(
                "An error occurred while searching Spotify. "
                "Please try again or reconnect Spotify if the problem persists."
            ),
            back_url=url_for('core.search'),
            code=500,
        ), 500

@core_bp.route('/view-songs')
@login_required
def view_songs():
    """
    Show songs in database with server-side pagination and filters.
    """
    from musicround.models import Song, Tag

    def _int_arg(name, default=None, minimum=None, maximum=None):
        raw_value = request.args.get(name)
        if raw_value in (None, ''):
            return default
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            return default
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    page = _int_arg('page', default=1, minimum=1)
    per_page = _int_arg('per_page', default=25, minimum=1, maximum=200)
    query_text = (request.args.get('q') or '').strip()
    genre = (request.args.get('genre') or '').strip()
    normalized_genre_filter = " ".join(genre.split()).lower()
    has_preview = (request.args.get('has_preview') or '').strip().lower()
    year = _int_arg('year')
    used_min = _int_arg('used_min', minimum=0)
    used_max = _int_arg('used_max', minimum=0)

    query = Song.query
    if query_text:
        pattern = f'%{query_text}%'
        query = query.filter(or_(Song.title.ilike(pattern), Song.artist.ilike(pattern)))
    normalized_genre = Song.genre
    for whitespace in ("\t", "\n", "\r"):
        normalized_genre = func.replace(normalized_genre, whitespace, " ")
    # Song.genre is String(100); 7 passes collapse up to 128 spaces to one.
    for _ in range(7):
        normalized_genre = func.replace(normalized_genre, "  ", " ")
    normalized_genre = func.lower(func.trim(normalized_genre))
    if genre == '__missing__':
        query = query.filter(
            or_(
                Song.genre.is_(None),
                normalized_genre == '',
                normalized_genre == 'unknown',
            )
        )
    elif normalized_genre_filter:
        query = query.filter(normalized_genre == normalized_genre_filter)
    preview_filters = [
        Song.preview_url.isnot(None),
        Song.spotify_preview_url.isnot(None),
        Song.deezer_preview_url.isnot(None),
        Song.apple_preview_url.isnot(None),
        Song.youtube_preview_url.isnot(None),
    ]
    if has_preview in {'true', '1', 'yes'}:
        query = query.filter(or_(*preview_filters))
    elif has_preview in {'false', '0', 'no'}:
        query = query.filter(
            Song.preview_url.is_(None),
            Song.spotify_preview_url.is_(None),
            Song.deezer_preview_url.is_(None),
            Song.apple_preview_url.is_(None),
            Song.youtube_preview_url.is_(None),
        )
    if year is not None:
        query = query.filter(Song.year == year)
    if used_min is not None:
        query = query.filter(Song.used_count >= used_min)
    if used_max is not None:
        query = query.filter(or_(Song.used_count <= used_max, Song.used_count.is_(None)))

    query = query.order_by(Song.artist.asc(), Song.title.asc(), Song.id.asc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    tags = Tag.query.order_by(Tag.name.asc()).all()
    total_songs = Song.query.count()
    unique_artists = db.session.query(func.count(func.distinct(Song.artist))).scalar() or 0
    unique_genres = (
        db.session.query(func.count(func.distinct(Song.genre)))
        .filter(Song.genre.isnot(None), Song.genre != '')
        .scalar()
        or 0
    )
    most_used = db.session.query(func.max(Song.used_count)).scalar() or 0
    query_args = {
        'q': query_text or None,
        'genre': genre or None,
        'has_preview': has_preview or None,
        'year': year,
        'used_min': used_min,
        'used_max': used_max,
        'per_page': per_page,
    }
    query_args = {key: value for key, value in query_args.items() if value not in (None, '')}

    return render_template(
        'view_songs.html',
        songs=pagination.items,
        tags=tags,
        pagination=pagination,
        query_args=query_args,
        filters={
            'q': query_text,
            'genre': genre,
            'has_preview': has_preview,
            'year': year,
            'used_min': used_min,
            'used_max': used_max,
            'per_page': per_page,
        },
        total_songs=total_songs,
        unique_artists=unique_artists,
        unique_genres=unique_genres,
        most_used=most_used,
    )

@core_bp.route('/data/<path:filepath>')
@login_required
def serve_user_audio(filepath):
    """
    Serve user custom audio files from the data directory
    """
    # This endpoint is exclusively for per-user uploaded audio. Never expose
    # the database, backups, or other files from the application data volume.
    parts = filepath.split('/')
    if (
        len(parts) < 3
        or parts[0] != 'custommp3'
        or any(not part or part in {'.', '..'} for part in parts)
    ):
        abort(404)

    # Resolve the real path to prevent path traversal attacks
    base_dir = os.path.realpath(app_data_dir())
    custom_root = os.path.realpath(app_data_path('custommp3'))
    user_dir = os.path.realpath(app_data_path('custommp3', parts[1]))
    expected_custom_root = os.path.join(base_dir, 'custommp3')
    expected_user_dir = os.path.join(custom_root, parts[1])
    requested_path = os.path.realpath(app_data_path(filepath))
    if (
        custom_root != expected_custom_root
        or user_dir != expected_user_dir
        or not requested_path.startswith(user_dir + os.sep)
    ):
        abort(404)
        
    username = parts[1]
    if username != current_user.username and not current_user.is_admin:
        abort(403)

    restore_data_audio(filepath)
    
    return send_from_directory(app_data_dir(), filepath)
