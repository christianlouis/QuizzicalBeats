"""
API routes for song operations in the Music Round application
"""
from flask import Blueprint, jsonify, request, current_app, session, redirect, url_for
from musicround.models import Song, Tag, SongTag, db, Round
from musicround.helpers.metadata import (
    get_deezer_track_metadata,
    get_song_metadata_by_isrc,
    normalize_popularity,
)
from flask_wtf.csrf import CSRFProtect
import traceback  # Add import at the top
import logging
from sqlalchemy import or_
from flask_login import login_required, current_user
import requests  # Import requests for direct API calls
from musicround.helpers.spotify_helper import get_spotify_token
from musicround.helpers.dropbox_helper import DROPBOX_API_TIMEOUT_SECONDS
from musicround.helpers.logging_utils import redact_authorization_header
from musicround.services import automation
from musicround.helpers.spotify_archive import SpotifyArchiveError, search_spotify_archive_catalog

api_bp = Blueprint('api', __name__, url_prefix='/api')


def _song_payload(song):
    """Return compact song JSON for list/search endpoints."""
    preview_url = (
        song.preview_url
        or song.spotify_preview_url
        or song.deezer_preview_url
        or song.apple_preview_url
        or song.youtube_preview_url
    )
    return {
        'id': song.id,
        'title': song.title,
        'artist': song.artist,
        'year': song.year,
        'genre': song.genre,
        'cover_url': song.cover_url,
        'preview_url': preview_url,
        'used_count': song.used_count or 0,
        'last_used': song.last_used.isoformat() if song.last_used else None,
        'source': song.source,
        'spotify_id': song.spotify_id,
        'deezer_id': song.deezer_id,
    }


def _safe_dropbox_api_error(status_code, message='Dropbox API error', **extra):
    """Return a stable Dropbox API error without provider raw bodies or tracebacks."""
    payload = {
        'error': message,
        'code': 'dropbox_api_error',
        'status_code': status_code,
    }
    payload.update(extra)
    return jsonify(payload)


def _safe_spotify_api_error(status_code, message='Spotify API error'):
    """Return a stable Spotify API error without provider raw bodies or traces."""
    return jsonify({
        'error': message,
        'code': 'spotify_api_error',
        'status_code': status_code,
    })


def _bool_arg(name):
    value = request.args.get(name)
    if value is None:
        return None
    return value.lower() in {'1', 'true', 'yes', 'on'}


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


def _float_arg(name, default=None, minimum=None, maximum=None):
    raw_value = request.args.get(name)
    if raw_value in (None, ''):
        return default
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _filtered_song_query():
    """Apply common catalog filters from request query parameters."""
    query = Song.query
    search = (request.args.get('q') or request.args.get('query') or '').strip()
    if search:
        pattern = f'%{search}%'
        query = query.filter(or_(Song.title.ilike(pattern), Song.artist.ilike(pattern)))

    genre = (request.args.get('genre') or '').strip()
    if genre:
        query = query.filter(Song.genre.ilike(genre))

    year = _int_arg('year')
    if year is not None:
        query = query.filter(Song.year == year)
    year_min = _int_arg('year_min')
    if year_min is not None:
        query = query.filter(Song.year >= year_min)
    year_max = _int_arg('year_max')
    if year_max is not None:
        query = query.filter(Song.year <= year_max)

    has_preview = _bool_arg('has_preview')
    if has_preview is True:
        query = query.filter(or_(
            Song.preview_url.isnot(None),
            Song.spotify_preview_url.isnot(None),
            Song.deezer_preview_url.isnot(None),
            Song.apple_preview_url.isnot(None),
            Song.youtube_preview_url.isnot(None),
        ))
    elif has_preview is False:
        query = query.filter(
            Song.preview_url.is_(None),
            Song.spotify_preview_url.is_(None),
            Song.deezer_preview_url.is_(None),
            Song.apple_preview_url.is_(None),
            Song.youtube_preview_url.is_(None),
        )

    unused_only = _bool_arg('unused_only')
    if unused_only:
        query = query.filter(or_(Song.used_count == 0, Song.used_count.is_(None)))

    return query


def _ordered_song_query(query):
    sort = request.args.get('sort', 'artist')
    direction = request.args.get('direction', 'asc')
    descending = direction == 'desc' or sort.startswith('-')
    sort = sort[1:] if sort.startswith('-') else sort
    allowed = {
        'artist': Song.artist,
        'title': Song.title,
        'genre': Song.genre,
        'year': Song.year,
        'used_count': Song.used_count,
        'last_used': Song.last_used,
        'id': Song.id,
    }
    column = allowed.get(sort, Song.artist)
    query = query.order_by(column.desc() if descending else column.asc())
    if sort not in {'artist', 'title'}:
        query = query.order_by(Song.artist.asc(), Song.title.asc())
    return query


@api_bp.route('/songs', methods=['GET'])
@login_required
def list_songs():
    """List songs with server-side filters and pagination."""
    page = _int_arg('page', default=1, minimum=1)
    per_page = _int_arg('per_page', default=50, minimum=1, maximum=200)
    query = _ordered_song_query(_filtered_song_query())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    return jsonify({
        'status': 'success',
        'data': [_song_payload(song) for song in pagination.items],
        'pagination': {
            'page': pagination.page,
            'per_page': pagination.per_page,
            'total': pagination.total,
            'pages': pagination.pages,
            'has_next': pagination.has_next,
            'has_prev': pagination.has_prev,
        },
        'filters': {
            'query': request.args.get('q') or request.args.get('query'),
            'genre': request.args.get('genre'),
            'year': request.args.get('year'),
            'year_min': request.args.get('year_min'),
            'year_max': request.args.get('year_max'),
            'has_preview': request.args.get('has_preview'),
            'unused_only': request.args.get('unused_only'),
            'sort': request.args.get('sort', 'artist'),
            'direction': request.args.get('direction', 'asc'),
        },
    })

@api_bp.route('/songs/<int:song_id>', methods=['GET'])
@login_required
def song_detail(song_id):
    """API endpoint for getting song details."""
    song = Song.query.get_or_404(song_id)
    # Return song details as JSON
    tag_list = [{'id': tag.id, 'name': tag.name} for tag in song.tags]

    return jsonify({
        'id': song.id,
        'title': song.title,
        'artist': song.artist,
        'genre': song.genre,
        'year': song.year,
        'isrc': song.isrc,
        'popularity': song.popularity,
        'used_count': song.used_count,
        'spotify_id': song.spotify_id,
        'deezer_id': song.deezer_id,
        'preview_url': song.preview_url,
        'cover_url': song.cover_url,
        'spotify_preview_url': song.spotify_preview_url,
        'deezer_preview_url': song.deezer_preview_url,
        'apple_preview_url': song.apple_preview_url,
        'youtube_preview_url': song.youtube_preview_url,
        'spotify_cover_url': song.spotify_cover_url,
        'deezer_cover_url': song.deezer_cover_url,
        'apple_cover_url': song.apple_cover_url,
        'metadata_sources': song.metadata_sources,
        'album_name': song.album_name,
        'source': song.source,
        'import_date': song.import_date.isoformat() if song.import_date else None,
        'tags': tag_list,
        # Add all Spotify audio features
        'acousticness': song.acousticness,
        'danceability': song.danceability,
        'energy': song.energy,
        'instrumentalness': song.instrumentalness,
        'key': song.key,
        'liveness': song.liveness,
        'loudness': song.loudness,
        'mode': song.mode,
        'speechiness': song.speechiness,
        'tempo': song.tempo,
        'time_signature': song.time_signature,
        'valence': song.valence,
        'duration_ms': song.duration_ms
    })


@api_bp.route('/songs/<int:song_id>', methods=['PUT', 'DELETE'])
@login_required
def mutate_song_detail(song_id):
    """API endpoint for updating and deleting song details.

    Songs form a shared, ownerless library, so only administrators may change
    or remove them.
    """
    if not current_user.is_admin:
        return jsonify({'error': 'Only administrators can edit or delete library songs'}), 403
    song = Song.query.get_or_404(song_id)

    if request.method == 'PUT':
        # Update song details
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'JSON body required'}), 400

        current_app.logger.info(f"Updating song {song_id} with data: {data}")
        
        # Update basic fields
        if data.get('title'):
            song.title = data['title']
        if data.get('artist'):
            song.artist = data['artist']
        if data.get('genre'):
            song.genre = data['genre']
        if data.get('year'):
            song.year = data['year']
        if data.get('isrc'):
            song.isrc = data['isrc']
        if 'popularity' in data and data['popularity'] is not None:
            try:
                song.popularity = normalize_popularity(data['popularity'])
            except (ValueError, TypeError):
                current_app.logger.warning(f"Invalid popularity value: {data['popularity']}")
        
        # Update IDs
        if data.get('spotify_id'):
            song.spotify_id = data['spotify_id']
        if data.get('deezer_id'):
            song.deezer_id = data['deezer_id']
            
        # Update URLs
        if data.get('preview_url'):
            song.preview_url = data['preview_url']
        if data.get('cover_url'):
            song.cover_url = data['cover_url']
            
        # Save changes
        db.session.commit()
        current_app.logger.info(f"Song {song_id} updated successfully")
        
        # Return updated song details including tags
        tag_list = [{'id': tag.id, 'name': tag.name} for tag in song.tags]
        
        return jsonify({
            'id': song.id,
            'title': song.title,
            'artist': song.artist,
            'genre': song.genre,
            'year': song.year,
            'isrc': song.isrc,
            'popularity': song.popularity,
            'preview_url': song.preview_url,
            'cover_url': song.cover_url,
            'tags': tag_list
        })

    if request.method != 'DELETE':
        return jsonify({'error': 'Method not allowed'}), 405

    # Check for exact membership in the comma-separated round song list without
    # loading every Round row into Python.
    song_id_token = str(song.id)
    rounds_with_song = [
        round_id for (round_id,) in Round.query.with_entities(Round.id).filter(
            or_(
                Round.songs == song_id_token,
                Round.songs.like(f'{song_id_token},%'),
                Round.songs.like(f'%,{song_id_token},%'),
                Round.songs.like(f'%,{song_id_token}'),
            )
        ).all()
    ]

    if rounds_with_song:
        # The song is used in rounds, return error
        return jsonify({
            'error': 'Cannot delete song as it is used in rounds',
            'rounds': rounds_with_song
        }), 400

    # Delete the song
    title = song.title
    artist = song.artist
    db.session.delete(song)
    db.session.commit()
    current_app.logger.info(f"Song {song_id} ({title} by {artist}) deleted successfully")

    return jsonify({
        'message': f"Song '{title}' by {artist} deleted successfully",
        'id': song_id
    })

@api_bp.route('/songs/<int:song_id>/refresh-metadata', methods=['POST'])
@login_required
def refresh_song_metadata(song_id):
    """Refresh one song with Deezer-only or full provider metadata."""
    song = Song.query.get_or_404(song_id)
    provider = (request.args.get('provider') or 'deezer').strip().lower()
    if provider not in {'deezer', 'full'}:
        return jsonify({'error': 'provider must be deezer or full'}), 400

    if provider == 'deezer' and not song.deezer_id:
        return jsonify({'error': 'Song has no Deezer ID to refresh metadata'}), 400
    if provider == 'full' and not song.isrc:
        current_app.logger.warning(f"Cannot fully refresh metadata for song {song_id} - no ISRC code")
        return jsonify({'error': 'Song has no ISRC code for a full metadata refresh'}), 400
    
    try:
        if provider == 'deezer':
            current_app.logger.debug(
                "Starting Deezer-only metadata refresh for song %s with Deezer ID %s",
                song_id,
                song.deezer_id,
            )
            metadata = get_deezer_track_metadata(song.deezer_id, current_app)
        else:
            current_app.logger.debug(
                "Starting full metadata refresh for song %s with ISRC %s",
                song_id,
                song.isrc,
            )
            metadata = get_song_metadata_by_isrc(song.isrc, current_app)
        
        if not metadata or (provider == 'deezer' and not metadata.get('deezer_id')):
            current_app.logger.warning("No %s metadata found for song %s", provider, song_id)
            return jsonify({'error': 'No metadata found for this song'}), 404
        
        # Debug the metadata received
        current_app.logger.debug(f"Received metadata structure: {type(metadata).__name__}")
        for key, value in metadata.items():
            value_type = type(value).__name__
            value_str = str(value)
            if len(value_str) > 100:
                value_str = value_str[:100] + "..."
            current_app.logger.debug(f"Metadata key '{key}' = {value_str} (type: {value_type})")
        
        # Update song with new metadata
        if metadata.get('title'):
            current_app.logger.debug(f"Updating title to '{metadata['title']}'")
            song.title = metadata['title']
        if metadata.get('artist_name'):
            current_app.logger.debug(f"Updating artist to '{metadata['artist_name']}'")
            song.artist = metadata['artist_name']
        if metadata.get('genre'):
            current_app.logger.debug(f"Updating genre to '{metadata['genre']}' (type: {type(metadata['genre']).__name__})")
            song.genre = metadata['genre']
            
            # Import helper for creating tags from genre
            from musicround.helpers.import_helper import ImportHelper
            ImportHelper.create_tags_from_genre(song, metadata['genre'])
            
        if metadata.get('year'):
            current_app.logger.debug(f"Updating year to '{metadata['year']}'")
            song.year = metadata['year']
        if metadata.get('isrc'):
            song.isrc = metadata['isrc']
        
        # Check additional metadata for genres and add tags from there too
        if 'genres' in metadata:
            current_app.logger.debug("Creating tags from additional genres")
            from musicround.helpers.import_helper import ImportHelper
            ImportHelper.create_tags_from_genre(song, metadata['genres'])
        
        # Update URLs if available
        if metadata.get('preview_url'):
            current_app.logger.debug("Updating preview_url")
            song.preview_url = metadata['preview_url']
        if metadata.get('cover_url'):
            current_app.logger.debug("Updating cover_url")
            song.cover_url = metadata['cover_url']
        
        # Update platform-specific IDs if available
        if metadata.get('spotify_id'):
            song.spotify_id = metadata['spotify_id']
        if metadata.get('deezer_id'):
            song.deezer_id = metadata['deezer_id']
            
        # Update platform-specific preview URLs
        if metadata.get('spotify_preview_url'):
            song.spotify_preview_url = metadata['spotify_preview_url']
        if metadata.get('deezer_preview_url'):
            song.deezer_preview_url = metadata['deezer_preview_url']
        if metadata.get('apple_preview_url'):
            song.apple_preview_url = metadata['apple_preview_url']
        if metadata.get('youtube_preview_url'):
            song.youtube_preview_url = metadata['youtube_preview_url']
            
        # Update platform-specific cover URLs
        if metadata.get('spotify_cover_url'):
            song.spotify_cover_url = metadata['spotify_cover_url']
        if metadata.get('deezer_cover_url'):
            song.deezer_cover_url = metadata['deezer_cover_url']
        if metadata.get('apple_cover_url'):
            song.apple_cover_url = metadata['apple_cover_url']
            
        # Update popularity if available
        if metadata.get('popularity') is not None:
            song.popularity = normalize_popularity(metadata['popularity'])
            
        # Store metadata sources
        if metadata.get('sources'):
            try:
                sources_str = ','.join(metadata['sources'])
                current_app.logger.debug(f"Setting metadata_sources to '{sources_str}'")
                song.metadata_sources = sources_str
            except Exception as source_error:
                current_app.logger.error(f"Error joining metadata sources: {source_error}")
                current_app.logger.error(
                    "Metadata sources value: %s (type: %s)",
                    metadata['sources'],
                    type(metadata['sources']).__name__,
                )
        
        # Save changes to the database
        try:
            current_app.logger.debug("Committing changes to database")
            db.session.commit()
            current_app.logger.info(f"Metadata for song {song_id} updated successfully with sources: {metadata.get('sources')}")
        except Exception as db_error:
            db.session.rollback()
            current_app.logger.error(f"Database commit error: {db_error}")
            current_app.logger.error(f"Traceback: {traceback.format_exc()}")
            return jsonify({
                'error': 'Unable to save refreshed song metadata.',
                'code': 'metadata_refresh_save_failed',
            }), 500
        
        # Return updated song details including tags
        tag_list = [{'id': tag.id, 'name': tag.name} for tag in song.tags]
        
        return jsonify({
            'id': song.id,
            'title': song.title,
            'artist': song.artist,
            'genre': song.genre,
            'year': song.year,
            'isrc': song.isrc,
            'popularity': song.popularity,
            'preview_url': song.preview_url,
            'cover_url': song.cover_url,
            'spotify_id': song.spotify_id,
            'deezer_id': song.deezer_id,
            'spotify_preview_url': song.spotify_preview_url,
            'deezer_preview_url': song.deezer_preview_url,
            'apple_preview_url': song.apple_preview_url,
            'youtube_preview_url': song.youtube_preview_url,
            'metadata_sources': song.metadata_sources,
            'tags': tag_list
        })
        
    except Exception as e:
        current_app.logger.error(f"Error refreshing metadata for song {song_id}: {str(e)}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        return jsonify({
            'error': 'Unable to refresh song metadata.',
            'code': 'metadata_refresh_failed',
        }), 500

# New API routes for tag operations

@api_bp.route('/tags', methods=['GET'])
@login_required
def list_tags():
    """Get all available tags"""
    tags = Tag.query.order_by(Tag.name).all()
    return jsonify({
        'tags': [{'id': tag.id, 'name': tag.name} for tag in tags]
    })

@api_bp.route('/tags', methods=['POST'])
@login_required
def create_tag():
    """Create a new tag"""
    data = request.get_json()
    
    if not data or not data.get('name'):
        return jsonify({'error': 'Tag name is required'}), 400
    
    tag_name = data['name'].strip()
    
    # Check if tag already exists
    existing_tag = Tag.query.filter(Tag.name.ilike(tag_name)).first()
    if existing_tag:
        return jsonify({
            'message': 'Tag already exists',
            'tag': {'id': existing_tag.id, 'name': existing_tag.name}
        })
    
    # Create new tag
    new_tag = Tag(name=tag_name)
    db.session.add(new_tag)
    db.session.commit()
    
    return jsonify({
        'message': 'Tag created successfully',
        'tag': {'id': new_tag.id, 'name': new_tag.name}
    }), 201

@api_bp.route('/songs/<int:song_id>/tags', methods=['GET'])
@login_required
def get_song_tags(song_id):
    """Get all tags for a specific song"""
    song = Song.query.get_or_404(song_id)
    
    return jsonify({
        'song_id': song_id,
        'tags': [{'id': tag.id, 'name': tag.name} for tag in song.tags]
    })

@api_bp.route('/songs/<int:song_id>/tags', methods=['POST'])
@login_required
def add_tag_to_song(song_id):
    """Add a tag to a song"""
    song = Song.query.get_or_404(song_id)
    data = request.get_json()
    
    if not data:
        return jsonify({'error': 'No data provided'}), 400
    
    # Check if we're adding an existing tag or creating a new one
    if data.get('tag_id'):
        # Add existing tag
        tag = Tag.query.get_or_404(data['tag_id'])
    elif data.get('tag_name'):
        # Find or create tag
        tag_name = data['tag_name'].strip()
        tag = Tag.query.filter(Tag.name.ilike(tag_name)).first()
        
        if not tag:
            tag = Tag(name=tag_name)
            db.session.add(tag)
            db.session.commit()
    else:
        return jsonify({'error': 'Either tag_id or tag_name must be provided'}), 400
    
    # Check if the song already has this tag
    if tag in song.tags:
        return jsonify({
            'message': f"Song '{song.title}' already has tag '{tag.name}'",
            'song_id': song_id,
            'tag': {'id': tag.id, 'name': tag.name}
        })
    
    # Add tag to song
    song.tags.append(tag)
    db.session.commit()
    
    return jsonify({
        'message': f"Tag '{tag.name}' added to song '{song.title}'",
        'song_id': song_id,
        'tag': {'id': tag.id, 'name': tag.name}
    })

@api_bp.route('/songs/<int:song_id>/tags/<int:tag_id>', methods=['DELETE'])
@login_required
def remove_tag_from_song(song_id, tag_id):
    """Remove a tag from a song"""
    song = Song.query.get_or_404(song_id)
    tag = Tag.query.get_or_404(tag_id)
    
    # Check if the song has this tag
    if tag not in song.tags:
        return jsonify({
            'message': f"Song '{song.title}' doesn't have tag '{tag.name}'",
            'song_id': song_id,
            'tag_id': tag_id
        })
    
    # Remove tag from song
    song.tags.remove(tag)
    db.session.commit()
    
    return jsonify({
        'message': f"Tag '{tag.name}' removed from song '{song.title}'",
        'song_id': song_id,
        'tag_id': tag_id
    })

@api_bp.route('/tags/<int:tag_id>', methods=['GET'])
@login_required
def get_songs_by_tag(tag_id):
    """Get all songs with a specific tag"""
    tag = Tag.query.get_or_404(tag_id)
    
    songs = []
    for song in tag.songs:
        songs.append({
            'id': song.id,
            'title': song.title,
            'artist': song.artist
        })
    
    return jsonify({
        'tag': {'id': tag.id, 'name': tag.name},
        'song_count': len(songs),
        'songs': songs
    })

@api_bp.route('/spotify/album/<album_id>', methods=['GET'])
@login_required
def get_spotify_album(album_id):
    try:
        # Check for Spotify access token
        access_token, _token_source = get_spotify_token()
        if not access_token:
            return jsonify({'error': 'No Spotify token available. Please authenticate with Spotify.'}), 401

        headers = {
            'Authorization': f'Bearer {access_token}'
        }

        # Get album details
        album_url = f'https://api.spotify.com/v1/albums/{album_id}'
        album_response = requests.get(album_url, headers=headers)
        album_response.raise_for_status()  # Raise an exception for HTTP errors
        album = album_response.json()

        # Get album tracks
        album_tracks_url = f'https://api.spotify.com/v1/albums/{album_id}/tracks?limit=50'
        album_tracks_response = requests.get(album_tracks_url, headers=headers)
        album_tracks_response.raise_for_status()
        album_tracks = album_tracks_response.json()
        
        # Format tracks
        tracks = []
        for track in album_tracks['items']:
            artist_names = [artist['name'] for artist in track['artists']]
            tracks.append({
                'name': track['name'],
                'artist': ', '.join(artist_names),
                'duration': track['duration_ms'],
                'track_number': track['track_number']
            })
        
        # Format album response
        album_data = {
            'id': album['id'],
            'name': album['name'],
            'artist': ', '.join([artist['name'] for artist in album['artists']]),
            'release_date': album['release_date'],
            'image_url': album['images'][0]['url'] if album['images'] else None,
            'total_tracks': album['total_tracks'],
            'tracks': tracks
        }
        
        return jsonify(album_data)
    except requests.exceptions.HTTPError as http_err:
        current_app.logger.error(f"HTTP error fetching Spotify album: {http_err} - {http_err.response.text}")
        return _safe_spotify_api_error(http_err.response.status_code), http_err.response.status_code
    except Exception as e:
        current_app.logger.error(f"Error fetching Spotify album: {str(e)}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        return jsonify({'error': 'Unable to fetch album details'}), 500

@api_bp.route('/spotify/playlist/<playlist_id>', methods=['GET'])
@login_required
def get_spotify_playlist(playlist_id):
    try:
        # Check for Spotify access token
        access_token, _token_source = get_spotify_token()
        if not access_token:
            return jsonify({'error': 'No Spotify token available. Please authenticate with Spotify.'}), 401

        headers = {
            'Authorization': f'Bearer {access_token}'
        }
          # Get playlist details
        playlist_url = f'https://api.spotify.com/v1/playlists/{playlist_id}'
        playlist_response = requests.get(playlist_url, headers=headers)
        playlist_response.raise_for_status()
        playlist = playlist_response.json()
        
        # Format tracks with pagination support
        tracks = []
        tracks_url = playlist['tracks']['href']  # Get the tracks URL for pagination
        offset = 0
        limit = 100  # Maximum limit for tracks per request
        total_tracks = playlist['tracks']['total']
        
        current_app.logger.info(f"Fetching {total_tracks} tracks from playlist {playlist_id}")
        
        # Fetch all tracks with pagination
        while True:
            # Construct URL with pagination parameters
            paginated_url = f"{tracks_url}?offset={offset}&limit={limit}"
            current_app.logger.info(f"Fetching tracks from offset {offset}, limit {limit}")
            
            tracks_response = requests.get(paginated_url, headers=headers)
            tracks_response.raise_for_status()
            tracks_data = tracks_response.json()
            
            # Process tracks from this page
            items = tracks_data.get('items', [])
            for item in items:
                if not item['track']:  # Handle cases where track might be None (e.g., local files in playlist)
                    continue
                    
                track = item['track']
                artist_names = [artist['name'] for artist in track['artists']]
                tracks.append({
                    'name': track['name'],
                    'artist': ', '.join(artist_names),
                    'duration': track['duration_ms'],
                    'album': track['album']['name'] if track.get('album') else ''
                })
            
            current_app.logger.info(f"Processed {len(items)} tracks, total so far: {len(tracks)}")
              # Check if we have more pages to fetch
            if not tracks_data.get('next') or len(items) < limit:
                current_app.logger.info(f"Finished fetching all tracks. Total tracks: {len(tracks)}")
                break
                
            offset += limit
        
        # Format playlist response
        playlist_data = {
            'id': playlist['id'],
            'name': playlist['name'],
            'description': playlist['description'],
            'owner': playlist['owner']['display_name'] or playlist['owner']['id'],
            'image_url': playlist['images'][0]['url'] if playlist['images'] else None,
            'followers': playlist['followers']['total'] if playlist.get('followers') else 0,
            'tracks': tracks
        }
        
        return jsonify(playlist_data)
    except requests.exceptions.HTTPError as http_err:
        current_app.logger.error(f"HTTP error fetching Spotify playlist: {http_err} - {http_err.response.text}")
        return _safe_spotify_api_error(http_err.response.status_code), http_err.response.status_code
    except Exception as e:
        current_app.logger.error(f"Error fetching Spotify playlist: {str(e)}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        return jsonify({'error': 'Unable to fetch playlist details'}), 500

@api_bp.route('/spotify/search', methods=['GET'])
@login_required
def spotify_search():
    query = request.args.get('q', '')
    search_type = request.args.get('type', 'track,artist,album')  # Default to searching for tracks, artists, and albums
    limit = request.args.get('limit', 20)

    if not query:
        return jsonify({"error": "Search query cannot be empty"}), 400

    access_token, _token_source = get_spotify_token()
    if not access_token:
        return jsonify({'error': 'No Spotify token available. Please authenticate with Spotify.'}), 401

    headers = {
        'Authorization': f'Bearer {access_token}'
    }
    params = {
        'q': query,
        'type': search_type,
        'limit': limit
    }

    try:
        search_url = 'https://api.spotify.com/v1/search'
        response = requests.get(search_url, headers=headers, params=params)
        response.raise_for_status()  # Raise an exception for HTTP errors
        search_results = response.json()
        return jsonify(search_results)

    except requests.exceptions.HTTPError as http_err:
        current_app.logger.error(f"HTTP error during Spotify search: {http_err} - {http_err.response.text}")
        return _safe_spotify_api_error(http_err.response.status_code), http_err.response.status_code
    except Exception as e:
        current_app.logger.error(f"Error during Spotify search: {str(e)}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        return jsonify({'error': 'Unable to perform Spotify search'}), 500

@api_bp.route('/deezer/album/<album_id>', methods=['GET'])
@login_required
def get_deezer_album(album_id):
    try:
        # Get album details from Deezer using the DeezerClient instance from Flask app config
        deezer_client = current_app.config.get('deezer')  # Using correct config key 'deezer'
        album = deezer_client.get_album(album_id)
        tracks = deezer_client.get_album_tracks(album_id)
        
        # Format tracks
        formatted_tracks = []
        for track in tracks:
            formatted_tracks.append({
                'name': track['title'],
                'artist': track['artist']['name'],
                'duration': track['duration'] * 1000,  # Convert to ms for consistency
                'track_number': track.get('track_position', 0)
            })
        
        # Format album response
        album_data = {
            'id': album['id'],
            'name': album['title'],
            'artist': album['artist']['name'],
            'release_date': album.get('release_date', ''),
            'image_url': album.get('cover_xl') or album.get('cover_big') or album.get('cover'),
            'total_tracks': album.get('nb_tracks', len(formatted_tracks)),
            'tracks': formatted_tracks
        }
        
        return jsonify(album_data)
    except Exception as e:
        current_app.logger.error(f"Error fetching Deezer album: {str(e)}")
        return jsonify({'error': 'Unable to fetch album details'}), 500

@api_bp.route('/deezer/playlist/<playlist_id>', methods=['GET'])
@login_required
def get_deezer_playlist(playlist_id):
    try:
        # Get playlist details from Deezer using the DeezerClient instance from Flask app config
        deezer_client = current_app.config.get('deezer')  # Using correct config key 'deezer'
        playlist = deezer_client.get_playlist(playlist_id)
        tracks = deezer_client.get_playlist_tracks(playlist_id)
        
        # Format tracks
        formatted_tracks = []
        for track in tracks:
            formatted_tracks.append({
                'name': track['title'],
                'artist': track['artist']['name'],
                'duration': track['duration'] * 1000,  # Convert to ms for consistency
                'album': track['album']['title'] if 'album' in track else ''
            })
        
        # Format playlist response
        playlist_data = {
            'id': playlist['id'],
            'name': playlist['title'],
            'description': playlist.get('description', ''),
            'owner': playlist.get('creator', {}).get('name', 'Unknown'),
            'image_url': playlist.get('picture_xl') or playlist.get('picture_big') or playlist.get('picture'),
            'followers': playlist.get('fans', 0),
            'tracks': formatted_tracks
        }
        
        return jsonify(playlist_data)
    except Exception as e:
        current_app.logger.error(f"Error fetching Deezer playlist: {str(e)}")
        return jsonify({'error': 'Unable to fetch playlist details'}), 500

@api_bp.route('/songs/search')
@login_required
def search_songs():
    """Search for songs by title or artist"""
    query = request.args.get('q', '')
    if not query or len(query) < 2:
        return jsonify([])
    
    current_app.logger.info(f"User {current_user.username} searching for songs with query: {query}")

    try:
        result = automation.find_songs(
            query=query,
            genre=request.args.get('genre'),
            tag=request.args.get('tag'),
            tags=request.args.getlist('tags') or None,
            year=_int_arg('year'),
            year_min=_int_arg('year_min'),
            year_max=_int_arg('year_max'),
            tempo_min=_float_arg('tempo_min'),
            tempo_max=_float_arg('tempo_max'),
            has_preview=_bool_arg('has_preview'),
            unused_only=_bool_arg('unused_only') is True,
            limit=_int_arg('limit', default=20, minimum=1, maximum=100) or 20,
        )
    except automation.AutomationError as exc:
        return jsonify({'error': str(exc)}), 400
    result_songs = result['songs']
    song_ids = [song['id'] for song in result_songs]
    metadata_by_id = {
        song['id']: {
            'search_score': song.get('search_score', 0),
            'match_reasons': song.get('match_reasons', []),
        }
        for song in result_songs
    }
    songs_by_id = {
        song.id: song
        for song in Song.query.filter(Song.id.in_(song_ids)).all()
    }
    payload = []
    for song_id in song_ids:
        if song_id not in songs_by_id:
            continue
        song_payload = _song_payload(songs_by_id[song_id])
        song_payload.update(metadata_by_id.get(song_id, {}))
        payload.append(song_payload)
    return jsonify(payload)


@api_bp.route('/songs/archive-search')
@login_required
def search_songs_archive():
    """Return review-only candidates from the internal offline Spotify archive."""
    try:
        payload = search_spotify_archive_catalog(
            current_app,
            request.args.get('q', ''),
            limit=_int_arg('limit', default=20, minimum=1, maximum=50) or 20,
        )
    except SpotifyArchiveError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(payload)

@api_bp.route('/songs/update-audio-features', methods=['POST'])
@login_required
def update_audio_features():
    """Update audio features for Spotify songs in the database"""
    # Get parameters from the request
    batch_size = request.json.get('batch_size', 50)  # Process in batches to avoid timeouts
    process_all = request.json.get('process_all', False)
    process_specific = request.json.get('process_specific', False)
    song_ids = request.json.get('song_ids', [])
    
    # If specific song IDs are provided, query those songs
    if process_specific and song_ids:
        query = Song.query.filter(
            Song.id.in_(song_ids),
            Song.spotify_id.isnot(None)  # Only process songs with Spotify IDs
        )
    else:
        # Query songs that have Spotify IDs but no audio features
        query = Song.query.filter(
            Song.spotify_id.isnot(None)  # Only process songs with Spotify IDs
        )
    
        # If not processing all, only select songs without audio features
        if not process_all:
            query = query.filter(Song.acousticness.is_(None))
    
    # Count total songs to process
    total_songs = query.count()
    
    if total_songs == 0:
        return jsonify({
            'success': True,
            'message': 'No songs found that need audio features.',
            'processed': 0,
            'total': 0
        })
    
    # Get bearer token from session
    bearer_token = session.get('direct_bearer_token')
    
    # If no direct bearer token found, try to use the standard access token as fallback
    if not bearer_token:
        bearer_token = session.get('access_token')
        if not bearer_token:
            return jsonify({
                'success': False,
                'message': 'No Spotify authentication token found in session.',
                'error': 'SPOTIFY_TOKEN_NOT_FOUND'
            }), 401
    
    # Create an instance of the SpotifyDirectClient for this request
    try:
        # Initialize our custom Spotify client with the bearer token
        from musicround.helpers.spotify_direct import SpotifyDirectClient
        direct_sp = SpotifyDirectClient(bearer_token=bearer_token)
    except Exception as e:
        current_app.logger.error(f"Error initializing SpotifyDirectClient: {str(e)}")
        return jsonify({
            'success': False,
            'message': 'Failed to initialize Spotify client',
            'error': 'SPOTIFY_DIRECT_CLIENT_INIT_FAILED',
        }), 500
    
    # Process songs in batches
    processed_count = 0
    error_count = 0
    
    # Get all matching songs (limit to reasonable number to prevent timeouts)
    songs = query.limit(1000).all()
    
    # Process in batches of batch_size
    for i in range(0, len(songs), batch_size):
        batch = songs[i:i+batch_size]
        track_ids = [song.spotify_id for song in batch]
        
        # Get audio features for this batch
        try:
            # Use our custom SpotifyDirectClient for batch audio features
            features = direct_sp.get_tracks_audio_features(track_ids)
            
            if not features:
                current_app.logger.warning(f"No audio features returned for batch {i//batch_size + 1}")
                error_count += len(batch)
                continue
                
            # Map features to songs by Spotify ID
            features_dict = {feature['id']: feature for feature in features if feature}
            
            # Update each song with its audio features
            for song in batch:
                if song.spotify_id in features_dict:
                    feature = features_dict[song.spotify_id]
                    
                    # Update song with audio features
                    song.acousticness = feature.get('acousticness')
                    song.danceability = feature.get('danceability')
                    song.energy = feature.get('energy')
                    song.instrumentalness = feature.get('instrumentalness')
                    song.key = feature.get('key')
                    song.liveness = feature.get('liveness')
                    song.loudness = feature.get('loudness')
                    song.mode = feature.get('mode')
                    song.speechiness = feature.get('speechiness')
                    song.tempo = feature.get('tempo')
                    song.time_signature = feature.get('time_signature')
                    song.valence = feature.get('valence')
                    song.duration_ms = feature.get('duration_ms')
                    song.analysis_url = feature.get('analysis_url')
                    
                    # Add audio features to metadata sources if not already present
                    if song.metadata_sources:
                        sources = song.metadata_sources.split(',')
                        if 'audio_features' not in sources:
                            sources.append('audio_features')
                            song.metadata_sources = ','.join(sources)
                    else:
                        song.metadata_sources = 'audio_features'
                    
                    processed_count += 1
                else:
                    current_app.logger.warning(f"No audio features found for song {song.id} ({song.spotify_id})")
                    error_count += 1
            
            # Save all changes to database
            db.session.commit()
            
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error processing audio features batch: {str(e)}")
            error_count += len(batch)
    
    return jsonify({
        'success': True,
        'message': f'Successfully updated audio features for {processed_count} songs. {error_count} errors.',
        'processed': processed_count,
        'errors': error_count,
        'total': total_songs
    })

@api_bp.route('/dropbox/folders', methods=['GET'])
@login_required
def list_dropbox_folders():
    """List folders from user's Dropbox account for the folder browser"""
    from flask_login import current_user
    from musicround.helpers.dropbox_helper import get_current_user_dropbox_token
    import requests
    import json
    
    # Check if user has Dropbox connected
    if not current_user.dropbox_token:
        current_app.logger.error("Dropbox folder listing failed: User has no Dropbox token")
        return jsonify({'error': 'Dropbox account not connected'}), 401
        
    # Get Dropbox token
    token = get_current_user_dropbox_token()
    if not token:
        current_app.logger.error("Dropbox folder listing failed: Failed to get valid token")
        return jsonify({'error': 'Failed to get valid Dropbox token'}), 401
    
    # Get the path from query params, default to empty string (root)
    path = request.args.get('path', '')
    
    from musicround.helpers.dropbox_helper import format_dropbox_path

    display_path = path if path else "/"
    path = format_dropbox_path(path)
        
    current_app.logger.info(f"Listing Dropbox folders for path: {display_path}")
        
    try:
        # Call Dropbox API to list folders
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json'
        }
        
        # Use the list_folder API with recursive=False to get only immediate children
        data = {
            'path': path,
            'recursive': False,
            'include_deleted': False,
            'include_has_explicit_shared_members': False,
            'include_mounted_folders': True,
            'include_non_downloadable_files': False
        }
        
        current_app.logger.debug(f"Sending request to Dropbox API: {json.dumps(data)}")
        current_app.logger.debug("Dropbox list_folder token present: %s", bool(token))
        current_app.logger.debug("Dropbox list_folder headers: %s", redact_authorization_header(headers))
        
        response = requests.post(
            'https://api.dropboxapi.com/2/files/list_folder',
            headers=headers,
            json=data,
            timeout=DROPBOX_API_TIMEOUT_SECONDS,
        )
        
        current_app.logger.debug(f"Dropbox API response status: {response.status_code}")
        
        if response.status_code != 200:
            current_app.logger.error(f"Dropbox API error: {response.status_code}, Response: {response.text}")
            
            # Check for specific error types to provide better messages
            try:
                error_data = response.json()
                
                # Handle "not_found" error by trying to create the folder if it's not root
                if (response.status_code == 409 and 
                    "not_found" in response.text and 
                    path != ""):
                    current_app.logger.info(f"Folder {display_path} doesn't exist, showing root folder instead")
                    # Return root folder with a note about the folder not existing
                    return list_root_folders(token, display_path)

                # Handle common errors
                if response.status_code == 401:
                    # Try to refresh the token and retry once
                    current_app.logger.info("Attempting to refresh Dropbox token and retry")
                    from musicround.helpers.dropbox_helper import refresh_dropbox_token_if_needed
                    
                    if current_user.dropbox_refresh_token:
                        refresh_result = refresh_dropbox_token_if_needed(current_user, force=True)
                        if refresh_result.get('success') and current_user.dropbox_token:
                            # Try again with the new token
                            headers['Authorization'] = f"Bearer {current_user.dropbox_token}"
                            response = requests.post(
                                'https://api.dropboxapi.com/2/files/list_folder',
                                headers=headers,
                                json=data,
                                timeout=DROPBOX_API_TIMEOUT_SECONDS,
                            )
                            
                            if response.status_code == 200:
                                # Success! Continue with processing
                                current_app.logger.info("Successfully refreshed token and retrieved folders")
                            else:
                                current_app.logger.error(f"Still failed after token refresh: {response.status_code}, {response.text}")
                                return _safe_dropbox_api_error(response.status_code), response.status_code
                        else:
                            current_app.logger.error("Token refresh failed")
                            return _safe_dropbox_api_error(
                                401,
                                message=refresh_result.get(
                                    'message',
                                    'Dropbox token refresh failed.',
                                ),
                                reconnect_required=bool(refresh_result.get('reconnect_required')),
                            ), 401
                
                if response.status_code != 200:  # If we're still having an error
                    return _safe_dropbox_api_error(response.status_code), response.status_code
                
            except Exception as json_error:
                current_app.logger.error(f"Error parsing Dropbox error response: {str(json_error)}")
                current_app.logger.error(
                    "Dropbox list_folder non-JSON error body: %s",
                    response.text[:1000],
                )
                return _safe_dropbox_api_error(response.status_code), 502
        
        # Process the successful response
        result = response.json()
        current_app.logger.debug(f"Received Dropbox response: {json.dumps(result)[:1000] if len(json.dumps(result)) > 1000 else json.dumps(result)}")
            
        # Filter to only include folders
        folders = []
        for entry in result.get('entries', []):
            if entry.get('.tag') == 'folder':
                folders.append({
                    'name': entry.get('name', ''),
                    'path_display': entry.get('path_display', ''),
                    'id': entry.get('id', '')
                })
        
        current_app.logger.info(f"Successfully listed {len(folders)} folders in path '{display_path}'")
                
        return jsonify({
            'path': display_path,
            'folders': folders
        })
        
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"Error listing Dropbox folders: {str(e)}")
        current_app.logger.error(f"Traceback: {error_traceback}")
        return jsonify({
            'error': 'Unexpected Dropbox folder listing error.',
            'code': 'dropbox_folder_list_failed',
            'message': 'An unexpected error occurred while listing Dropbox folders'
        }), 500

@api_bp.route('/dropbox/create-folder', methods=['POST'])
@login_required
def create_dropbox_folder():
    """Create a new folder in the user's Dropbox account"""
    from flask_login import current_user
    from musicround.helpers.dropbox_helper import get_current_user_dropbox_token
    import requests
    import json
    
    # Check if user has Dropbox connected
    if not current_user.dropbox_token:
        current_app.logger.error("Dropbox folder creation failed: User has no Dropbox token")
        return jsonify({'error': 'Dropbox account not connected'}), 401
        
    # Get Dropbox token
    token = get_current_user_dropbox_token()
    if not token:
        current_app.logger.error("Dropbox folder creation failed: Failed to get valid token")
        return jsonify({'error': 'Failed to get valid Dropbox token'}), 401
    
    # Get path and new folder name from request
    data = request.get_json()
    if not data or 'parent_path' not in data or 'folder_name' not in data:
        return jsonify({'error': 'Missing required parameters: parent_path and folder_name'}), 400
    
    parent_path = data['parent_path']
    folder_name = data['folder_name'].strip()
    
    # Validate folder name - basic validation
    if not folder_name:
        return jsonify({'error': 'Folder name cannot be empty'}), 400
        
    if any(char in folder_name for char in ['/', '\\', ':', '*', '?', '"', '<', '>', '|']):
        return jsonify({'error': 'Folder name contains invalid characters'}), 400
    
    from musicround.helpers.dropbox_helper import format_dropbox_path

    full_path = format_dropbox_path(parent_path + '/' + folder_name)
    
    current_app.logger.info(f"Creating Dropbox folder: {full_path}")
    
    try:
        # Call Dropbox API to create folder
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json'
        }
        
        data = {
            'path': full_path,
            'autorename': False
        }
        
        current_app.logger.debug(f"Sending request to Dropbox API: {json.dumps(data)}")
        
        response = requests.post(
            'https://api.dropboxapi.com/2/files/create_folder_v2',
            headers=headers,
            json=data,
            timeout=DROPBOX_API_TIMEOUT_SECONDS,
        )
        
        current_app.logger.debug(f"Dropbox API response status: {response.status_code}")
        
        if response.status_code != 200:
            current_app.logger.error(f"Dropbox API error: {response.status_code}, Response: {response.text}")
            
            try:
                response.json()
                
                # Special handling for conflict (folder already exists)
                if response.status_code == 409 and 'conflict' in response.text:
                    return jsonify({
                        'error': 'A folder with this name already exists',
                        'code': 'dropbox_folder_exists',
                        'status_code': response.status_code,
                    }), 409
                
                return _safe_dropbox_api_error(response.status_code), response.status_code
                
            except Exception as json_error:
                current_app.logger.error(f"Error parsing Dropbox error response: {str(json_error)}")
                current_app.logger.error(
                    "Dropbox create_folder non-JSON error body: %s",
                    response.text[:1000],
                )
                return _safe_dropbox_api_error(response.status_code), 502
        
        # Process the successful response
        result = response.json()
        current_app.logger.debug(f"Received Dropbox response: {json.dumps(result)}")
        
        # Extract metadata from result
        metadata = result.get('metadata', {})
        
        current_app.logger.info(f"Successfully created folder: {full_path}")
        
        return jsonify({
            'success': True,
            'path': metadata.get('path_display', full_path),
            'name': metadata.get('name', folder_name),
            'id': metadata.get('id', '')
        })
        
    except Exception as e:
        error_traceback = traceback.format_exc()
        current_app.logger.error(f"Error creating Dropbox folder: {str(e)}")
        current_app.logger.error(f"Traceback: {error_traceback}")
        return jsonify({
            'error': 'Unexpected Dropbox folder creation error.',
            'code': 'dropbox_folder_create_failed',
            'message': 'An unexpected error occurred while creating Dropbox folder'
        }), 500

def list_root_folders(token, attempted_path=None):
    """Get root folders as a fallback when requested path doesn't exist"""
    import requests
    import json
    
    try:
        # Call Dropbox API to list root folders
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json'
        }
        
        data = {
            'path': "",  # Empty string for root
            'recursive': False,
            'include_deleted': False,
            'include_has_explicit_shared_members': False,
            'include_mounted_folders': True,
            'include_non_downloadable_files': False
        }
        
        current_app.logger.debug("Listing root folders as fallback")
        
        response = requests.post(
            'https://api.dropboxapi.com/2/files/list_folder',
            headers=headers,
            json=data,
            timeout=DROPBOX_API_TIMEOUT_SECONDS,
        )
        
        if response.status_code != 200:
            current_app.logger.error(f"Root folder listing failed: {response.status_code}, {response.text}")
            payload_json = _safe_dropbox_api_error(response.status_code).get_json()
            payload_json['attempted_path'] = attempted_path
            return jsonify(payload_json), response.status_code
        
        # Process the successful response
        result = response.json()
        
        # Filter to only include folders
        folders = []
        for entry in result.get('entries', []):
            if entry.get('.tag') == 'folder':
                folders.append({
                    'name': entry.get('name', ''),
                    'path_display': entry.get('path_display', ''),
                    'id': entry.get('id', '')
                })
        
        message = None
        if attempted_path:
            message = f"Folder '{attempted_path}' doesn't exist. Showing root folder instead."
        
        return jsonify({
            'path': '/',
            'folders': folders,
            'warning': message
        })
        
    except Exception as e:
        current_app.logger.error(f"Error listing root folders: {str(e)}")
        return jsonify({
            'error': 'Unexpected Dropbox root-folder listing error.',
            'code': 'dropbox_root_folder_list_failed',
            'message': 'An unexpected error occurred while listing Dropbox root folders',
            'attempted_path': attempted_path
        }), 500
