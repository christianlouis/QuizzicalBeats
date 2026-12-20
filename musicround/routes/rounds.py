import os
import shutil
import base64
import tempfile
import requests
import logging
from datetime import datetime
from io import BytesIO
import re
import zipfile
import io
import json
import math
import threading
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, session, redirect, request, render_template, url_for, current_app, send_file, jsonify, flash, abort
from flask_login import current_user, login_required
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import contains_eager, joinedload
from werkzeug.utils import secure_filename
from musicround.models import PlannedQuizRound, Round, RoundAccessEvent, RoundAudioScript, RoundExport, RoundShare, Song, SystemSetting, User, db
from pydub import AudioSegment
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from musicround.helpers.auth_helpers import oauth
from musicround.helpers.deezer_account import get_current_user_deezer_account
from musicround.helpers.playlist_providers import PlaylistProviderError
from musicround.helpers.spotify_helper import get_current_user_spotify_token
from musicround.helpers.email_helper import send_email as send_quiz_email
from musicround.helpers.round_email import DEFAULT_ROUND_EMAIL_BODY, round_email_bundle
from musicround.helpers import mp3_variants
from musicround.helpers.paths import app_data_path
from musicround.helpers.audio_store import persist_audio_file, restore_audio_file, restore_data_audio
from musicround.helpers import round_notifications
from musicround.helpers.storage_health import (
    check_round_artifact_storage,
    round_artifact_store,
    round_mp3_path,
    round_pdf_path,
)
from musicround.services import automation, round_playlists
from musicround.services.automation import AutomationError

rounds_bp = Blueprint('rounds', __name__, url_prefix='/rounds')

ROUND_MP3_BASE_AUDIO_ERROR = "Required round audio could not be loaded. Check the server logs."
ROUND_MP3_NUMBER_AUDIO_ERROR = "Round number audio could not be loaded. Check the server logs."
ROUND_MP3_PREVIEW_MISSING_ERROR = "Song preview audio is missing. Replace the song and try again."
ROUND_MP3_PREVIEW_DOWNLOAD_ERROR = "Song preview audio could not be downloaded. Check the server logs."
ROUND_MP3_PREVIEW_PROCESSING_ERROR = "Song preview audio could not be processed. Check the server logs."
ROUND_MP3_EXPORT_ERROR = "MP3 generation failed. Check the server logs."
ROUND_PDF_GENERATION_ERROR = "PDF generation failed. Check the server logs."
ROUND_QUALITY_SESSION_REPORT_MAX_CHARS = 2000
ROUND_MP3_STATUS_EXISTS = 'exists'
ROUND_MP3_STATUS_GENERATED = 'generated'
ROUND_MP3_STATUS_REGENERATED = 'regenerated'
ROUND_SHARE_VALID_ROLES = {'viewer', 'comment', 'editor', 'producer', 'admin'}
ROUND_SHARE_EDIT_ROLES = {'editor', 'producer', 'admin'}
ROUND_SHARE_PRODUCE_ROLES = {'producer', 'admin'}
ROUND_SHARE_MANAGE_ROLES = {'admin'}
ROUND_SHARE_COMMENT_ROLES = {'comment', 'editor', 'producer', 'admin'}


ROUND_MP3_DEFAULT_CLIP_SECONDS = 30.0
ROUND_MP3_CLIP_FADE_MS = 750

# Output format of generated round MP3s. Song previews arrive as lossy MP3s
# already (Deezer: 128 kbps, 44.1 kHz stereo), so the round is decoded once,
# assembled as PCM, and encoded exactly once at the highest MP3 quality. A
# 128 kbps re-encode of a 128 kbps source smears transients audibly.
ROUND_MP3_FRAME_RATE = 44100
ROUND_MP3_CHANNELS = 2
ROUND_MP3_SAMPLE_WIDTH = 2
ROUND_MP3_DEFAULT_BITRATE = '320k'


def _round_mp3_bitrate():
    """Return the configured CBR bitrate for generated round MP3s."""
    value = str(current_app.config.get('ROUND_MP3_BITRATE') or ROUND_MP3_DEFAULT_BITRATE).strip()
    return value if re.fullmatch(r'\d{2,3}k', value) else ROUND_MP3_DEFAULT_BITRATE


def _conform_round_audio(audio):
    """Bring a segment to the round's PCM format before concatenation.

    pydub concatenation upgrades every segment to the highest sample rate in
    the mix with a simple linear resampler. Conforming each segment to
    44.1 kHz stereo first means song previews, which already have that
    format, are never resampled; only speech segments are converted.
    """
    if audio.frame_rate != ROUND_MP3_FRAME_RATE:
        audio = audio.set_frame_rate(ROUND_MP3_FRAME_RATE)
    if audio.channels != ROUND_MP3_CHANNELS:
        audio = audio.set_channels(ROUND_MP3_CHANNELS)
    if audio.sample_width != ROUND_MP3_SAMPLE_WIDTH:
        audio = audio.set_sample_width(ROUND_MP3_SAMPLE_WIDTH)
    return audio


def _export_round_mp3(audio, path):
    """Encode the assembled round once as high quality CBR MP3."""
    return audio.export(
        path,
        format='mp3',
        bitrate=_round_mp3_bitrate(),
        # LAME's highest-quality psychoacoustic search (-q 0).
        parameters=['-compression_level', '0'],
    )


def _round_clip_limit_ms():
    """Return the maximum length of one song clip in a generated round MP3.

    Deezer normally serves 30 second previews, but some sources return longer
    audio (for example 90 second previews). Clips are capped so every track in
    a round has the same, quiz-friendly length.
    """
    raw_value = current_app.config.get('ROUND_MP3_CLIP_SECONDS', ROUND_MP3_DEFAULT_CLIP_SECONDS)
    try:
        seconds = float(raw_value)
    except (TypeError, ValueError):
        seconds = ROUND_MP3_DEFAULT_CLIP_SECONDS
    if seconds <= 0:
        return None
    return int(seconds * 1000)


def _cap_song_clip(audio):
    """Trim a song preview to the configured clip length with a short fade-out."""
    limit_ms = _round_clip_limit_ms()
    if limit_ms is None or len(audio) <= limit_ms:
        return audio
    fade_ms = min(ROUND_MP3_CLIP_FADE_MS, limit_ms // 4)
    return audio[:limit_ms].fade_out(fade_ms)


def _configured_tts_services():
    """TTS services that have credentials in this deployment."""
    cfg = current_app.config
    services = []
    if cfg.get('AWS_ACCESS_KEY_ID') and cfg.get('AWS_SECRET_ACCESS_KEY'):
        services.append('polly')
    if cfg.get('ELEVENLABS_API_KEY'):
        services.append('elevenlabs')
    if cfg.get('OPENAI_API_KEY'):
        services.append('openai')
    return services


def _number_audio_tts_services():
    """Order in which TTS services are tried for number announcements.

    An explicit NUMBER_AUDIO_TTS_SERVICE comes first, then the admin's
    system-wide default TTS service, then every other configured service.
    Services without credentials are skipped.
    """
    configured = _configured_tts_services()
    preferred = [current_app.config.get('NUMBER_AUDIO_TTS_SERVICE') or None]
    try:
        preferred.append(SystemSetting.get('default_tts_service'))
    except Exception:  # pragma: no cover - settings table unavailable
        pass
    order = []
    for service in preferred + configured:
        if service and service in configured and service not in order:
            order.append(service)
    return order


def _number_audio_tts_options(service):
    """Voice/model for generated announcements (system default voice)."""
    options = {}
    try:
        if SystemSetting.get('default_tts_service') == service:
            voice = SystemSetting.get('default_tts_voice')
            model = SystemSetting.get('default_tts_model')
            if voice:
                options['voice'] = voice
            if model:
                options['model'] = model
    except Exception:  # pragma: no cover - settings table unavailable
        pass
    if service == 'elevenlabs' and options.get('model', '').startswith('eleven_mono'):
        options.pop('model')
    if service == 'elevenlabs':
        options.setdefault('model', 'eleven_multilingual_v2')
    return options


def _bundled_announcement_count():
    """Number of consecutive bundled announcements (1.mp3, 2.mp3, ...)."""
    count = 0
    while os.path.exists(
        os.path.join(current_app.root_path, 'static', 'audio', f'{count + 1}.mp3')
    ):
        count += 1
    return count


def _number_announcement_audio(number, use_bundled=True, services=None):
    """Load the spoken announcement for track ``number``.

    Bundled announcements exist for the first tracks only. Other announcements
    are generated once with text-to-speech and cached next to the generated
    round files. Callers that need more tracks than are bundled pass
    ``use_bundled=False`` so every number in a round comes from one voice.
    """
    audio, _service = _number_announcement_audio_with_service(number, use_bundled, services)
    return audio


def _number_announcement_audio_with_service(number, use_bundled=True, services=None):
    """Like ``_number_announcement_audio`` but also return the TTS service used."""
    static_path = os.path.join(current_app.root_path, 'static', 'audio', f'{number}.mp3')
    if use_bundled and os.path.exists(static_path):
        return AudioSegment.from_mp3(static_path), None

    from musicround.helpers.utils import generate_tts_mp3, get_user_mp3_directory

    cache_dir = os.path.join(
        current_app.config.get('ROUND_MP3_DIR', app_data_path('rounds')), 'number_audio'
    )
    text = f'Number {number}.'
    username = getattr(current_user, 'username', None) or 'system'
    tried = []
    for service in services if services is not None else _number_audio_tts_services():
        options = _number_audio_tts_options(service)
        voice_key = re.sub(r'[^A-Za-z0-9]+', '-', options.get('voice') or 'default')
        # The cache name holds service and voice so voices never get mixed.
        cache_name = f'{number}_en_{service}_{voice_key}.mp3'
        cache_path = os.path.join(cache_dir, cache_name)
        cache_key = f'number_audio/{cache_name}'
        if restore_audio_file(cache_path, cache_key):
            return AudioSegment.from_mp3(cache_path), service
        mp3_type = f'number_{number}_en'
        try:
            ok = generate_tts_mp3(text, username, mp3_type, service=service, **options)
        except Exception as exc:  # pragma: no cover - defensive, helper logs itself
            current_app.logger.warning('Number audio TTS via %s failed: %s', service, exc)
            ok = None
        tried.append(service)
        if ok:
            generated_path = os.path.join(get_user_mp3_directory(username), f'{mp3_type}.mp3')
            os.makedirs(cache_dir, exist_ok=True)
            shutil.copyfile(generated_path, cache_path)
            persist_audio_file(cache_path, cache_key)
            return AudioSegment.from_mp3(cache_path), service
        current_app.logger.warning('Number audio TTS via %s failed for track %s', service, number)
    raise FileNotFoundError(
        f'No announcement audio for track {number}: text-to-speech failed '
        f'(tried: {", ".join(tried) or "no TTS service configured"})'
    )


def _deezer_preview_url(deezer_client, song):
    """Return a playable Deezer preview URL for ``song``.

    The stored Deezer track sometimes has no preview (regional or licensing
    gaps). In that case search Deezer for the same artist and title and use
    the first matching track that has a preview.
    """
    track = deezer_client.get_track(song.deezer_id) or {}
    preview_url = track.get('preview')
    if preview_url:
        return preview_url

    artist = (song.artist or '').strip()
    title = (song.title or '').strip()
    if not artist or not title:
        return None
    search_tracks = getattr(deezer_client, 'search_tracks', None)
    if search_tracks is None:
        return None
    candidates = search_tracks(f'artist:"{artist}" track:"{title}"', limit=10)
    candidates = candidates or search_tracks(f'{artist} {title}', limit=10)
    wanted_title = title.lower()
    for candidate in candidates or []:
        candidate_title = (candidate.get('title') or '').lower()
        if candidate.get('preview') and wanted_title in candidate_title:
            current_app.logger.info(
                'Using alternative Deezer track %s for %s (stored ID %s has no preview)',
                candidate.get('id'), title, song.deezer_id,
            )
            return candidate.get('preview')
    return None
_INVALID_XML_CHARACTERS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


ROUND_PREVIEW_DEFAULT_SOURCES = ('apple', 'deezer')


def _round_preview_sources():
    """Return the preview sources to try, in order (default: Apple, then Deezer)."""
    raw = current_app.config.get('ROUND_PREVIEW_SOURCES')
    if raw is None or str(raw).strip() == '':
        return list(ROUND_PREVIEW_DEFAULT_SOURCES)
    sources = [part.strip().lower() for part in str(raw).split(',')]
    sources = [source for source in sources if source in ROUND_PREVIEW_DEFAULT_SOURCES]
    return list(dict.fromkeys(sources)) or list(ROUND_PREVIEW_DEFAULT_SOURCES)


def _apple_preview_audio(song, temp_dir):
    """Download and decode the Apple preview for ``song``; None if unavailable.

    Apple previews are AAC at about 256 kbps and sound noticeably better than
    Deezer's 128 kbps MP3 previews. Any failure falls back to Deezer.
    """
    from musicround.helpers.apple_previews import find_apple_preview

    try:
        match = find_apple_preview(
            song.artist,
            song.title,
            duration_ms=getattr(song, 'duration_ms', None),
            country=current_app.config.get('APPLE_PREVIEW_COUNTRY', 'DE'),
        )
        if not match:
            current_app.logger.info('No Apple preview found for song %s (%s - %s)', song.id, song.artist, song.title)
            return None
        response = requests.get(match['previewUrl'], stream=True, timeout=30)
        response.raise_for_status()
        path = os.path.join(temp_dir, f'apple_{song.id}.m4a')
        with open(path, 'wb') as handle:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    handle.write(chunk)
        audio = AudioSegment.from_file(path)
        current_app.logger.info(
            'Using Apple preview for song %s: %s - %s (%s)',
            song.id,
            match.get('artistName'),
            match.get('trackName'),
            match.get('collectionName'),
        )
        return audio
    except Exception as exc:
        current_app.logger.warning('Apple preview failed for song %s, falling back: %s', song.id, exc)
        return None


def _round_xspf(round_obj, songs):
    """Build a UTF-8 XSPF file while retaining the round's song order."""
    playlist = ET.Element('playlist', {'version': '1', 'xmlns': 'http://xspf.org/ns/0/'})
    title = round_obj.name or f'Music round {round_obj.id}'
    ET.SubElement(playlist, 'title').text = _INVALID_XML_CHARACTERS.sub('', title)
    ET.SubElement(playlist, 'creator').text = 'Quizzical Beats'
    track_list = ET.SubElement(playlist, 'trackList')
    for song in songs:
        track = ET.SubElement(track_list, 'track')
        ET.SubElement(track, 'title').text = _INVALID_XML_CHARACTERS.sub('', song.title or '')
        ET.SubElement(track, 'creator').text = _INVALID_XML_CHARACTERS.sub('', song.artist or '')
    return ET.tostring(playlist, encoding='utf-8', xml_declaration=True)


def _level_song_preview(audio, *, target_dbfs=-16.0, peak_dbfs=-1.0, max_boost_db=12.0):
    """Level a song preview by RMS loudness while enforcing a peak ceiling."""
    if not audio or not math.isfinite(audio.dBFS) or not math.isfinite(audio.max_dBFS):
        return audio

    peak_dbfs = min(float(peak_dbfs), 0.0)
    target_dbfs = min(float(target_dbfs), peak_dbfs)
    max_boost_db = max(float(max_boost_db), 0.0)
    target_gain = target_dbfs - audio.dBFS
    peak_limited_gain = peak_dbfs - audio.max_dBFS
    gain_db = min(target_gain, peak_limited_gain, max_boost_db)
    return audio.apply_gain(gain_db)


def _level_song_preview_for_round(audio):
    """Apply the configured music-round preview level settings."""
    return _level_song_preview(
        audio,
        target_dbfs=current_app.config.get('ROUND_PREVIEW_TARGET_DBFS', -16.0),
        peak_dbfs=current_app.config.get('ROUND_PREVIEW_PEAK_DBFS', -1.0),
        max_boost_db=current_app.config.get('ROUND_PREVIEW_MAX_BOOST_DB', 12.0),
    )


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


def _scheduled_datetime_value(raw_value):
    """Return a timezone-aware ISO value from the browser scheduling form."""
    value = (raw_value or '').strip()
    if not value:
        return ''
    normalized = f"{value[:-1]}+00:00" if value.endswith('Z') else value
    scheduled = datetime.fromisoformat(normalized)
    if scheduled.tzinfo:
        return scheduled.isoformat()
    timezone_name = current_app.config.get('APP_TIMEZONE', 'Europe/Berlin')
    try:
        local_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        local_timezone = ZoneInfo('UTC')
    return scheduled.replace(tzinfo=local_timezone).isoformat()


def _rounds_list_statuses(rounds):
    """Build compact readiness and schedule metadata for the rounds list."""
    round_ids = [round_.id for round_ in rounds]
    scheduled_by_round = {}
    latest_email_by_round = {}
    if round_ids:
        scheduled_exports = (
            RoundExport.query
            .filter(
                RoundExport.round_id.in_(round_ids),
                RoundExport.export_type == 'email',
                RoundExport.status == 'scheduled',
                RoundExport.scheduled_for.isnot(None),
            )
            .order_by(RoundExport.scheduled_for.asc(), RoundExport.id.asc())
            .all()
        )
        for export in scheduled_exports:
            scheduled_by_round.setdefault(export.round_id, export)
        latest_email_exports = (
            RoundExport.query
            .filter(
                RoundExport.round_id.in_(round_ids),
                RoundExport.export_type == 'email',
            )
            .order_by(RoundExport.timestamp.desc(), RoundExport.id.desc())
            .all()
        )
        for export in latest_email_exports:
            latest_email_by_round.setdefault(export.round_id, export)

    statuses = {}
    for round_ in rounds:
        stored_song_count = len(round_.song_id_list)
        resolved_song_count = len(round_.song_list)
        if stored_song_count != 8:
            readiness = {
                'label': f'Songs {stored_song_count}/8',
                'color': 'red',
                'hint': 'Rounds should contain exactly eight stored songs before delivery.',
                'stored_song_count': stored_song_count,
                'resolved_song_count': resolved_song_count,
            }
        elif resolved_song_count != stored_song_count:
            readiness = {
                'label': f'Resolves {resolved_song_count}/8',
                'color': 'red',
                'hint': 'One or more stored song IDs no longer resolve to songs.',
                'stored_song_count': stored_song_count,
                'resolved_song_count': resolved_song_count,
            }
        elif round_.mp3_generated and round_.pdf_generated:
            readiness = {
                'label': 'Assets ready',
                'color': 'green',
                'hint': 'MP3 and PDF have been generated.',
                'stored_song_count': stored_song_count,
                'resolved_song_count': resolved_song_count,
            }
        elif round_.mp3_generated or round_.pdf_generated:
            readiness = {
                'label': 'Partial assets',
                'color': 'yellow',
                'hint': 'Only one of MP3 or PDF has been generated.',
                'stored_song_count': stored_song_count,
                'resolved_song_count': resolved_song_count,
            }
        else:
            readiness = {
                'label': 'Needs assets',
                'color': 'gray',
                'hint': 'Generate MP3 and PDF before delivery.',
                'stored_song_count': stored_song_count,
                'resolved_song_count': resolved_song_count,
            }

        scheduled_export = scheduled_by_round.get(round_.id)
        if scheduled_export:
            schedule = {
                'label': 'Scheduled',
                'color': 'blue',
                'scheduled_for': scheduled_export.scheduled_for,
                'destination': scheduled_export.destination,
            }
        else:
            latest_email_export = latest_email_by_round.get(round_.id)
            if latest_email_export and latest_email_export.status == 'success':
                schedule = {
                    'label': 'Email sent',
                    'color': 'green',
                    'scheduled_for': latest_email_export.processed_at or latest_email_export.timestamp,
                    'destination': latest_email_export.destination,
                }
            elif latest_email_export and latest_email_export.status == 'failed':
                schedule = {
                    'label': 'Email failed',
                    'color': 'red',
                    'scheduled_for': latest_email_export.processed_at or latest_email_export.timestamp,
                    'destination': latest_email_export.destination,
                }
            elif latest_email_export and latest_email_export.status in {'processing', 'pending'}:
                schedule = {
                    'label': latest_email_export.status.capitalize(),
                    'color': 'yellow',
                    'scheduled_for': latest_email_export.processed_at or latest_email_export.timestamp,
                    'destination': latest_email_export.destination,
                }
            else:
                schedule = {
                    'label': 'Not scheduled',
                    'color': 'gray',
                    'scheduled_for': None,
                    'destination': None,
                }

        statuses[round_.id] = {'readiness': readiness, 'schedule': schedule}
    return statuses


def _visible_rounds_query():
    """Return rounds visible to the current authenticated user."""
    query = Round.query
    if current_user.is_admin:
        return query
    return query.filter(
        or_(
            Round.user_id == current_user.id,
            Round.user_id.is_(None),
            Round.visibility == 'public',
            Round.shares.any(RoundShare.user_id == current_user.id),
        )
    )


def _can_view_round(round_obj):
    if current_user.is_admin:
        return True
    if round_obj.user_id is None:
        return True
    if round_obj.user_id == current_user.id:
        return True
    if round_obj.visibility == 'public':
        return True
    return round_obj.shares.filter_by(user_id=current_user.id).first() is not None


def _can_operate_owned_round(round_obj):
    """Return whether the user may edit/delete/review a round as its owner.

    Ownerless legacy rounds stay visible, commentable and exportable for every
    signed-in user, but only administrators may edit, review or delete them.
    """
    if current_user.is_admin:
        return True
    if round_obj.user_id is None:
        return False
    return round_obj.user_id == current_user.id


def _current_user_round_share(round_obj):
    if not current_user.is_authenticated:
        return None
    return round_obj.shares.filter_by(user_id=current_user.id).first()


def _can_edit_round(round_obj):
    if _can_operate_owned_round(round_obj):
        return True
    share = _current_user_round_share(round_obj)
    return bool(share and share.role in ROUND_SHARE_EDIT_ROLES)


def _can_comment_round(round_obj):
    if _can_operate_owned_round(round_obj) or round_obj.user_id is None:
        return True
    share = _current_user_round_share(round_obj)
    return bool(share and share.role in ROUND_SHARE_COMMENT_ROLES)


def _can_produce_round(round_obj):
    if _can_operate_owned_round(round_obj) or round_obj.user_id is None:
        return True
    share = _current_user_round_share(round_obj)
    return bool(share and share.role in ROUND_SHARE_PRODUCE_ROLES)


def _can_delete_round(round_obj):
    return _can_operate_owned_round(round_obj)


def _can_manage_round_shares(round_obj):
    if current_user.is_admin:
        return True
    if round_obj.user_id and round_obj.user_id == current_user.id:
        return True
    share = _current_user_round_share(round_obj)
    return bool(share and share.role in ROUND_SHARE_MANAGE_ROLES)


def _get_visible_round_or_404(round_id):
    round_obj = Round.query.get_or_404(round_id)
    if not _can_view_round(round_obj):
        abort(404)
    return round_obj


def _get_editable_round_or_404(round_id):
    round_obj = _get_visible_round_or_404(round_id)
    if not _can_edit_round(round_obj):
        abort(403)
    return round_obj


def _abort_production_forbidden():
    response = jsonify({
        'success': False,
        'error': 'You do not have permission to produce assets for this round.',
    })
    response.status_code = 403
    abort(response)


def _get_producible_round_or_404(round_id):
    round_obj = _get_visible_round_or_404(round_id)
    if not _can_produce_round(round_obj):
        _abort_production_forbidden()
    return round_obj


def _get_deletable_round_or_404(round_id):
    round_obj = _get_visible_round_or_404(round_id)
    if not _can_delete_round(round_obj):
        abort(403)
    return round_obj


@rounds_bp.route('/public/<public_token>')
def public_round(public_token):
    """Render a token-based read-only public round view."""
    try:
        result = automation.get_public_round(public_token)
    except AutomationError:
        abort(404)
    return render_template('public_round.html', round=result['round'])


def _storage_failure_response(round_id, storage_health, status_code=503):
    """Return a consistent storage-health failure for route actions."""
    hint = '; '.join(storage_health.get('hints') or [])
    error_msg = "Round artifact storage is not ready."
    if hint:
        error_msg = f"{error_msg} {hint}"
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({
            'success': False,
            'error': error_msg,
            'hint': hint,
            'storage': storage_health,
        }), status_code
    flash(error_msg, 'error')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


def _automation_error_response(error, status_code=400):
    details = getattr(error, 'details', None)
    payload = {'success': False, 'error': str(error)}
    if details:
        payload['details'] = details
    return jsonify(payload), status_code


def _bool_form_value(name, default=False):
    raw_value = request.form.get(name, request.args.get(name))
    if raw_value is None:
        return default
    return str(raw_value).lower() in {'1', 'true', 'yes', 'on'}


def _round_generation_failure_response(round_id, log_message, user_message, status_code=500):
    """Return safe render-generation errors while preserving details in logs."""
    current_app.logger.error(log_message)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': False, 'error': user_message}), status_code
    flash(user_message, 'error')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


def _session_quality_report(report):
    """Keep repair feedback small enough for Flask's cookie-backed session."""
    markdown = (report or {}).get('markdown') or ''
    if len(markdown) <= ROUND_QUALITY_SESSION_REPORT_MAX_CHARS:
        return markdown
    suffix = "\n\n[Report truncated; rerun Inspect Round for full details.]"
    body_max = max(0, ROUND_QUALITY_SESSION_REPORT_MAX_CHARS - len(suffix))
    return (
        markdown[:body_max].rstrip()
        + suffix
    )


def _round_quality_failure_response(round_id, quality, recipient=None, subject=None, body_text=None):
    """Persist and return repairable package-gate failures before email delivery."""
    report = quality.get('report') or {}
    error_msg = report.get('headline') or 'Round quality gate failed. Repair the round before sending.'
    round_obj = db.session.get(Round, round_id)
    if round_obj:
        round_obj.review_status = 'blocked'
        round_obj.review_notes = error_msg
        round_obj.approved_at = None
        round_obj.approved_by_id = None
        round_obj.updated_at = datetime.utcnow()
    db.session.add(
        RoundExport(
            round_id=round_id,
            user_id=current_user.id,
            export_type='email',
            destination=recipient,
            include_mp3s=True,
            status='failed',
            subject=subject,
            body_text=body_text,
            error_message=error_msg,
            processed_at=datetime.utcnow(),
        )
    )
    db.session.commit()
    round_notifications.send_round_blocked_notification(
        user=current_user,
        round_id=round_id,
        quality=quality,
    )
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({
            'success': False,
            'error': error_msg,
            'status': quality.get('status'),
            'hints': quality.get('hints', []),
            'quality': quality,
            'report': report,
        }), 422
    flash(error_msg, 'error')
    session['round_quality_report'] = _session_quality_report(report)
    return redirect(url_for('rounds.round_detail', round_id=round_id))


def _selected_track_hint_audio(round_id):
    """Load selected per-track hint audio keyed by one-based song position."""
    hints = {}
    scripts = (
        RoundAudioScript.query.filter_by(
            round_id=round_id,
            script_type='track_hint',
            selected=True,
        )
        .filter(RoundAudioScript.generated_mp3_path.isnot(None))
        .order_by(RoundAudioScript.cue_position.asc(), RoundAudioScript.id.asc())
        .all()
    )
    for script in scripts:
        if not script.cue_position:
            continue
        path = restore_data_audio(script.generated_mp3_path) or app_data_path(
            script.generated_mp3_path
        )
        try:
            hints[script.cue_position] = AudioSegment.from_mp3(path)
        except Exception as exc:
            current_app.logger.warning(
                "Skipping track hint audio for round %s position %s: %s",
                round_id,
                script.cue_position,
                exc,
            )
    return hints

@rounds_bp.route('/')
@login_required
def rounds_list():
    """Display a paginated list of rounds."""
    page = _int_arg('page', default=1, minimum=1)
    per_page = _int_arg('per_page', default=25, minimum=1, maximum=100)
    search = (request.args.get('q') or '').strip()[:100]
    query = _visible_rounds_query()
    if search:
        query = query.filter(_rounds_search_clause(search))
    query = query.order_by(Round.created_at.desc(), Round.id.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    rounds = pagination.items
    query_args = {'per_page': per_page}
    if search:
        query_args['q'] = search
    return render_template(
        'rounds.html',
        rounds=rounds,
        pagination=pagination,
        query_args=query_args,
        filters={'per_page': per_page, 'q': search},
        round_statuses=_rounds_list_statuses(rounds),
    )


def _rounds_search_clause(search):
    """Match a search box value against round name, theme and number."""
    escaped = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    pattern = f'%{escaped}%'
    clauses = [
        Round.name.ilike(pattern, escape='\\'),
        Round.round_criteria_used.ilike(pattern, escape='\\'),
    ]
    number = search.lstrip('#')
    if number.isdigit() and len(number) < 10:
        clauses.append(Round.id == int(number))
    return or_(*clauses)


@rounds_bp.route('/<int:round_id>/duplicate', methods=['POST'])
@login_required
def duplicate_round(round_id):
    """Copy a visible round into a new private round of the current user.

    Only the song list and theme are copied; files, sharing, schedules and
    the public link stay with the original.
    """
    source = _get_visible_round_or_404(round_id)
    base_name = source.name or f'Round #{source.id}'
    copy = Round(
        name=f'Copy of {base_name}'[:200],
        user_id=current_user.id,
        visibility='private',
        round_type=source.round_type,
        round_criteria_used=source.round_criteria_used,
        songs=source.songs,
        genre=source.genre,
        decade=source.decade,
        tag=source.tag,
        created_at=datetime.utcnow(),
    )
    db.session.add(copy)
    db.session.commit()
    current_app.logger.info(
        "User %s duplicated round %s as %s", current_user.id, source.id, copy.id
    )
    flash(f'Round copied as "{copy.name}". Change the songs, then create the MP3.', 'success')
    return redirect(url_for('rounds.round_detail', round_id=copy.id))


@rounds_bp.route('/calendar')
@login_required
def rounds_calendar():
    """Show planned quiz dates and scheduled email exports as a lightweight calendar."""
    visible_round_ids = _visible_rounds_query().with_entities(Round.id)
    planned_query = PlannedQuizRound.query
    if not current_user.is_admin:
        planned_query = planned_query.filter(
            or_(
                PlannedQuizRound.quizmaster_id == current_user.id,
                PlannedQuizRound.quizmaster_id.is_(None),
                PlannedQuizRound.round_id.in_(visible_round_ids),
            )
        )
    planned_rounds = (
        planned_query
        .order_by(PlannedQuizRound.quiz_date.asc(), PlannedQuizRound.id.asc())
        .limit(100)
        .all()
    )
    planned_deliverables = {
        plan.id: automation.planned_quiz_deliverable_status(plan)
        for plan in planned_rounds
    }
    exports = (
        RoundExport.query.filter(
            RoundExport.round_id.in_(visible_round_ids),
            RoundExport.export_type == 'email',
            RoundExport.scheduled_for.isnot(None),
        )
        .order_by(RoundExport.scheduled_for.asc(), RoundExport.id.asc())
        .limit(100)
        .all()
    )
    return render_template(
        'round_calendar.html',
        exports=exports,
        planned_rounds=planned_rounds,
        planned_deliverables=planned_deliverables,
    )


@rounds_bp.route('/analytics')
@login_required
def rounds_analytics():
    """Show catalog and music-round fatigue signals for planning."""
    months = _int_arg('months', default=6, minimum=1, maximum=36)
    limit = _int_arg('limit', default=20, minimum=1, maximum=100)
    repeat_threshold = _int_arg('repeat_threshold', default=3, minimum=1, maximum=50)
    try:
        summary = automation.round_analytics_summary(
            months=months,
            limit=limit,
            repeat_threshold=repeat_threshold,
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
        summary = None
    return render_template(
        'round_analytics.html',
        summary=summary,
        filters={'months': months, 'limit': limit, 'repeat_threshold': repeat_threshold},
    )


@rounds_bp.route('/planning')
@login_required
def round_planning():
    """Render an agent-readable planning brief for the current quizmaster."""
    months = _int_arg('months', default=3, minimum=1, maximum=24)
    desired_song_count = _int_arg('desired_song_count', default=8, minimum=1, maximum=25)
    theme = request.args.get('theme') or None
    quiz_date = request.args.get('quiz_date') or None
    brief = None
    if theme or quiz_date:
        try:
            brief = automation.round_planning_brief(
                user_id=current_user.id,
                quiz_date=quiz_date,
                theme=theme,
                desired_song_count=desired_song_count,
                months=months,
            )
        except AutomationError as exc:
            flash(str(exc), 'error')
    return render_template(
        'round_planning.html',
        brief=brief,
        filters={
            'theme': theme or '',
            'quiz_date': quiz_date or '',
            'months': months,
            'desired_song_count': desired_song_count,
        },
    )


@rounds_bp.route('/<int:round_id>')
@login_required
def round_detail(round_id):
    """Display details of a specific round"""
    rnd = _get_visible_round_or_404(round_id)
    
    if rnd:
        ordered_songs = rnd.song_list
        
        email_error = session.pop('email_error', None)  # Retrieve and remove the error message from the session
        round_quality_report = session.pop('round_quality_report', None)
        
        # For oauth.spotify, we need to ensure we have a valid token if needed for this view
        user_info = None
        try:
            if current_user.is_authenticated and current_user.spotify_token:
                # Use oauth.spotify to get user info
                # Ensure the token is fresh or handle potential MissingTokenError
                user_info_response = oauth.spotify.get('https://api.spotify.com/v1/me')
                user_info_response.raise_for_status()  # Raise an exception for bad status codes
                user_info = user_info_response.json()
        except Exception as e:  # Catch a broader range of exceptions, including MissingTokenError
            current_app.logger.warning(f"Could not get Spotify user info using Authlib: {str(e)}")
        
        audio_scripts = (
            RoundAudioScript.query.filter_by(round_id=rnd.id)
            .order_by(RoundAudioScript.created_at.desc(), RoundAudioScript.id.desc())
            .limit(25)
            .all()
        )
        scheduled_exports = (
            RoundExport.query.filter_by(round_id=rnd.id, export_type='email')
            .order_by(RoundExport.timestamp.desc(), RoundExport.id.desc())
            .limit(10)
            .all()
        )
        round_shares = (
            RoundShare.query.filter_by(round_id=rnd.id)
            .join(RoundShare.user)
            .options(contains_eager(RoundShare.user))
            .order_by(User.username.asc(), RoundShare.id.asc())
            .all()
        )

        can_manage_shares = _can_manage_round_shares(rnd)
        automation.record_round_presence(rnd.id, current_user.id, source='browser')
        round_presence = automation.list_round_presence(
            rnd.id,
            requester_user_id=current_user.id,
        )["presence"]
        round_access_events = []
        if can_manage_shares:
            round_access_events = (
                RoundAccessEvent.query.filter_by(round_id=rnd.id)
                .filter(RoundAccessEvent.action != automation.ROUND_PRESENCE_ACTION)
                .options(
                    joinedload(RoundAccessEvent.actor),
                    joinedload(RoundAccessEvent.target_user),
                )
                .order_by(RoundAccessEvent.created_at.desc(), RoundAccessEvent.id.desc())
                .limit(10)
                .all()
            )
        round_comments = automation.list_round_comments(
            rnd.id,
            requester_user_id=current_user.id,
        )["comments"]

        playlist_controls = []
        playlist_notice = None
        if _can_produce_round(rnd):
            deezer_account = get_current_user_deezer_account()
            playlist_controls = round_playlists.playlist_controls(rnd.id, current_user.id, {
                'spotify': (current_user.spotify_id if current_user.spotify_token
                            or current_user.spotify_refresh_token else None),
                'deezer': deezer_account[0] if deezer_account else None,
            })
            notice = session.get('round_playlist_notice', {})
            if (notice.get('round_id'), notice.get('user_id')) == (rnd.id, current_user.id):
                playlist_notice = round_playlists.describe_omissions(
                    session.pop('round_playlist_notice'), ordered_songs
                )

        return render_template(
            'round_detail.html',
            round=rnd,
            songs=ordered_songs,
            public_playlist=round_playlists.public_playlist_status(rnd),
            can_manage_public_playlist=(rnd.user_id == current_user.id or current_user.is_admin),
            playlist_controls=playlist_controls,
            playlist_notice=playlist_notice,
            user_info=user_info,
            email_error=email_error,
            round_quality_report=round_quality_report,
            audio_scripts=audio_scripts,
            scheduled_exports=scheduled_exports,
            round_shares=round_shares,
            can_manage_shares=can_manage_shares,
            can_comment=_can_comment_round(rnd),
            round_access_events=round_access_events,
            round_comments=round_comments,
            round_presence=round_presence,
            public_rounds_enabled=SystemSetting.get('enable_public_rounds', 'false') == 'true',
        )
    else:
        return 'Round not found'


@rounds_bp.post('/<int:round_id>/playlists/<provider>')
@login_required
def export_streaming_playlist(round_id, provider):
    """Export to the signed-in quizmaster's own streaming account."""
    if provider not in round_playlists.PROVIDERS:
        abort(404)
    rnd = _get_producible_round_or_404(round_id)
    try:
        if provider == 'spotify':
            account_id = current_user.spotify_id
            token = get_current_user_spotify_token() if account_id else None
        else:
            account_id, token = get_current_user_deezer_account() or (None, None)
        if not token:
            label = round_playlists.PROVIDERS[provider]
            notice = dict(message=f'Connect your {label} account to export this round.',
                          level='warning', reconnect=True)
        else:
            notice = round_playlists.export_round_playlist(
                rnd, current_user.id, provider, account_id, token,
                allow_partial=request.form.get('allow_partial') == '1',
                checked_library=request.form.get('checked_library') == '1',
            )
    except PlaylistProviderError as exc:
        notice = dict(message=str(exc), level='warning', reconnect=exc.reconnect)
    except round_playlists.PlaylistBusy as exc:
        notice = dict(message=str(exc), level='warning')
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.error('Playlist export storage unavailable for round %s', round_id)
        notice = dict(message='Could not save the playlist status. Reopen this round to retry.',
                      level='warning')
    session['round_playlist_notice'] = dict(notice, round_id=round_id,
                                            user_id=current_user.id, provider=provider)
    return redirect(url_for('rounds.round_detail', round_id=round_id,
                            _anchor='streaming-playlists'), code=303)


@rounds_bp.get('/<int:round_id>/quizarium.json')
@login_required
def download_quizarium_round(round_id):
    """Export the saved running order and answer key for a Quizarium producer."""
    rnd = _get_producible_round_or_404(round_id)
    songs = rnd.song_list
    if not songs or len(songs) != len(rnd.song_id_list):
        return jsonify(error='An export needs a complete saved song list.'), 409
    title = rnd.name or f'Music round {rnd.id}'
    prefix = f'qb-{rnd.id}'
    questions = []
    for position, song in enumerate(songs, start=1):
        for field, prompt, german in (
            ('artist', 'Who is the artist?', 'Von wem ist die Aufnahme?'),
            ('title', 'What is the song title?', 'Wie heißt das Lied?'),
        ):
            questions.append({
                'id': f'{prefix}-{position}-{field}', 'type': 'text', 'points': 1,
                'questionText': f'Track {position}: {prompt}',
                'questionDe': f'Titel {position}: {german}',
                'correctAnswer': getattr(song, field),
                'hostNote': f'{position}. {song.artist} — {song.title}',
            })
    pack = {
        'format': 'quizarium', 'version': 1, 'questions': questions,
        'rounds': [{'id': prefix, 'title': title, 'questionIds': [q['id'] for q in questions]}],
        'quizzes': [{'id': f'{prefix}-quiz', 'title': title, 'roundIds': [prefix]}],
    }
    response = jsonify(pack)
    response.headers.set('Content-Disposition', 'attachment', filename=f'{prefix}-quizarium.json')
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@rounds_bp.get('/<int:round_id>/playlists/deezer-file')
@login_required
def download_deezer_playlist_file(round_id):
    """Download a producer-only XSPF fallback for Deezer import."""
    rnd = _get_producible_round_or_404(round_id)
    song_ids = rnd.song_id_list
    songs = rnd.song_list
    if not songs:
        flash('This round has no saved songs to export.', 'warning')
        return redirect(url_for('rounds.round_detail', round_id=round_id,
                                _anchor='streaming-playlists'), code=303)
    missing_count = len(song_ids) - len(songs)
    if missing_count:
        flash(
            f'{missing_count} saved song could not be included because it is missing from the catalog.'
            if missing_count == 1 else
            f'{missing_count} saved songs could not be included because they are missing from the catalog.',
            'warning',
        )
    filename = secure_filename(rnd.name or f'music-round-{rnd.id}') or f'music-round-{rnd.id}'
    response = send_file(
        io.BytesIO(_round_xspf(rnd, songs)),
        mimetype='application/xspf+xml',
        as_attachment=True,
        download_name=f'{filename}.xspf',
        max_age=0,
    )
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@rounds_bp.route('/<int:round_id>/bundle-review')
@login_required
def round_bundle_review(round_id):
    """Review generated round assets before scheduling or sending."""
    rnd = _get_visible_round_or_404(round_id)
    round_quality_report = session.pop('round_quality_report', None)
    mp3_file_path = round_mp3_path(round_id)
    pdf_file_path = round_pdf_path(round_id)
    audio_scripts = (
        RoundAudioScript.query.filter_by(round_id=rnd.id)
        .order_by(RoundAudioScript.created_at.desc(), RoundAudioScript.id.desc())
        .limit(25)
        .all()
    )
    scheduled_exports = (
        RoundExport.query.filter_by(round_id=rnd.id, export_type='email')
        .order_by(RoundExport.timestamp.desc(), RoundExport.id.desc())
        .limit(10)
        .all()
    )
    quality = None
    quality_error = None
    try:
        quality = automation.round_repair_report(round_id=round_id, user_id=current_user.id)
    except AutomationError as exc:
        quality_error = str(exc)
    except Exception as exc:
        current_app.logger.error(
            "Bundle review quality check failed for round %s: %s",
            round_id,
            exc,
            exc_info=True,
        )
        quality_error = "Quality check could not run. Please try again later."

    return render_template(
        'round_bundle_review.html',
        round=rnd,
        songs=rnd.song_list,
        mp3_exists=os.path.exists(mp3_file_path),
        pdf_exists=os.path.exists(pdf_file_path),
        quality=quality,
        quality_error=quality_error,
        round_quality_report=round_quality_report,
        audio_scripts=audio_scripts,
        scheduled_exports=scheduled_exports,
        default_email_body=DEFAULT_ROUND_EMAIL_BODY,
        can_produce=_can_produce_round(rnd),
        schedule_timezone=current_app.config.get('APP_TIMEZONE', 'Europe/Berlin'),
    )


@rounds_bp.route('/<int:round_id>/update-name', methods=['POST'])
@login_required
def update_round_name(round_id):
    """Update the name of a round"""
    rnd = _get_editable_round_or_404(round_id)
    round_name = request.form.get('round_name', '').strip()
    previous_name = rnd.name
    next_name = round_name if round_name else None

    rnd.name = next_name
    if previous_name != next_name:
        db.session.add(RoundAccessEvent(
            round_id=rnd.id,
            actor_user_id=current_user.id,
            action='round_name_updated',
            details=json.dumps({
                'previous_name': previous_name,
                'new_name': next_name,
            }, sort_keys=True),
        ))
    db.session.commit()
    
    flash('Round name updated successfully', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))

@rounds_bp.route('/<int:round_id>/update-songs', methods=['POST'])
@login_required
def update_round_songs(round_id):
    """Update the songs in a round (order, additions, removals)"""
    rnd = _get_editable_round_or_404(round_id)
    song_order = request.form.get('song_order', '')
    
    if song_order:
        # Only reset the flags if the song order has actually changed
        if rnd.songs != song_order:
            previous_song_ids = rnd.song_id_list
            rnd.songs = song_order
            # Reset the MP3 and PDF generated flags when the song order changes
            rnd.reset_generated_status()
            db.session.add(RoundAccessEvent(
                round_id=rnd.id,
                actor_user_id=current_user.id,
                action='round_songs_updated',
                details=json.dumps({
                    'previous_song_ids': previous_song_ids,
                    'new_song_ids': rnd.song_id_list,
                    'previous_count': len(previous_song_ids),
                    'new_count': len(rnd.song_id_list),
                }, sort_keys=True),
            ))
            db.session.commit()
            flash('Round songs updated successfully', 'success')
        else:
            flash('No changes to save', 'info')
    else:
        flash('No song order provided', 'error')
        
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.post('/<int:round_id>/public-playlist')
@login_required
def update_public_playlist(round_id):
    """Set the round playlist's neutral title / publish date, then sync it to Spotify now."""
    rnd = _get_producible_round_or_404(round_id)
    if rnd.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    action = request.form.get('action', 'save')
    if action == 'publish_now':
        rnd.playlist_public_after = datetime.utcnow()
    elif action == 'save':
        title = (request.form.get('playlist_title') or '').strip()[:100]
        rnd.playlist_title = title or None
        raw_date = (request.form.get('playlist_public_after') or '').strip()
        if raw_date:
            try:
                rnd.playlist_public_after = datetime.strptime(raw_date, '%Y-%m-%d')
            except ValueError:
                flash('Use a date like 2026-12-17 for the publish date.', 'warning')
                return redirect(url_for('rounds.round_detail', round_id=round_id,
                                        _anchor='streaming-playlists'), code=303)
        else:
            rnd.playlist_public_after = None
    elif action != 'sync':
        abort(400)
    db.session.commit()

    if rnd.user_id == current_user.id and current_user.spotify_id:
        token = get_current_user_spotify_token()
        if not token:
            notice = dict(message='Connect your Spotify account to create the round playlist.',
                          level='warning', reconnect=True)
        else:
            try:
                notice = round_playlists.export_round_playlist(
                    rnd, current_user.id, 'spotify', current_user.spotify_id, token,
                    allow_partial=True,
                    checked_library=request.form.get('checked_library') == '1',
                )
            except PlaylistProviderError as exc:
                notice = dict(message=str(exc), level='warning', reconnect=exc.reconnect)
            except round_playlists.PlaylistBusy as exc:
                notice = dict(message=str(exc), level='warning')
            except SQLAlchemyError:
                db.session.rollback()
                notice = dict(message='Could not save the playlist status. Reopen this round to retry.',
                              level='warning')
        session['round_playlist_notice'] = dict(notice, round_id=round_id,
                                                user_id=current_user.id, provider='spotify')
    else:
        flash('Saved. The owner\'s Spotify playlist updates within a few minutes.', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id,
                            _anchor='streaming-playlists'), code=303)


@rounds_bp.route('/<int:round_id>/comments', methods=['POST'])
@login_required
def add_round_comment(round_id):
    """Add a collaborator comment to a round."""
    rnd = _get_visible_round_or_404(round_id)
    if not _can_comment_round(rnd):
        abort(403)
    comment = (request.form.get('comment') or '').strip()
    try:
        automation.add_round_comment(
            round_id,
            comment,
            actor_user_id=current_user.id,
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash('Round comment added.', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/schedule-email', methods=['POST'])
@login_required
def schedule_round_email(round_id):
    """Schedule a generated round bundle for later email delivery."""
    rnd = _get_producible_round_or_404(round_id)
    scheduled_for_raw = (request.form.get('scheduled_for') or '').strip()
    scheduled_for = ''
    if scheduled_for_raw:
        try:
            scheduled_for = _scheduled_datetime_value(scheduled_for_raw)
        except ValueError:
            flash('Enter a valid delivery date and time before scheduling the round email.', 'error')
            return redirect(url_for('rounds.round_bundle_review', round_id=round_id))
    if not scheduled_for:
        flash('Choose a delivery date and time before scheduling the round email.', 'error')
        return redirect(url_for('rounds.round_bundle_review', round_id=round_id))

    recipient = (request.form.get('recipient') or '').strip() or current_user.email
    subject = (request.form.get('subject') or '').strip() or (rnd.name or f'Pub Quiz Round #{round_id}')
    body_text = (request.form.get('body_text') or '').strip() or DEFAULT_ROUND_EMAIL_BODY
    try:
        result = automation.schedule_round_email(
            round_id=round_id,
            scheduled_for=scheduled_for,
            recipient=recipient,
            user_id=current_user.id,
            subject=subject,
            body_text=body_text,
            replace_existing=True,
        )
    except AutomationError as exc:
        details = exc.details if isinstance(exc.details, dict) else {}
        report = details.get('report') if isinstance(details.get('report'), dict) else {}
        if report:
            session['round_quality_report'] = _session_quality_report(report)
        flash(str(exc), 'error')
        return redirect(url_for('rounds.round_bundle_review', round_id=round_id))

    export = result.get('export', {})
    scheduled_label = export.get('scheduled_for') or scheduled_for
    flash(f'Round email scheduled for {scheduled_label}.', 'success')
    return redirect(url_for('rounds.round_bundle_review', round_id=round_id))


@rounds_bp.route('/<int:round_id>/scheduled-emails/<int:export_id>/cancel', methods=['POST'])
@login_required
def cancel_scheduled_round_email(round_id, export_id):
    """Cancel one pending scheduled email for this round."""
    _get_producible_round_or_404(round_id)
    export = RoundExport.query.get_or_404(export_id)
    if export.round_id != round_id:
        abort(404)
    try:
        automation.cancel_scheduled_round_email(
            export_id=export_id,
            user_id=None if current_user.is_admin else current_user.id,
            reason='Cancelled from bundle review.',
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('rounds.round_bundle_review', round_id=round_id))

    flash('Scheduled email cancelled.', 'success')
    return redirect(url_for('rounds.round_bundle_review', round_id=round_id))


@rounds_bp.route('/<int:round_id>/shares', methods=['POST'])
@login_required
def add_round_share(round_id):
    """Grant another quizmaster access to a round."""
    rnd = _get_visible_round_or_404(round_id)
    if not _can_manage_round_shares(rnd):
        abort(403)

    user_query = (request.form.get('user_query') or '').strip()
    role = (request.form.get('role') or 'viewer').strip().lower()
    if role not in ROUND_SHARE_VALID_ROLES:
        flash('Share role must be viewer, comment, editor, producer, or admin.', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))

    try:
        result = automation.invite_round_collaborator(
            round_id,
            user_query,
            role=role,
            actor_user_id=current_user.id,
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash(f"Round shared with {result['matched_user']['username']} as {role}.", 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/shares/<int:user_id>/delete', methods=['POST'])
@login_required
def delete_round_share(round_id, user_id):
    """Remove another quizmaster's access to a round."""
    rnd = _get_visible_round_or_404(round_id)
    if not _can_manage_round_shares(rnd):
        abort(403)

    try:
        automation.revoke_round_share(round_id, user_id, actor_user_id=current_user.id)
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash('Round share removed.', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/public-link', methods=['POST'])
@login_required
def update_public_round_link(round_id):
    """Enable or disable a token-based public read-only link."""
    rnd = _get_visible_round_or_404(round_id)
    if not _can_manage_round_shares(rnd):
        abort(403)

    action = (request.form.get('action') or 'enable').strip().lower()
    try:
        if action == 'disable':
            automation.disable_round_public_link(round_id, actor_user_id=current_user.id)
            flash('Public round link disabled.', 'success')
        elif action == 'enable':
            automation.enable_round_public_link(
                round_id,
                actor_user_id=current_user.id,
                expires_at=request.form.get('expires_at'),
            )
            flash('Public round link enabled.', 'success')
        else:
            flash('Unknown public link action.', 'error')
    except AutomationError as exc:
        flash(str(exc), 'error')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/quality', methods=['GET'])
@login_required
def round_quality(round_id):
    """Return package quality and repair guidance for a round."""
    _get_visible_round_or_404(round_id)
    invalid_parameters = []

    def parse_int_query_arg(name, default, minimum=None, maximum=None):
        raw_value = request.args.get(name)
        if raw_value in (None, ''):
            return default
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            invalid_parameters.append({'name': name, 'value': raw_value})
            return default
        if minimum is not None and value < minimum:
            invalid_parameters.append({'name': name, 'value': raw_value})
            return default
        if maximum is not None and value > maximum:
            invalid_parameters.append({'name': name, 'value': raw_value})
            return default
        return value

    def parse_float_query_arg(name, default, minimum=None):
        raw_value = request.args.get(name)
        if raw_value in (None, ''):
            return default
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            invalid_parameters.append({'name': name, 'value': raw_value})
            return default
        if minimum is not None and value < minimum:
            invalid_parameters.append({'name': name, 'value': raw_value})
            return default
        return value

    expected_song_count = parse_int_query_arg(
        'expected_song_count',
        default=8,
        minimum=1,
        maximum=25,
    )
    min_preview_seconds = parse_float_query_arg('min_preview_seconds', 20.0, minimum=0.0)
    max_preview_seconds = parse_float_query_arg('max_preview_seconds', 35.0, minimum=0.0)
    duration_tolerance_seconds = parse_float_query_arg(
        'duration_tolerance_seconds',
        automation.DEFAULT_MP3_DURATION_TOLERANCE_SECONDS,
        minimum=0.0,
    )
    if (
        request.args.get('min_preview_seconds') not in (None, '')
        and request.args.get('max_preview_seconds') not in (None, '')
        and min_preview_seconds > max_preview_seconds
    ):
        invalid_parameters.extend([
            {'name': 'min_preview_seconds', 'value': request.args.get('min_preview_seconds')},
            {'name': 'max_preview_seconds', 'value': request.args.get('max_preview_seconds')},
        ])
    if invalid_parameters:
        return _automation_error_response(
            AutomationError(
                'Quality parameter values must be numeric and within allowed ranges.',
                details={'invalid_parameters': invalid_parameters},
            ),
            400,
        )

    try:
        result = automation.round_repair_report(
            round_id=round_id,
            user_id=current_user.id,
            expected_song_count=expected_song_count,
            min_preview_seconds=min_preview_seconds,
            max_preview_seconds=max_preview_seconds,
            duration_tolerance_seconds=duration_tolerance_seconds,
        )
    except AutomationError as exc:
        return _automation_error_response(exc, 400)
    return jsonify({'success': True, **result})


@rounds_bp.route('/<int:round_id>/replacement-suggestions', methods=['GET'])
@login_required
def replacement_suggestions(round_id):
    """Return replacement candidates for one round position."""
    _get_visible_round_or_404(round_id)
    position = _int_arg('position', default=None, minimum=1, maximum=25)
    if position is None:
        return _automation_error_response(AutomationError('position is required.'), 400)
    try:
        result = automation.suggest_replacement_songs(
            round_id=round_id,
            position=position,
            limit=_int_arg('limit', default=8, minimum=1, maximum=25),
            query=request.args.get('query') or None,
            require_deezer_id=_bool_form_value('require_deezer_id', True),
            verify_previews=False,
        )
    except AutomationError as exc:
        return _automation_error_response(exc, 400)
    return jsonify({'success': True, **result})


@rounds_bp.route('/<int:round_id>/replace-song', methods=['POST'])
@login_required
def replace_round_song(round_id):
    """Replace one song in a round from a reviewed suggestion."""
    _get_editable_round_or_404(round_id)
    position = request.form.get('position')
    replacement_song_id = request.form.get('replacement_song_id')
    try:
        result = automation.replace_round_song(
            round_id=round_id,
            position=int(position),
            replacement_song_id=int(replacement_song_id),
            inspect_after=_bool_form_value('inspect_after', False),
            user_id=current_user.id,
        )
    except (TypeError, ValueError):
        return _automation_error_response(
            AutomationError('position and replacement_song_id are required integers.'),
            400,
        )
    except AutomationError as exc:
        return _automation_error_response(exc, 400)
    return jsonify({'success': True, **result})


@rounds_bp.route('/<int:round_id>/draft-audio-scripts', methods=['POST'])
@login_required
def draft_audio_scripts(round_id):
    """Draft and persist intro/replay/outro scripts for review."""
    _get_editable_round_or_404(round_id)
    try:
        automation.draft_round_audio_scripts(
            round_id=round_id,
            user_id=current_user.id,
            quiz_date=request.form.get('quiz_date') or None,
            theme=request.form.get('theme') or None,
            tone=request.form.get('tone') or 'warm, concise, lightly humorous',
            persist=True,
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash('Audio script drafts created', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/draft-track-hints', methods=['POST'])
@login_required
def draft_track_hints(round_id):
    """Draft and persist per-track hint scripts for review."""
    _get_editable_round_or_404(round_id)
    try:
        automation.draft_round_track_hints(
            round_id=round_id,
            user_id=current_user.id,
            tone=request.form.get('tone') or 'concise, playful, no title or artist spoilers',
            persist=True,
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash('Track hint drafts created', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/audio-scripts/<int:script_id>', methods=['POST'])
@login_required
def update_audio_script(round_id, script_id):
    """Review or edit one stored audio script."""
    _get_editable_round_or_404(round_id)
    script = RoundAudioScript.query.filter_by(id=script_id, round_id=round_id).first_or_404()
    try:
        automation.update_round_audio_script(
            script.id,
            text=request.form.get('text'),
            status=request.form.get('status') or None,
            selected=_bool_form_value('selected', False),
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash('Audio script updated', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))

@rounds_bp.route('/<int:round_id>/audio-scripts/new', methods=['POST'])
@login_required
def add_audio_script(round_id):
    """Store an own intro/replay/outro text for this round."""
    _get_editable_round_or_404(round_id)
    script_type = (request.form.get('script_type') or '').strip().lower()
    if script_type not in {'intro', 'replay', 'outro'}:
        flash('Choose intro, replay or outro', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    try:
        automation.save_round_audio_scripts(
            round_id,
            scripts={script_type: request.form.get('text') or ''},
            user_id=current_user.id,
            status='approved',
        )
    except AutomationError as exc:
        flash(str(exc), 'error')
    else:
        flash(f'{script_type.capitalize()} text saved. Generate the audio next.', 'success')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/<int:round_id>/audio-scripts/<int:script_id>/generate', methods=['POST'])
@login_required
def generate_audio_script(round_id, script_id):
    """Turn one intro/replay/outro script into round-specific audio."""
    _get_editable_round_or_404(round_id)
    script = RoundAudioScript.query.filter_by(id=script_id, round_id=round_id).first_or_404()
    if script.script_type not in {'intro', 'replay', 'outro'}:
        flash('Only intro, replay and outro scripts can be generated here', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    if script.status in {'draft', 'rejected', 'used'}:
        # Pressing "Generate audio" is the review step.
        script.status = 'approved'
        db.session.commit()
    services = _number_audio_tts_services()
    if not services:
        flash('No text-to-speech service is configured', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    errors = []
    for service in services:
        try:
            result = automation.generate_tts_from_script(
                script.id, service=service, **_number_audio_tts_options(service)
            )
        except AutomationError as exc:
            db.session.rollback()
            errors.append(f'{service}: {exc}')
            continue
        if result.get('generated', {}).get('reused'):
            flash(
                f'Round {script.script_type} reused from storage (same text and voice, '
                'no new text-to-speech).',
                'success',
            )
        else:
            flash(
                f'Round {script.script_type} generated and stored with the round. '
                f'Your global {script.script_type} is unchanged.',
                'success',
            )
        break
    else:
        flash('Audio generation failed (' + '; '.join(errors) + ')', 'error')
    return redirect(url_for('rounds.round_detail', round_id=round_id))


@rounds_bp.route('/round/<int:round_id>/mp3', methods=['POST'])
@login_required
def round_mp3(round_id):
    """Generates an MP3 file for a given round with intro, outro, and number announcements."""
    from musicround.helpers.utils import get_mp3_path
    
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        # For AJAX requests, keep the response consistent
        if not current_user.is_authenticated:
            return jsonify({'success': False, 'error': 'Authentication required'}), 401

    round = _get_producible_round_or_404(round_id)
    song_ids = round.song_id_list
    if not song_ids:
        error_msg = 'Round contains no songs. Please add songs before generating an MP3.'
        current_app.logger.warning(error_msg)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': error_msg}), 400
        flash(error_msg, 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))

    storage = check_round_artifact_storage(include_mp3=True, include_pdf=False)
    if not storage['ok']:
        return _storage_failure_response(round_id, storage)
    
    # Create a dict mapping song_id to Song object for all songs in the round
    songs_dict = {song.id: song for song in Song.query.filter(Song.id.in_(song_ids)).all()}
    
    # Preserve the exact ordering from the round.songs field
    songs = [songs_dict.get(song_id) for song_id in song_ids if songs_dict.get(song_id)]

    mp3_file_path = round_mp3_path(round_id)
    current_app.logger.info(f"Checking MP3 generation status for round {round_id}")
    force_regenerate = _bool_form_value('force', False)

    # Reuse the existing MP3 unless the caller explicitly requested regeneration.
    if not force_regenerate and round.mp3_generated and os.path.exists(mp3_file_path):
        current_app.logger.info(f"MP3 file already exists and is up to date at: {mp3_file_path}")
        download_url = url_for('rounds.download_mp3', round_id=round_id)
        
        # Check if this is an AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                'success': True, 
                'message': 'MP3 file already exists',
                'mp3_status': ROUND_MP3_STATUS_EXISTS,
                'download_url': download_url
            })
        else:
            # Traditional form submission, send file
            return send_file(mp3_file_path, as_attachment=True)

    if force_regenerate and round.mp3_generated:
        round.mp3_generated = False
        db.session.commit()

    # Load intro, outro, and replay audio segments - using user's custom ones if available
    try:
        # Use get_mp3_path helper to get the appropriate path for each MP3 type
        intro_path = get_mp3_path(current_user, 'intro', round_id=round_id)
        outro_path = get_mp3_path(current_user, 'outro', round_id=round_id)
        replay_path = get_mp3_path(current_user, 'replay', round_id=round_id)
        
        intro = _conform_round_audio(AudioSegment.from_mp3(intro_path))
        outro = _conform_round_audio(AudioSegment.from_mp3(outro_path))
        replay = _conform_round_audio(AudioSegment.from_mp3(replay_path))
        
        current_app.logger.info(f"Using MP3 files - Intro: {intro_path}, Outro: {outro_path}, Replay: {replay_path}")
    except Exception as e:
        return _round_generation_failure_response(
            round_id,
            f"Error loading intro/outro/replay audio: {e}",
            ROUND_MP3_BASE_AUDIO_ERROR,
        )

    # Create an empty audio segment
    combined_audio = AudioSegment.empty()
    combined_audio += intro

    # Create temporary directory for number announcements and song previews
    with tempfile.TemporaryDirectory() as temp_dir:
        # Store song audio segments for later replay
        song_segments = []
        number_segments = []
        hint_segments = _selected_track_hint_audio(round_id)

        # Use the bundled announcements only when they cover every track;
        # otherwise generate all of them so they share one voice.
        use_bundled = len(songs) <= _bundled_announcement_count()
        number_services = None

        # First pass - append each song's preview with number announcements
        for i, song in enumerate(songs):
            try:
                number_audio, used_service = _number_announcement_audio_with_service(
                    i + 1, use_bundled=use_bundled, services=number_services
                )
                if used_service:
                    number_services = [used_service]
                number_audio = _conform_round_audio(number_audio)
                number_segments.append(number_audio)
            except Exception as e:
                return _round_generation_failure_response(
                    round_id,
                    f"Error loading number audio {i+1}: {e}",
                    ROUND_MP3_NUMBER_AUDIO_ERROR,
                )

            sources = _round_preview_sources()
            apple_audio = _apple_preview_audio(song, temp_dir) if 'apple' in sources else None
            if apple_audio is not None:
                song_audio = _conform_round_audio(
                    _level_song_preview_for_round(_cap_song_clip(apple_audio))
                )
                song_segments.append(song_audio)
                combined_audio += number_audio
                if i + 1 in hint_segments:
                    combined_audio += _conform_round_audio(hint_segments[i + 1])
                combined_audio += song_audio
            elif song.deezer_id and 'deezer' in sources:
                try:
                    # Fetch fresh preview URL from Deezer API
                    deezer_client = current_app.config['deezer']
                    preview_url = _deezer_preview_url(deezer_client, song)
                    if not preview_url:
                        return _round_generation_failure_response(
                            round_id,
                            f"No preview available for {song.title} (Deezer ID: {song.deezer_id})",
                            ROUND_MP3_PREVIEW_MISSING_ERROR,
                            status_code=422,
                        )

                    # Download the song preview to a temporary file
                    response = requests.get(preview_url, stream=True)
                    response.raise_for_status()  # Raise an exception for bad status codes

                    temp_song_path = os.path.join(temp_dir, f'song_{song.id}.mp3')
                    with open(temp_song_path, 'wb') as temp_song_file:
                        for chunk in response.iter_content(chunk_size=8192):
                            temp_song_file.write(chunk)

                    source_audio = AudioSegment.from_mp3(temp_song_path)
                    song_audio = _conform_round_audio(
                        _level_song_preview_for_round(_cap_song_clip(source_audio))
                    )
                    current_app.logger.info(
                        "Leveled preview for song %s: %.2f dBFS / %.2f dB peak -> %.2f dBFS / %.2f dB peak",
                        song.id,
                        source_audio.dBFS,
                        source_audio.max_dBFS,
                        song_audio.dBFS,
                        song_audio.max_dBFS,
                    )
                    song_segments.append(song_audio)
                    
                    # Add to the combined audio for first playthrough
                    combined_audio += number_audio
                    if i + 1 in hint_segments:
                        combined_audio += _conform_round_audio(hint_segments[i + 1])
                    combined_audio += song_audio
                except requests.exceptions.RequestException as e:
                    return _round_generation_failure_response(
                        round_id,
                        f"Error downloading {song.title} (Deezer ID: {song.deezer_id}): {e}",
                        ROUND_MP3_PREVIEW_DOWNLOAD_ERROR,
                    )
                except Exception as e:
                    return _round_generation_failure_response(
                        round_id,
                        f"Error processing {song.title} (Deezer ID: {song.deezer_id}): {e}",
                        ROUND_MP3_PREVIEW_PROCESSING_ERROR,
                    )
            else:
                return _round_generation_failure_response(
                    round_id,
                    f"No preview source available for {song.title} (tried: {', '.join(sources)})",
                    ROUND_MP3_PREVIEW_MISSING_ERROR,
                    status_code=422,
                )

        # Add the replay announcement
        combined_audio += replay
        
        # Second pass - replay all songs
        for i, (song_audio, number_audio) in enumerate(zip(song_segments, number_segments)):
            if song_audio is not None:
                combined_audio += number_audio
                combined_audio += song_audio

        combined_audio += outro

        # Export the combined audio to an MP3 file
        try:
            _export_round_mp3(combined_audio, mp3_file_path)
            # The S3 backend uses this ephemeral path only for rendering. Persist
            # the generated asset through the backend before reporting success.
            with open(mp3_file_path, "rb") as mp3_file:
                master_bytes = mp3_file.read()
                round_artifact_store().write_bytes("mp3", round_id, master_bytes)
            # Smaller copies for mail delivery (192k/128k); a failure here must
            # not fail the round, the mail path rebuilds missing copies.
            try:
                mp3_variants.build_variants(round_id, master_bytes)
            except Exception:
                current_app.logger.warning("Could not build MP3 copies for round %s", round_id, exc_info=True)
            current_app.logger.info(f"MP3 file successfully generated at: {mp3_file_path}")
            
            # Update the round object to indicate MP3 has been generated and update timestamp
            round.mp3_generated = True
            round.last_generated_at = datetime.utcnow()
            db.session.commit()
            
            # Check if this is an AJAX request
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                download_url = url_for('rounds.download_mp3', round_id=round_id)
                return jsonify({
                    'success': True,
                    'message': 'MP3 file successfully regenerated' if force_regenerate else 'MP3 file successfully generated',
                    'mp3_status': ROUND_MP3_STATUS_REGENERATED if force_regenerate else ROUND_MP3_STATUS_GENERATED,
                    'download_url': download_url
                })
            else:
                # Traditional form submission, send file
                flash('MP3 regenerated successfully' if force_regenerate else 'MP3 generated successfully', 'success')
                return send_file(mp3_file_path, as_attachment=True)
            
        except Exception as e:
            return _round_generation_failure_response(
                round_id,
                f"Error generating MP3 file: {e}",
                ROUND_MP3_EXPORT_ERROR,
            )

# --- Background MP3 jobs -------------------------------------------------
# Rendering eight previews with announcements takes about a minute, longer
# than a browser (or proxy) should wait on one request. The round page starts
# a job and polls its status. Job state lives in RoundExport rows
# (export_type 'mp3') so every gunicorn worker sees the same state.
ROUND_MP3_JOB_TYPE = 'mp3'
ROUND_MP3_JOB_RUNNING = 'processing'
ROUND_MP3_JOB_STALE_SECONDS = 15 * 60
ROUND_MP3_JOB_TIMEOUT_ERROR = 'Creating the MP3 took too long. Please try again.'
_MP3_JOB_START_LOCK = threading.Lock()


def _run_mp3_job_in_background(app, work):
    """Run ``work`` in a daemon thread with an app context (patched in tests)."""
    def target():
        with app.app_context():
            work()
    threading.Thread(target=target, name='round-mp3-web', daemon=True).start()


def _latest_mp3_job(round_id):
    """Return the newest MP3 job of a round, closing it if it went stale."""
    job = (
        RoundExport.query
        .filter_by(round_id=round_id, export_type=ROUND_MP3_JOB_TYPE)
        .order_by(RoundExport.timestamp.desc(), RoundExport.id.desc())
        # The job thread writes through its own session; never trust a cached row.
        .execution_options(populate_existing=True)
        .first()
    )
    if (
        job is not None
        and job.status == ROUND_MP3_JOB_RUNNING
        and (datetime.utcnow() - job.timestamp).total_seconds() > ROUND_MP3_JOB_STALE_SECONDS
    ):
        job.status = 'failed'
        job.error_message = ROUND_MP3_JOB_TIMEOUT_ERROR
        job.processed_at = datetime.utcnow()
        db.session.commit()
    return job


def _mp3_job_payload(round_obj, job):
    """Describe the MP3 state of a round for the round page."""
    mp3_ready = bool(round_obj.mp3_generated) and os.path.exists(round_mp3_path(round_obj.id))
    mp3_url = url_for('rounds.download_mp3', round_id=round_obj.id)
    m4a_url = url_for('rounds.download_m4a', round_id=round_obj.id)
    payload = {
        'success': True,
        'round_id': round_obj.id,
        'mp3_ready': mp3_ready,
        'download_url': mp3_url if mp3_ready else None,
        'm4a_url': m4a_url if mp3_ready else None,
        'job_id': job.id if job else None,
        'started_at': job.timestamp.isoformat() + 'Z' if job else None,
        'error': None,
    }
    if job is not None and job.status == ROUND_MP3_JOB_RUNNING:
        payload['status'] = 'running'
        elapsed = (datetime.utcnow() - job.timestamp).total_seconds()
        payload['elapsed_seconds'] = max(0, int(elapsed))
    elif job is not None and job.status == 'failed':
        payload['status'] = 'failed'
        payload['error'] = job.error_message or ROUND_MP3_EXPORT_ERROR
    elif mp3_ready:
        payload['status'] = 'ready'
    else:
        payload['status'] = 'idle'
    return payload


@rounds_bp.route('/<int:round_id>/mp3/start', methods=['POST'])
@login_required
def start_round_mp3_job(round_id):
    """Start creating the round MP3 in the background and return at once.

    Poll ``GET /rounds/<id>/mp3/status`` for progress. An existing MP3 is
    reused unless ``force`` is set; a job that is already running is joined
    instead of starting a second one.
    """
    round_obj = _get_producible_round_or_404(round_id)
    if not round_obj.song_id_list:
        return jsonify({
            'success': False,
            'error': 'Round contains no songs. Please add songs before generating an MP3.',
        }), 400
    storage = check_round_artifact_storage(include_mp3=True, include_pdf=False)
    if not storage['ok']:
        return _storage_failure_response(round_id, storage)

    force = _bool_form_value('force', False)
    with _MP3_JOB_START_LOCK:
        job = _latest_mp3_job(round_id)
        if job is not None and job.status == ROUND_MP3_JOB_RUNNING:
            return jsonify(_mp3_job_payload(round_obj, job)), 202
        if not force and round_obj.mp3_generated and os.path.exists(round_mp3_path(round_id)):
            payload = _mp3_job_payload(round_obj, None)
            payload['status'] = 'ready'
            return jsonify(payload)
        job = RoundExport(
            round_id=round_id,
            user_id=current_user.id,
            export_type=ROUND_MP3_JOB_TYPE,
            status=ROUND_MP3_JOB_RUNNING,
            timestamp=datetime.utcnow(),
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id
        payload = _mp3_job_payload(round_obj, job)

    user_id = current_user.id

    def work():
        status, error = 'success', None
        try:
            automation.generate_round_mp3(round_id, user_id=user_id, force_regenerate=True)
        except AutomationError as exc:
            # These messages are the safe, user-facing ROUND_MP3_* texts.
            current_app.logger.error("MP3 job %s for round %s failed: %s", job_id, round_id, exc)
            status, error = 'failed', str(exc)[:500] or ROUND_MP3_EXPORT_ERROR
        except Exception:  # noqa: BLE001 - reported to the polling page
            current_app.logger.exception("MP3 job %s for round %s crashed", job_id, round_id)
            status, error = 'failed', ROUND_MP3_EXPORT_ERROR
        try:
            db.session.rollback()
            finished = db.session.get(RoundExport, job_id)
            if finished is not None:
                finished.status = status
                finished.error_message = error
                finished.processed_at = datetime.utcnow()
                db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Could not record the end of MP3 job %s", job_id)
        finally:
            db.session.remove()

    _run_mp3_job_in_background(current_app._get_current_object(), work)
    return jsonify(payload), 202


@rounds_bp.route('/<int:round_id>/mp3/status', methods=['GET'])
@login_required
def round_mp3_job_status(round_id):
    """Report whether the round MP3 is being created, ready or failed."""
    round_obj = _get_visible_round_or_404(round_id)
    return jsonify(_mp3_job_payload(round_obj, _latest_mp3_job(round_id)))


@rounds_bp.route('/download/mp3/round_<int:round_id>', methods=['GET'])
@login_required
def download_mp3(round_id):
    """Download an MP3 file for a round"""
    _get_visible_round_or_404(round_id)
    mp3_file_path = round_mp3_path(round_id)
    
    if not os.path.exists(mp3_file_path):
        flash('MP3 file not found. Please generate the MP3 first.', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
        
    return send_file(mp3_file_path, as_attachment=request.args.get('inline') != '1')


@rounds_bp.route('/download/m4a/round_<int:round_id>', methods=['GET'])
@login_required
def download_m4a(round_id):
    """Download a fresh AAC-LC copy under the same access rules as the MP3."""
    _get_visible_round_or_404(round_id)
    store = round_artifact_store()
    if not store.exists("mp3", round_id):
        flash('MP3 file not found. Please generate the MP3 first.', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    try:
        audio = mp3_variants.m4a_bytes(store.read_bytes("mp3", round_id))
    except Exception:
        current_app.logger.warning("Could not encode M4A for round %s", round_id, exc_info=True)
        flash('Could not create the M4A file. Please use the MP3 instead.', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    return send_file(
        BytesIO(audio), mimetype="audio/mp4", download_name=f"round_{round_id}.m4a",
        as_attachment=True,
    )


@rounds_bp.route('/download/pdf/round_<int:round_id>', methods=['GET'])
@login_required
def download_pdf(round_id):
    """Download a PDF file for a round"""
    _get_visible_round_or_404(round_id)
    pdf_file_path = round_pdf_path(round_id)
    
    if not os.path.exists(pdf_file_path):
        flash('PDF file not found. Please generate the PDF first.', 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
        
    return send_file(pdf_file_path, as_attachment=request.args.get('inline') != '1')

def generate_pdf(round_id):
    """
    Creates a stylish PDF "round_{id}.pdf" that lists the songs in that round.
    Returns raw PDF data as bytes, for sending or saving.
    """
    rnd = Round.query.get(round_id)
    if not rnd:
        return 'Round not found'

    artifact_store = round_artifact_store()
    file_path = artifact_store.path('pdf', round_id)

    # If it exists and the flag indicates it's up-to-date, read from disk
    if os.path.exists(file_path) and rnd.pdf_generated:
        return artifact_store.read_bytes('pdf', round_id)

    # Get songs data in the correct order
    song_ids = rnd.song_id_list
    if not song_ids:
        return 'Round contains no songs'
    
    # Create a dict mapping song_id to Song object for all songs in the round
    songs_dict = {song.id: song for song in Song.query.filter(Song.id.in_(song_ids)).all()}
    
    # Preserve the exact ordering from the round.songs field
    songs = [songs_dict.get(song_id) for song_id in song_ids if songs_dict.get(song_id)]
    
    # Import reportlab components
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch, cm
    
    # Create a buffer
    buffer = BytesIO()
    
    # Set up the PDF document
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=1.5*cm,
        rightMargin=1.5*cm,
        topMargin=1.5*cm,
        bottomMargin=1.5*cm
    )
    
    # Styles
    styles = getSampleStyleSheet()
    
    # Create custom styles
    title_style = ParagraphStyle(
        'Title',
        parent=styles['Heading1'],
        fontSize=24,
        textColor=colors.HexColor('#00ACC1'),  # Teal color for titles
        spaceAfter=24,
        alignment=1  # Center alignment
    )
    
    subtitle_style = ParagraphStyle(
        'Subtitle',
        parent=styles['Heading2'],
        fontSize=16,
        textColor=colors.HexColor('#333333'),
        spaceBefore=12,
        spaceAfter=12
    )
    
    info_style = ParagraphStyle(
        'Info',
        parent=styles['Normal'],
        fontSize=12,
        textColor=colors.HexColor('#666666'),
        spaceBefore=6,
        spaceAfter=12
    )
    
    song_style = ParagraphStyle(
        'Song',
        parent=styles['Normal'],
        fontSize=14,
        spaceBefore=4,
        spaceAfter=4
    )
    
    # Story (container for PDF elements)
    story = []
    
    # Add logo
    logo_path = os.path.join(current_app.root_path, 'static', 'img', 'light', 'logotype.png')
    if os.path.exists(logo_path):
        img = Image(logo_path)
        img.drawHeight = 1.2*cm
        img._restrictSize(5*cm, 5*cm)
        img.hAlign = 'CENTER'
        story.append(img)
        story.append(Spacer(1, 0.5*cm))
    
    # Add title
    title = "Music Quiz Round"
    if rnd.name:
        title = rnd.name
        
    story.append(Paragraph(title, title_style))
    
    # Add subtitle with round type
    round_type_text = f"Round Type: {rnd.round_type}"
    if rnd.round_criteria_used:
        round_type_text += f" - {rnd.round_criteria_used}"
    
    story.append(Paragraph(round_type_text, subtitle_style))
    
    # Add date info
    current_date = datetime.now().strftime("%B %d, %Y")
    story.append(Paragraph(f"Generated on {current_date}", info_style))
    
    # Add divider
    story.append(Spacer(1, 0.75*cm))
    
    # Create song table data
    data = [["#", "Artist", "Title", "Year", "Genre"]]
    
    for i, song in enumerate(songs):
        if song:
            data.append([
                f"{i+1}",
                f"{song.artist}",  # Artist in separate column
                f"{song.title}",   # Title in separate column
                f"{song.year or ''}", 
                f"{song.genre or ''}"
            ])
    
    # Create and style the table
    table = Table(data, colWidths=[0.7*cm, 6*cm, 6*cm, 2*cm, 2.5*cm])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#00ACC1')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('TOPPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.white),
        ('GRID', (0, 0), (-1, -1), 1, colors.lightgrey),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (0, -1), 'CENTER'),     # Center the song numbers
        ('ALIGN', (3, 1), (3, -1), 'CENTER'),     # Center the years
        ('FONTNAME', (0, 1), (0, -1), 'Helvetica-Bold'),  # Make numbers bold
        ('FONTNAME', (1, 1), (1, -1), 'Helvetica-Bold'),  # Make artist names bold
        # Zebra striping for rows
        ('BACKGROUND', (0, 1), (-1, -1), colors.white),
    ]))
    
    # Add alternating row colors
    for i in range(1, len(data)):
        if i % 2 == 0:
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, i), (-1, i), colors.HexColor('#F9FAFB'))
            ]))
    
    story.append(table)
    
    # Add spacer
    story.append(Spacer(1, 0.75*cm))
    
    # Add footer
    footer_text = "Quizzical Beats - Music Quiz Generator"
    story.append(Paragraph(footer_text, info_style))
    
    # Build PDF
    doc.build(story)
    
    # Get the value from the buffer
    buffer.seek(0)
    
    # Save to the configured artifact store.
    artifact_store.write_bytes('pdf', round_id, buffer.getvalue())
    
    return buffer.getvalue()

@rounds_bp.route('/<int:round_id>/pdf', methods=['POST'])
@login_required
def round_pdf(round_id):
    """Generate a PDF file for a round"""
    rnd = _get_producible_round_or_404(round_id)
    if not rnd.song_id_list:
        return jsonify({
            'success': False,
            'error': 'Round contains no songs',
        }), 400
    
    # Define path for the PDF file
    storage = check_round_artifact_storage(include_mp3=False, include_pdf=True)
    if not storage['ok']:
        return _storage_failure_response(round_id, storage)

    pdf_file_path = round_pdf_path(rnd.id)
    
    # Check if the PDF has already been generated and if the file exists
    # We'll generate a new file if either the flag is False or the file doesn't exist
    if rnd.pdf_generated and os.path.exists(pdf_file_path):
        current_app.logger.info(f"PDF file already exists and is up to date at: {pdf_file_path}")
        download_url = url_for('rounds.download_pdf', round_id=round_id)
        
        # Check if this is an AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                'success': True, 
                'message': 'PDF file already exists', 
                'download_url': download_url
            })
        else:
            # Traditional form submission, send file
            return send_file(pdf_file_path, as_attachment=True)
    
    try:
        pdf_data = generate_pdf(round_id)
        if isinstance(pdf_data, str):
            return jsonify({'success': False, 'error': pdf_data}), 400

        round_artifact_store().write_bytes('pdf', round_id, pdf_data)
        
        # Update the round object to indicate PDF has been generated and update timestamp
        rnd.pdf_generated = True
        rnd.last_generated_at = datetime.utcnow()
        db.session.commit()
            
        # Check if this is an AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            download_url = url_for('rounds.download_pdf', round_id=round_id)
            return jsonify({
                'success': True, 
                'message': 'PDF file successfully generated',
                'download_url': download_url
            })
        else:
            # Traditional form submission, send the file
            return send_file(pdf_file_path, as_attachment=True)
            
    except Exception as e:
        return _round_generation_failure_response(
            round_id,
            f"Error generating PDF file: {e}",
            ROUND_PDF_GENERATION_ERROR,
        )

@rounds_bp.route('/<int:round_id>/mail', methods=['POST'])
@login_required
def send_email(round_id):
    """Deliver the PDF, MP3 and optional M4A to the current user over SMTP."""
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        # For AJAX requests, keep the response consistent
        if not current_user.is_authenticated:
            return jsonify({'error': 'Authentication required'}), 401
    
    # Check if the round exists
    rnd = _get_producible_round_or_404(round_id)
    try:
        automation.assert_round_ready_for_delivery(
            round_id=round_id,
            admin_override_user_id=(
                current_user.id
                if current_user.is_admin and _bool_form_value('review_override')
                else None
            ),
            review_override_reason=(request.form.get('review_override_reason') or '').strip() or None,
        )
    except AutomationError as exc:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return _automation_error_response(exc, 422)
        flash(str(exc), 'error')
        return redirect(url_for('rounds.round_bundle_review', round_id=round_id))

    storage = check_round_artifact_storage(include_mp3=True, include_pdf=True)
    if not storage['ok']:
        return _storage_failure_response(round_id, storage)
    
    # Generate PDF
    pdf_data = generate_pdf(round_id)
    if isinstance(pdf_data, str):
        error_msg = pdf_data
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'error': error_msg})
        if pdf_data.startswith('Round not found'):
            flash(error_msg, 'error')
            return redirect(url_for('rounds.rounds_list'))
        flash(error_msg, 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    
    # Define the path for the MP3 file
    mp3_file_path = round_mp3_path(round_id)
    
    # Regenerate if the database marks the asset stale or the file is missing.
    if not rnd.mp3_generated or not os.path.exists(mp3_file_path):
        response = round_mp3(round_id)

        response_obj = response
        status_code = getattr(response, 'status_code', 200)
        if isinstance(response, tuple):
            response_obj = response[0]
            if len(response) > 1 and isinstance(response[1], int):
                status_code = response[1]
            else:
                status_code = getattr(response_obj, 'status_code', 200)
        if status_code >= 400 or not os.path.exists(mp3_file_path):
            error_msg = "MP3 generation failed. Please resolve the round audio issues before sending email."
            try:
                response_json = response_obj.get_json(silent=True)
            except Exception:
                response_json = None
            if response_json and response_json.get('error'):
                error_msg = response_json['error']
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'error': error_msg})
            else:
                flash(error_msg, 'error')
                return redirect(url_for('rounds.round_detail', round_id=round_id))
        db.session.refresh(rnd)
        if not rnd.mp3_generated:
            error_msg = "MP3 generation failed. Please resolve the round audio issues before sending email."
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'error': error_msg})
            flash(error_msg, 'error')
            return redirect(url_for('rounds.round_detail', round_id=round_id))
    
    # Use the current user's email address as the recipient
    mail_recipient = current_user.email

    if not mail_recipient:
        error_msg = "You don't have an email address in your profile. Please update your profile with an email address."
        current_app.logger.error(error_msg)
        
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'error': error_msg})
        else:
            session['email_error'] = error_msg
            return redirect(url_for('rounds.round_detail', round_id=round_id))

    # Get the round name for the subject
    round_title = f'Pub Quiz Round #{round_id}'
    if rnd and rnd.name:
        round_title = rnd.name

    try:
        quality = automation.inspect_round_package(round_id=round_id, user_id=current_user.id)
    except Exception as exc:
        current_app.logger.error(
            "Round package inspection failed before email for round %s: %s",
            round_id,
            exc,
            exc_info=True,
        )
        error_msg = "Round quality gate could not run. Please try again later or contact an administrator."
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': error_msg}), 500
        flash(error_msg, 'error')
        return redirect(url_for('rounds.round_detail', round_id=round_id))
    if not quality.get('ok'):
        return _round_quality_failure_response(
            round_id,
            quality,
            recipient=mail_recipient,
            subject=round_title,
            body_text=DEFAULT_ROUND_EMAIL_BODY,
        )

    try:
        with open(mp3_file_path, 'rb') as mp3_file:
            master_bytes = mp3_file.read()
        body, attachments = round_email_bundle(round_id, pdf_data, master_bytes)
        success, message = send_quiz_email(mail_recipient, round_title, body, attachments)
        if not success:
            raise RuntimeError(message)

        rnd.review_status = 'sent'
        rnd.updated_at = datetime.utcnow()
        db.session.commit()
        success_msg = message
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': True, 'message': success_msg})
        else:
            flash(success_msg, 'success')
            return redirect(url_for('rounds.round_detail', round_id=round_id))
            
    except Exception as e:
        current_app.logger.error(f"Email send error: {e}")
        error_msg = "Unable to send the email. Please try again later or contact an administrator."
        
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'error': error_msg})
        else:
            session['email_error'] = error_msg
            return redirect(url_for('rounds.round_detail', round_id=round_id))

@rounds_bp.route('/<int:round_id>/delete', methods=['POST'])
@login_required
def delete_round(round_id):
    """Delete a round and its associated files"""
    rnd = _get_deletable_round_or_404(round_id)
    
    try:
        # Delete associated MP3 file if it exists
        artifact_store = round_artifact_store()
        artifact_store.delete('mp3', round_id)
        artifact_store.delete('pdf', round_id)
        
        # Delete the round from the database
        db.session.delete(rnd)
        db.session.commit()
        
        flash('Round deleted successfully', 'success')
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error deleting round {round_id}: {e}", exc_info=True)
        error_msg = "Unable to delete the round. Please try again later or contact an administrator."
        flash(error_msg, 'error')
        return jsonify({'success': False, 'error': error_msg}), 500

@rounds_bp.route('/<int:round_id>/export-to-dropbox', methods=['POST'])
@login_required
def export_to_dropbox(round_id):
    """
    Export a round to the user's Dropbox account, including metadata and optionally MP3 files
    """
    current_app.logger.info(f"Starting Dropbox export for round ID {round_id} by user {current_user.username}")
    round_obj = _get_producible_round_or_404(round_id)
    
    # Properly parse boolean parameters from form data
    include_mp3s = request.form.get('include_mp3s', 'true').lower() == 'true'
    include_pdf = request.form.get('include_pdf', 'true').lower() == 'true'
    custom_folder = request.form.get('custom_folder', '')

    storage = check_round_artifact_storage(include_mp3=include_mp3s, include_pdf=include_pdf)
    if not storage['ok']:
        return _storage_failure_response(round_id, storage)
    
    current_app.logger.debug(f"Export options - Include MP3: {include_mp3s}, Include PDF: {include_pdf}, Custom folder: '{custom_folder}'")
    
    # Default response format
    response_data = {
        'success': False,
        'message': 'Unknown error occurred',
        'shared_links': {
            'mp3': None,
            'pdf': None,
            'text': None  # For metadata JSON
        }
    }
    
    # Validate user has Dropbox connected
    if not current_user.dropbox_token or not current_user.dropbox_refresh_token:
        current_app.logger.error(f"User {current_user.username} attempted Dropbox export without connected account")
        response_data['message'] = 'You need to connect your Dropbox account first'
        flash('Please connect your Dropbox account in your profile settings first.', 'error')
        return jsonify(response_data)
    
    current_app.logger.debug(f"Dropbox token exists: {bool(current_user.dropbox_token)}, token expiry: {current_user.dropbox_token_expiry}")
    
    # Refresh token if needed
    from musicround.helpers.dropbox_helper import refresh_dropbox_token_if_needed
    token_refresh = refresh_dropbox_token_if_needed(current_user)
    current_app.logger.info(f"Token refresh result: {token_refresh}")
    
    if not token_refresh['success']:
        current_app.logger.error(f"Failed to refresh Dropbox token: {token_refresh['message']}")
        response_data['message'] = f"Error with Dropbox authentication: {token_refresh['message']}"
        flash('There was an error with your Dropbox connection. Please reconnect in your profile.', 'error')
        return jsonify(response_data)
    
    # Initialize the round export record
    from musicround.models import RoundExport, db
    round_export = RoundExport(
        round_id=round_id,
        user_id=current_user.id,
        export_type='dropbox',
        include_mp3s=include_mp3s,
        status='in_progress',
        destination=current_user.dropbox_export_path
    )
    db.session.add(round_export)
    db.session.commit()
    current_app.logger.debug(f"Created export record with ID: {round_export.id}")
    
    try:
        # Determine base export path
        base_folder = current_user.dropbox_export_path or '/QuizzicalBeats'
        if custom_folder:
            base_folder = os.path.join(base_folder, custom_folder.strip('/'))
        
        current_app.logger.debug(f"Using base folder: {base_folder}")
        
        # Create a folder for this round
        round_folder_name = f"Round_{round_id}"
        if round_obj.name:
            # Sanitize round name for folder name (remove invalid characters)
            safe_name = re.sub(r'[<>:"/\\|?*]', '', round_obj.name)
            round_folder_name = f"Round_{round_id}_{safe_name}"
        
        round_folder = os.path.join(base_folder, round_folder_name)
        metadata_folder = os.path.join(round_folder, "Metadata")
        
        current_app.logger.debug(f"Round folder path: {round_folder}")
        current_app.logger.debug(f"Metadata folder path: {metadata_folder}")
        
        # Access token for Dropbox API calls
        access_token = current_user.dropbox_token
        current_app.logger.debug("Dropbox access token present for export: %s", bool(access_token))
        
        # Prepare song list - check if the helper method works
        try:
            songs = round_obj.song_list
            current_app.logger.debug(f"Successfully retrieved {len(songs)} songs")
        except Exception as song_err:
            current_app.logger.error(f"Error getting song list: {str(song_err)}")
            # Fallback method to get songs
            song_ids = round_obj.song_id_list
            songs_by_id = {
                song.id: song
                for song in Song.query.filter(Song.id.in_(song_ids)).all()
            }
            songs = [
                songs_by_id[song_id]
                for song_id in song_ids
                if song_id in songs_by_id
            ]
            current_app.logger.debug(f"Fallback method retrieved {len(songs)} songs")

        if not songs:
            raise Exception('Round contains no songs')
        
        # 1. Export song metadata as JSON
        song_data = []
        for song in songs:
            try:
                song_dict = song.to_dict()
                song_data.append(song_dict)
            except Exception as e:
                current_app.logger.error(f"Error converting song {song.id} to dict: {str(e)}")
                # Manual conversion fallback
                song_data.append({
                    'id': song.id,
                    'title': song.title,
                    'artist': song.artist,
                    'year': song.year,
                    'deezer_id': song.deezer_id,
                    'spotify_id': song.spotify_id,
                })
        
        metadata_json = json.dumps({
            'round_id': round_obj.id,
            'round_name': round_obj.name,
            'round_type': round_obj.round_type,
            'round_criteria': round_obj.round_criteria_used,
            'created_at': round_obj.created_at.isoformat() if round_obj.created_at else None,
            'songs': song_data
        }, indent=2)
        
        current_app.logger.debug(f"Created metadata JSON ({len(metadata_json)} bytes)")
        
        # Upload metadata JSON
        from musicround.helpers.dropbox_helper import upload_to_dropbox, create_shared_link
        
        json_path = f"{metadata_folder}/round_{round_id}_metadata.json"
        current_app.logger.info(f"Uploading JSON metadata to {json_path}")
        
        json_upload = upload_to_dropbox(
            access_token, 
            json_path, 
            metadata_json, 
            mode='text'
        )
        
        current_app.logger.debug(f"JSON upload result: {json_upload}")
        
        if not json_upload['success']:
            current_app.logger.error(f"Error uploading JSON metadata: {json_upload}")
            raise Exception(f"Error uploading JSON metadata: {json_upload['message']}")
        
        # Create shared link for JSON
        current_app.logger.info(f"Creating shared link for JSON at {json_path}")
        json_link = create_shared_link(access_token, json_path)
        current_app.logger.debug(f"JSON shared link result: {json_link}")
        
        if json_link['success']:
            response_data['shared_links']['text'] = json_link['url']
        
        # 2. Export PDF if requested
        if include_pdf:
            current_app.logger.info(f"PDF export requested for round {round_id}")
            
            # Generate PDF if not already generated
            if not round_obj.pdf_generated:
                current_app.logger.debug("PDF not generated yet, generating now")
                pdf_data = generate_pdf(round_id)
                if isinstance(pdf_data, str):
                    current_app.logger.error(f"Error generating PDF: {pdf_data}")
                    raise Exception(f"Error generating PDF: {pdf_data}")
            else:
                # PDF already exists, read it
                pdf_file_path = round_pdf_path(round_id)
                current_app.logger.debug(f"Reading existing PDF from {pdf_file_path}")
                
                if not os.path.exists(pdf_file_path):
                    current_app.logger.error(f"PDF file doesn't exist at {pdf_file_path} despite pdf_generated=True")
                    # Generate it anyway
                    pdf_data = generate_pdf(round_id)
                else:
                    pdf_data = round_artifact_store().read_bytes('pdf', round_id)
                    current_app.logger.debug(f"Read {len(pdf_data)} bytes from PDF file")
            
            # Upload PDF
            pdf_path = f"{round_folder}/round_{round_id}.pdf"
            current_app.logger.info(f"Uploading PDF to {pdf_path}")
            
            pdf_upload = upload_to_dropbox(
                access_token, 
                pdf_path, 
                pdf_data
            )
            
            current_app.logger.debug(f"PDF upload result: {pdf_upload}")
            
            if not pdf_upload['success']:
                current_app.logger.error(f"Error uploading PDF: {pdf_upload}")
                raise Exception(f"Error uploading PDF: {pdf_upload['message']}")
            
            # Create shared link for PDF
            current_app.logger.info(f"Creating shared link for PDF at {pdf_path}")
            pdf_link = create_shared_link(access_token, pdf_path)
            current_app.logger.debug(f"PDF shared link result: {pdf_link}")
            
            if pdf_link['success']:
                response_data['shared_links']['pdf'] = pdf_link['url']
        
        # 3. Export MP3 if requested
        if include_mp3s:
            current_app.logger.info(f"MP3 export requested for round {round_id}")
            
            # Check if MP3 exists, generate if not
            mp3_file_path = round_mp3_path(round_id)
            current_app.logger.debug(f"Checking for MP3 at {mp3_file_path}")
            current_app.logger.debug(f"MP3 generated flag: {round_obj.mp3_generated}")
            
            if not round_obj.mp3_generated or not os.path.exists(mp3_file_path):
                current_app.logger.warning(f"MP3 needs to be generated first. Generated flag: {round_obj.mp3_generated}, File exists: {os.path.exists(mp3_file_path)}")
                # Need to redirect to MP3 generation first
                response_data['success'] = False
                response_data['message'] = 'MP3 needs to be generated first'
                response_data['redirect'] = url_for('rounds.round_mp3', round_id=round_id)
                
                # Update export record
                round_export.status = 'pending_mp3'
                round_export.error_message = 'MP3 needs to be generated first'
                db.session.commit()
                
                return jsonify(response_data)
            
            # MP3 exists, upload it
            current_app.logger.debug(f"Reading MP3 file from {mp3_file_path}")
            mp3_data = round_artifact_store().read_bytes('mp3', round_id)
            
            current_app.logger.debug(f"Read {len(mp3_data)} bytes from MP3 file")
            
            mp3_path = f"{round_folder}/round_{round_id}.mp3"
            current_app.logger.info(f"Uploading MP3 to {mp3_path}")
            
            mp3_upload = upload_to_dropbox(
                access_token, 
                mp3_path, 
                mp3_data
            )
            
            current_app.logger.debug(f"MP3 upload result: {mp3_upload}")
            
            if not mp3_upload['success']:
                current_app.logger.error(f"Error uploading MP3: {mp3_upload}")
                raise Exception(f"Error uploading MP3: {mp3_upload['message']}")
            
            # Create shared link for MP3
            current_app.logger.info(f"Creating shared link for MP3 at {mp3_path}")
            mp3_link = create_shared_link(access_token, mp3_path)
            current_app.logger.debug(f"MP3 shared link result: {mp3_link}")
            
            if mp3_link['success']:
                response_data['shared_links']['mp3'] = mp3_link['url']
        
        # Update export record as success
        round_export.status = 'success'
        db.session.commit()
        current_app.logger.info(f"Export to Dropbox completed successfully for round {round_id}")
        
        # Success response
        response_data['success'] = True
        response_data['message'] = 'Round exported to Dropbox successfully'
        
        return jsonify(response_data)
        
    except Exception as e:
        current_app.logger.error(
            f"Error exporting round {round_id} to Dropbox: {str(e)}",
            exc_info=True,
        )
        if str(e) == 'Round contains no songs':
            error_msg = 'Round contains no songs'
        else:
            error_msg = (
                "Round export to Dropbox failed. "
                "Please try again later or reconnect Dropbox."
            )
        
        # Update export record with error
        round_export.status = 'failed'
        round_export.error_message = error_msg
        db.session.commit()
        
        # Error response
        response_data['success'] = False
        response_data['message'] = error_msg
        
        return jsonify(response_data)

def safe_filename(filename):
    """Convert a string to a safe filename"""
    # Replace problematic characters
    safe_name = re.sub(r'[^\w\s-]', '', filename).strip().replace(' ', '_')
    return safe_name
