"""Create and update streaming playlists from a round's saved track order.

Every round gets a Spotify playlist in its owner's account. It starts private, so the
answers are not searchable before the quiz, and turns public once the round is due
(``public_due_at``). Kits ship that public playlist link instead of the generated MP3.
"""

import collections
import logging
import re
from datetime import datetime, timedelta
from uuid import uuid4

from flask import current_app
from sqlalchemy.exc import IntegrityError

from musicround.helpers import playlist_providers
from musicround.models import PlannedQuizRound, Round, RoundPlaylist, User, db

logger = logging.getLogger(__name__)


PROVIDERS = {'spotify': 'Spotify', 'deezer': 'Deezer'}
_PLAYLIST_URLS = {'spotify': 'https://open.spotify.com/playlist/',
                  'deezer': 'https://www.deezer.com/playlist/'}
_STALE_AFTER = timedelta(minutes=10)
_RETRY_AFTER = timedelta(hours=1)
DEFAULT_PUBLIC_AFTER_DAYS = 14
PLAYLIST_DESCRIPTION = 'Handpicked by KaufDeinQuiz. kaufdeinquiz.com'
# Words that would turn a playlist title into an answer sheet ("Quiz round 3 answers").
_GIVEAWAY_WORDS = re.compile(
    r'\b(?:music\s*quiz|pub\s*quiz|quiz|musikrunde|music\s*round|round|runde|answers?|'
    r'l(?:ö|oe)sung(?:en)?|antworten?)\b',
    re.IGNORECASE,
)


class PlaylistBusy(RuntimeError):
    """Another request holds or has just completed this export."""


def _needs_library_check(row, now):
    """A lost create response can leave a real, empty playlist at the provider."""
    return row.status == 'unknown' or (
        row.status == 'creating' and row.started_at and row.started_at < now - _STALE_AFTER
    )


def playlist_title(round_obj):
    """Neutral playlist name: the explicit title, else the round name without quiz words."""
    if round_obj.playlist_title and round_obj.playlist_title.strip():
        return round_obj.playlist_title.strip()[:100]
    cleaned = _GIVEAWAY_WORDS.sub(' ', round_obj.name or '')
    cleaned = re.sub(r'\s+', ' ', re.sub(r'^[\W_]+|[\W_]+$', '', cleaned.strip())).strip()
    if len(cleaned) < 3 or cleaned.isdigit():
        return f'Mixtape #{round_obj.id}'
    return cleaned[:100]


def _public_after_days():
    try:
        return max(0, int(current_app.config.get('ROUND_PLAYLIST_PUBLIC_AFTER_DAYS',
                                                 DEFAULT_PUBLIC_AFTER_DAYS)))
    except (TypeError, ValueError):
        return DEFAULT_PUBLIC_AFTER_DAYS


_UNSET = object()


def public_due_at(round_obj, latest_quiz=_UNSET):
    """When the owner's Spotify playlist may go public.

    An explicit date on the round wins. Otherwise the playlist goes public a number of days
    after the round was created, but never before the day after a planned quiz that uses it.
    """
    if round_obj.playlist_public_after:
        return round_obj.playlist_public_after
    due = (round_obj.created_at or datetime.utcnow()) + timedelta(days=_public_after_days())
    if latest_quiz is _UNSET:
        latest_quiz = (db.session.query(db.func.max(PlannedQuizRound.quiz_date))
                       .filter(PlannedQuizRound.round_id == round_obj.id).scalar())
    if latest_quiz:
        due = max(due, latest_quiz + timedelta(days=1))
    return due


def should_be_public(round_obj, now=None, latest_quiz=_UNSET):
    """True once the owner's playlist may be public."""
    return (now or datetime.utcnow()) >= public_due_at(round_obj, latest_quiz)


def owner_playlist(round_obj):
    """The owner's Spotify row: the round's public playlist, if it exists yet."""
    owner = round_obj.owner
    if not owner or not owner.spotify_id:
        return None
    return RoundPlaylist.query.filter_by(round_id=round_obj.id, user_id=owner.id,
                                         provider='spotify', account_id=owner.spotify_id).first()


def public_playlist_status(round_obj, now=None):
    """Describe the round's public playlist for the round page and the API."""
    row = owner_playlist(round_obj)
    url = _PLAYLIST_URLS['spotify'] + row.playlist_id if row and row.playlist_id else None
    return {
        'title': playlist_title(round_obj),
        'url': url,
        'is_public': bool(row and row.is_public),
        'public_due_at': public_due_at(round_obj),
        'should_be_public': should_be_public(round_obj, now),
        'in_sync': bool(row and row.status == 'ready' and row.synced_songs == round_obj.songs
                        and row.synced_title == playlist_title(round_obj)),
        'last_error': row.last_error if row else None,
        'owner_linked': bool(round_obj.owner and round_obj.owner.spotify_id),
    }


def playlist_controls(round_id, user_id, accounts):
    """Describe each account's buttons and links without passing tokens to the view."""
    rows = RoundPlaylist.query.filter_by(round_id=round_id, user_id=user_id).all()
    current = {row.provider: row for row in rows if row.account_id == accounts.get(row.provider)}
    controls = []
    for provider, label in PROVIDERS.items():
        row = current.get(provider)
        url = _PLAYLIST_URLS[provider] + row.playlist_id if row and row.playlist_id else None
        controls.append({
            'provider': provider, 'label': label, 'connected': bool(accounts[provider]),
            'url': url, 'check_library': bool(row and _needs_library_check(row, datetime.utcnow())),
        })
    return controls


def _reserve(round_id, user_id, provider, account_id, checked_library):
    """Claim the unique account/round slot before a request can create a remote playlist."""
    key = dict(round_id=round_id, user_id=user_id, provider=provider, account_id=account_id)
    operation = uuid4().hex
    now = datetime.utcnow()
    row = RoundPlaylist.query.filter_by(**key).first()
    if row is None:
        row = RoundPlaylist(**key, status='creating', started_at=now, operation_id=operation)
        db.session.add(row)
        try:
            db.session.commit()
            return row.id, operation, None
        except IntegrityError:
            db.session.rollback()
            row = RoundPlaylist.query.filter_by(**key).first()
            if row is None:
                raise

    if _needs_library_check(row, now):
        if not checked_library:
            raise PlaylistBusy('Check your library before retrying playlist creation.')
    elif row.status in ('creating', 'syncing') and row.started_at > now - _STALE_AFTER:
        raise PlaylistBusy('A playlist export is already in progress. Refresh this round shortly.')

    row_id, remote_id = row.id, row.playlist_id
    claim = RoundPlaylist.query.filter_by(id=row_id, status=row.status, operation_id=row.operation_id)
    changed = claim.update({
        'status': 'syncing' if remote_id else 'creating',
        'started_at': now, 'operation_id': operation,
    }, synchronize_session=False)
    db.session.commit()
    if not changed:
        raise PlaylistBusy('Another playlist export just started. Refresh this round shortly.')
    return row_id, operation, remote_id


def _checkpoint(row_id, operation, **values):
    """Durably record the remote ID before adding tracks, or release a finished claim."""
    changed = RoundPlaylist.query.filter_by(id=row_id, operation_id=operation).update(
        values, synchronize_session=False
    )
    db.session.commit()
    if not changed:
        raise PlaylistBusy('Another export is handling this playlist. Refresh the round shortly.')


def _round_tracks(round_obj, provider, token):
    """Resolve saved entries in order, keeping positions of unavailable and deleted songs."""
    songs = {song.id: song for song in round_obj.song_list}
    resolved = {}
    track_ids, missing = [], []
    deezer_ids = set()
    for position, song_id in enumerate(round_obj.song_id_list, start=1):
        song = songs.get(song_id)
        if song and song_id not in resolved:
            resolved[song_id] = playlist_providers.resolve_track(provider, token, song)
        track_id = resolved.get(song_id)
        if track_id and provider == 'deezer' and track_id in deezer_ids:
            missing.append((position, song_id, True))
        elif track_id:
            track_ids.append(track_id)
            if provider == 'deezer':
                deezer_ids.add(track_id)
        else:
            missing.append((position, song_id, False))
    return track_ids, missing


def describe_omissions(notice, songs):
    """Render saved references on the round page, keeping song titles out of the session cookie."""
    by_id = {song.id: song for song in songs}
    descriptions = []
    for position, song_id, repeated in notice.get('missing', []):
        song = by_id.get(song_id)
        title = f'{song.artist} — {song.title}' if song else f'Missing library song #{song_id}'
        suffix = ' (repeated recording on Deezer)' if repeated else ''
        descriptions.append(f'{position}. {title}{suffix}')
    return dict(notice, missing=descriptions)


def _error_text(exc):
    request = getattr(exc, 'request', None)
    text = f'{exc} ({request})' if request else str(exc)
    return text[:300]


def export_round_playlist(round_obj, user_id, provider, account_id, token, *,
                          allow_partial=False, checked_library=False):
    """Export a complete round, or the available tracks if the quizmaster chooses that."""
    track_ids, missing = _round_tracks(round_obj, provider, token)
    total = len(track_ids) + len(missing)
    label = PROVIDERS[provider]
    details = {'missing': missing[:12], 'more_missing': max(0, len(missing) - 12)}
    if not track_ids:
        message = (f'None of the {total} saved songs could be matched on {label}.' if total else
                   'Save at least one song in this round before creating a playlist.')
        return dict(details, message=message, level='warning')
    if missing and not allow_partial:
        return dict(details, message=f'{label} matched {len(track_ids)} of {total} songs.',
                    level='warning', available=len(track_ids))

    playlist_providers.validate_tracks(provider, track_ids)
    title = playlist_title(round_obj)
    # Only the owner's Spotify playlist is ever made public; copies stay private.
    public = (provider == 'spotify' and user_id == round_obj.user_id
              and should_be_public(round_obj))
    songs_snapshot = round_obj.songs
    row_id, operation, remote_id = _reserve(
        round_obj.id, user_id, provider, account_id, checked_library
    )
    creating = remote_id is None
    try:
        if creating:
            description = PLAYLIST_DESCRIPTION if provider == 'spotify' else None
            remote_id = playlist_providers.create_playlist(provider, token, title, description)
            _checkpoint(row_id, operation, playlist_id=remote_id, status='syncing')
        if provider == 'spotify':
            playlist_providers.sync_tracks(provider, token, remote_id, track_ids,
                                           account_id=account_id, public=public, name=title)
        else:
            playlist_providers.sync_tracks(provider, token, remote_id, track_ids,
                                           account_id=account_id)
    except playlist_providers.PlaylistProviderError as exc:
        unknown = not remote_id and exc.creation_uncertain
        _checkpoint(row_id, operation, operation_id=None,
                    status='unknown' if unknown else 'idle',
                    playlist_id=None if exc.playlist_missing else remote_id,
                    last_error=_error_text(exc), last_attempt_at=datetime.utcnow())
        raise
    _checkpoint(row_id, operation, status='ready', operation_id=None,
                is_public=public, synced_songs=songs_snapshot, synced_title=title,
                last_error=None, last_attempt_at=datetime.utcnow())
    verb = 'Created' if creating else 'Updated'
    visibility = ' It is public now.' if public else ''
    return dict(details, level='warning' if missing else 'success',
                message=f'{verb} your {label} playlist with {len(track_ids)} of {total} songs.'
                        f'{visibility}')


def _needs_sync(round_obj, row, now, latest_quiz=_UNSET):
    if row is None:
        return True
    if row.status in ('creating', 'syncing', 'unknown') and not _needs_library_check(row, now):
        return False
    if row.status == 'unknown' or _needs_library_check(row, now):
        return False  # a human must check the library first; the round page says so
    if row.last_error and row.last_attempt_at and row.last_attempt_at > now - _RETRY_AFTER:
        return False
    return (row.status != 'ready' or row.synced_songs != round_obj.songs
            or row.synced_title != playlist_title(round_obj)
            or bool(row.is_public) != should_be_public(round_obj, now, latest_quiz))


# Rounds whose songs matched nothing on Spotify have no row to record that on; remember them
# per process so the sweep does not spend its budget on them every run.
_deferred = {}


def auto_sync_round(round_obj, now=None, *, row=_UNSET, latest_quiz=_UNSET):
    """Create or update the owner's Spotify playlist when it is out of date.

    Returns a short outcome: 'skipped', 'current', 'backoff', 'no_token', 'synced', 'failed'
    or 'unmatched'. Provider problems are stored on the row and never raised.
    """
    from musicround.helpers.spotify_helper import get_user_spotify_token

    now = now or datetime.utcnow()
    owner = round_obj.owner
    if not owner or not owner.spotify_id or not round_obj.song_id_list:
        return 'skipped'
    deferred_until = _deferred.get(round_obj.id)
    if deferred_until and deferred_until[0] == round_obj.songs and deferred_until[1] > now:
        return 'current'
    if row is _UNSET:
        row = owner_playlist(round_obj)
    if not _needs_sync(round_obj, row, now, latest_quiz):
        if row is not None and row.last_error and row.last_attempt_at and row.last_attempt_at > now - _RETRY_AFTER:
            return 'backoff'
        return 'current'
    token = get_user_spotify_token(owner)
    if not token:
        return 'no_token'
    try:
        export_round_playlist(round_obj, owner.id, 'spotify', owner.spotify_id, token,
                              allow_partial=True)
    except (playlist_providers.PlaylistProviderError, PlaylistBusy) as exc:
        logger.info('Round %s playlist sync deferred: %s (%s, HTTP %s)', round_obj.id, exc,
                    getattr(exc, 'request', None), getattr(exc, 'provider_status', None))
        return 'failed'
    row = owner_playlist(round_obj)
    if row and row.status == 'ready' and row.synced_songs == round_obj.songs:
        _deferred.pop(round_obj.id, None)
        return 'synced'
    _deferred[round_obj.id] = (round_obj.songs, now + _RETRY_AFTER)
    return 'unmatched'


def sweep(limit=5, now=None):
    """Sync up to ``limit`` out-of-date round playlists. Safe to run on every replica."""
    now = now or datetime.utcnow()
    actions = 0
    owners_without_token = set()
    rounds = (Round.query.join(User, Round.user_id == User.id)
              .filter(User.spotify_id.isnot(None))
              .order_by(Round.id.desc()))
    candidates = rounds.all()
    round_ids = [round_obj.id for round_obj in candidates]
    # Two bulk reads instead of two queries per round.
    rows = {}
    quiz_dates = {}
    for start in range(0, len(round_ids), 500):
        chunk = round_ids[start:start + 500]
        for item in (RoundPlaylist.query.join(Round, RoundPlaylist.round_id == Round.id)
                     .join(User, RoundPlaylist.user_id == User.id)
                     .filter(RoundPlaylist.round_id.in_(chunk), RoundPlaylist.provider == 'spotify',
                             RoundPlaylist.user_id == Round.user_id,
                             RoundPlaylist.account_id == User.spotify_id)):
            rows[item.round_id] = item
        quiz_dates.update(
            db.session.query(PlannedQuizRound.round_id, db.func.max(PlannedQuizRound.quiz_date))
            .filter(PlannedQuizRound.round_id.in_(chunk))
            .group_by(PlannedQuizRound.round_id).all()
        )
    outcomes = collections.Counter()
    waiting = []
    for round_obj in candidates:
        if actions >= limit:
            break
        if round_obj.user_id in owners_without_token:
            continue
        outcome = auto_sync_round(round_obj, now, row=rows.get(round_obj.id),
                                  latest_quiz=quiz_dates.get(round_obj.id))
        outcomes[outcome] += 1
        if outcome == 'backoff':
            waiting.append(f'{round_obj.id}: {rows[round_obj.id].last_error}')
        if outcome == 'no_token':
            owners_without_token.add(round_obj.user_id)
        elif outcome not in ('current', 'skipped', 'backoff'):
            actions += 1
    # One heartbeat line per run, so a quiet log means "nothing to do", not "not running".
    logger.info('Round playlist sweep: %s', ', '.join(
        f'{name}={outcomes[name]}' for name in ('synced', 'failed', 'unmatched', 'backoff', 'no_token', 'current', 'skipped')
    ))
    if waiting:
        logger.info('Round playlists waiting to retry: %s', '; '.join(waiting)[:1000])
    return actions


def _auto_sync_enabled(app):
    configured = app.config.get('ROUND_PLAYLIST_AUTO_SYNC', 'true')
    if isinstance(configured, bool):
        enabled = configured
    else:
        enabled = str(configured).lower() not in ('0', 'false', 'no', 'off', '')
    return (enabled and not app.testing and bool(app.config.get('SPOTIFY_CLIENT_ID'))
            and bool(app.config.get('SPOTIFY_CLIENT_SECRET')))


def start_sweeper(app):
    """Run ``sweep`` in a daemon thread. Returns the thread, or None when disabled."""
    import threading
    import time

    if not _auto_sync_enabled(app):
        return None
    interval = max(60, int(app.config.get('ROUND_PLAYLIST_SYNC_INTERVAL', 600)))
    batch = max(1, int(app.config.get('ROUND_PLAYLIST_SYNC_BATCH', 5)))

    def loop():
        time.sleep(min(interval, 90))
        while True:
            try:
                with app.app_context():
                    sweep(limit=batch)
            except Exception:  # keep the thread alive; the next run retries
                logger.exception('Round playlist sweep failed')
                try:
                    with app.app_context():
                        db.session.rollback()
                except Exception:
                    pass
            finally:
                try:
                    with app.app_context():
                        db.session.remove()
                except Exception:
                    pass
            time.sleep(interval)

    thread = threading.Thread(target=loop, name='round-playlist-sweeper', daemon=True)
    thread.start()
    return thread
