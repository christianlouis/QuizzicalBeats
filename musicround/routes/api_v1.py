"""Stable, versioned music API (``/api/v1``) for external clients such as Quizarium.

Contract: ``docs/developer-guide/music-api-v1.md``. Payload shapes live in
:mod:`musicround.services.music_api`, shared with the MCP tools.

Authentication: ``Authorization: Bearer <token>`` with scoped tokens
(``songs:read``, ``rounds:write``, ``audio:read``): tokens created by an admin in
the UI (``/users/api-tokens``, stored hashed in ``api_token``) and the env
tokens from :func:`configured_tokens`.
The snippet MP3 endpoint is for authenticated own use only: it needs the
``audio:read`` scope or a logged-in Quizzical Beats session that can see the
round. Every principal is rate limited (``MUSIC_API_RATE_LIMIT_PER_MINUTE``)
on top of the failed-authentication throttle.
"""

from __future__ import annotations

import hashlib
import time
from datetime import timedelta
from functools import wraps
from secrets import compare_digest

from flask import Blueprint, current_app, g, jsonify, request, send_file
from flask_login import current_user

from musicround.models import ApiToken, db, utc_now_naive
from musicround.services import music_api
from musicround.services.music_api import MusicApiError

api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")

_AUTH_FAILURES: dict[str, list[float]] = {}


def _error(message: str, code: str, status: int, **headers):
    response = jsonify({"api_version": music_api.API_VERSION,
                        "error": {"code": code, "message": message}})
    response.status_code = status
    for key, value in headers.items():
        response.headers[key.replace("_", "-")] = value
    return response


def _client_id() -> str:
    if current_app.config.get("MUSIC_API_TRUST_X_FORWARDED_FOR"):
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _recent_failures(key: str, window: int) -> list[float]:
    now = time.time()
    attempts = [ts for ts in _AUTH_FAILURES.get(key, []) if now - ts < window]
    if attempts:
        _AUTH_FAILURES[key] = attempts
    else:
        _AUTH_FAILURES.pop(key, None)
    return attempts


def _bearer() -> str:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


SCOPES = ("songs:read", "rounds:write", "audio:read")
_DEFAULT_SCOPES = {
    "MUSIC_API_TOKEN": ("songs:read", "rounds:write"),
    "MCP_BEARER_TOKEN": ("songs:read", "rounds:write"),
    "MUSIC_API_AUDIO_TOKEN": ("songs:read", "audio:read"),
    # Read-only metadata token for Quizarium's catalog sync and song search.
    "MUSIC_API_READ_TOKEN": ("songs:read",),
}
_REQUESTS: dict[str, list[float]] = {}


def configured_tokens() -> list[tuple[str, str, frozenset[str]]]:
    """Return ``(name, token, scopes)`` for every configured API credential.

    ``MUSIC_API_TOKENS`` holds explicit scoped tokens as
    ``name|token|scope+scope`` entries separated by commas, e.g.
    ``quizarium|s3cret|songs:read+rounds:write``. The single-secret
    variables keep working with fixed scopes; ``MCP_BEARER_TOKEN`` only counts
    when ``MUSIC_API_TOKEN`` is unset.
    """
    tokens = []
    for entry in (current_app.config.get("MUSIC_API_TOKENS") or "").split(","):
        parts = [part.strip() for part in entry.strip().split("|")]
        if len(parts) != 3 or not parts[1]:
            continue
        scopes = frozenset(scope for scope in parts[2].split("+") if scope in SCOPES)
        tokens.append((parts[0] or "token", parts[1], scopes))
    for key, scopes in _DEFAULT_SCOPES.items():
        if key == "MCP_BEARER_TOKEN" and current_app.config.get("MUSIC_API_TOKEN"):
            continue
        value = current_app.config.get(key)
        if value:
            tokens.append((key.lower(), value, frozenset(scopes)))
    return tokens


def hash_token(token: str) -> str:
    """SHA-256 hex digest used to store and look up database tokens."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


_LAST_USED_RESOLUTION = timedelta(minutes=5)


def _database_token(provided: str):
    """Return ``(name, scopes)`` for an active database token, else ``None``."""
    if not provided:
        return None
    try:
        token = ApiToken.query.filter_by(token_hash=hash_token(provided), revoked_at=None).first()
    except Exception:  # table missing during a partial migration: env tokens still work
        current_app.logger.exception("Could not look up music API token in the database")
        db.session.rollback()
        return None
    if token is None:
        return None
    now = utc_now_naive()
    if token.last_used_at is None or now - token.last_used_at > _LAST_USED_RESOLUTION:
        token.last_used_at = now
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    scopes = frozenset(scope for scope in token.scope_list if scope in SCOPES)
    return (f"db:{token.id}:{token.name}", scopes)


def _database_has_scope(scope: str) -> bool:
    try:
        return any(scope in token.scope_list
                   for token in ApiToken.query.filter_by(revoked_at=None).all())
    except Exception:
        db.session.rollback()
        return False


def _match_token(provided: str):
    # A database token wins over an env token with the same secret, so an admin
    # can widen or narrow the scopes of an existing env secret in the UI.
    database = _database_token(provided)
    match = None
    for name, expected, scopes in configured_tokens():
        # Compare against every token so timing does not reveal which one matched.
        if provided and compare_digest(provided, expected) and match is None:
            match = (name, scopes)
    return database or match


def _request_rate_limited(principal: str) -> bool:
    limit = int(current_app.config.get("MUSIC_API_RATE_LIMIT_PER_MINUTE", 120) or 0)
    if limit <= 0:
        return False
    now = time.time()
    recent = [ts for ts in _REQUESTS.get(principal, []) if now - ts < 60]
    if len(recent) >= limit:
        _REQUESTS[principal] = recent
        return True
    recent.append(now)
    _REQUESTS[principal] = recent
    return False


def _authenticate(scope: str, *, allow_session: bool = False):
    """Return ``None`` when the caller holds ``scope``, otherwise an error response."""
    if allow_session and current_user.is_authenticated:
        g.music_api_principal = "session"
        principal = f"session:{current_user.get_id()}"
    else:
        tokens = configured_tokens()
        if (not any(scope in scopes for _, _, scopes in tokens)
                and not _database_has_scope(scope)):
            return _error("Music API token is not configured.", "not_configured", 503)
        key = f"music-api:{_client_id()}"
        max_attempts = current_app.config.get("AUTOMATION_RATE_LIMIT_ATTEMPTS", 10)
        window = current_app.config.get("AUTOMATION_RATE_LIMIT_WINDOW_SECONDS", 300)
        if max_attempts > 0 and len(_recent_failures(key, window)) >= max_attempts:
            return _error("Too many authentication attempts.", "rate_limited", 429,
                          Retry_After=str(window))
        match = _match_token(_bearer())
        if match is None:
            _AUTH_FAILURES.setdefault(key, []).append(time.time())
            return _error("Unauthorized.", "unauthorized", 401, WWW_Authenticate="Bearer")
        _AUTH_FAILURES.pop(key, None)
        name, scopes = match
        if scope not in scopes:
            return _error(f"Token lacks the {scope} scope.", "insufficient_scope", 403,
                          WWW_Authenticate=f'Bearer error="insufficient_scope", scope="{scope}"')
        g.music_api_principal = "token"
        principal = f"token:{name}"
    if _request_rate_limited(principal):
        return _error("Rate limit exceeded.", "rate_limited", 429, Retry_After="60")
    return None


def token_required(scope: str):
    """Require a bearer token that holds ``scope``."""
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            failure = _authenticate(scope)
            if failure is not None:
                return failure
            try:
                return view(*args, **kwargs)
            except MusicApiError as exc:
                return _error(str(exc), exc.code, exc.status)
        return wrapper
    return decorator


def _with_version_header(response):
    response.headers["X-Music-API-Version"] = music_api.API_VERSION
    return response


api_v1_bp.after_request(_with_version_header)


@api_v1_bp.route("", methods=["GET"])
@api_v1_bp.route("/", methods=["GET"])
def index():
    """Unauthenticated discovery document with the contract version."""
    return jsonify({
        "api_version": music_api.API_VERSION,
        "docs": "https://quizzicalbeats.readthedocs.io/en/latest/developer-guide/music-api-v1/",
        "endpoints": {
            "search_songs": "GET /api/v1/songs?q=",
            "catalog": "GET /api/v1/catalog?scope=all|sent_rounds&cursor=&limit=",
            "build_round": "POST /api/v1/rounds",
            "get_round": "GET /api/v1/rounds/{id}",
            "round_playlist": "GET /api/v1/rounds/{id}/playlist",
            "round_audio": "GET /api/v1/rounds/{id}/audio (own use only)",
            "generate_round_audio": "POST /api/v1/rounds/{id}/audio",
            "openapi": "GET /api/v1/openapi.json",
        },
    })


@api_v1_bp.route("/openapi.json", methods=["GET"])
def openapi():
    """Unauthenticated OpenAPI 3.1 document for this contract."""
    return jsonify(music_api.openapi_document())


@api_v1_bp.route("/songs", methods=["GET"])
@token_required("songs:read")
def search_songs():
    """Search songs (``SongSearchResult``)."""
    tags = [tag for tag in request.args.getlist("tag") if tag.strip()]
    return jsonify(music_api.search_songs(
        request.args.get("q"),
        artist=request.args.get("artist"),
        title=request.args.get("title"),
        year_min=request.args.get("year_min", type=int),
        year_max=request.args.get("year_max", type=int),
        tags=tags or None,
        limit=request.args.get("limit"),
        offset=request.args.get("offset"),
    ))


@api_v1_bp.route("/catalog", methods=["GET"])
@token_required("songs:read")
def catalog():
    """Paginated catalog export with ETag/If-None-Match support (``CatalogPage``)."""
    payload = music_api.catalog_page(
        scope=request.args.get("scope", "all"),
        cursor=request.args.get("cursor"),
        limit=request.args.get("limit"),
    )
    etag = music_api.payload_etag(payload)
    cache_headers = {"ETag": etag, "Cache-Control": "private, max-age=300"}
    if etag in [tag.strip() for tag in request.headers.get("If-None-Match", "").split(",")]:
        response = current_app.response_class(status=304)
        response.headers.update(cache_headers)
        return response
    response = jsonify(payload)
    response.headers.update(cache_headers)
    return response


@api_v1_bp.route("/rounds", methods=["POST"])
@token_required("rounds:write")
def build_round():
    """Build and persist a music round (``MusicRound``)."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise MusicApiError("Request body must be a JSON object.")
    result = music_api.build_round(
        name=body.get("name"),
        round_type=body.get("round_type", "random"),
        count=body.get("count", 8),
        criteria=body.get("criteria"),
        song_ids=body.get("song_ids"),
    )
    response = jsonify(result)
    response.status_code = 201
    response.headers["Location"] = f"/api/v1/rounds/{result['round']['id']}"
    return response


@api_v1_bp.route("/rounds/<int:round_id>", methods=["GET"])
@token_required("songs:read")
def get_round(round_id: int):
    """Return one round with ordered tracks and playlist links."""
    return jsonify(music_api.get_round(round_id))


@api_v1_bp.route("/rounds/<int:round_id>/playlist", methods=["GET"])
@token_required("songs:read")
def round_playlist(round_id: int):
    """Return exported streaming playlist links and per-track links."""
    return jsonify(music_api.get_round_playlist(round_id))


@api_v1_bp.route("/rounds/<int:round_id>/audio", methods=["POST"])
@token_required("rounds:write")
def generate_round_audio(round_id: int):
    """Start generating the snippet MP3 (202), or report that it exists (200)."""
    body = request.get_json(silent=True) or {}
    force = isinstance(body, dict) and body.get("force") is True
    result = music_api.start_round_audio(round_id, force=force)
    response = jsonify({"api_version": music_api.API_VERSION, **result})
    response.status_code = 202 if result["status"] == "generating" else 200
    response.headers["Location"] = f"/api/v1/rounds/{round_id}/audio"
    return response


@api_v1_bp.route("/rounds/<int:round_id>/audio", methods=["GET"])
def round_audio(round_id: int):
    """Stream the generated snippet MP3 for authenticated own use only."""
    failure = _authenticate("audio:read", allow_session=True)
    if failure is not None:
        return failure
    try:
        if g.music_api_principal == "session":
            from musicround.models import Round
            from musicround.routes.rounds import _can_view_round
            round_obj = Round.query.get(round_id)
            if round_obj is None or not _can_view_round(round_obj):
                raise MusicApiError("Round not found.", code="not_found", status=404)
        path = music_api.round_audio_path(round_id)
    except MusicApiError as exc:
        return _error(str(exc), exc.code, exc.status)
    response = send_file(path, mimetype="audio/mpeg", as_attachment=False,
                         download_name=f"round_{round_id}.mp3")
    response.headers["Cache-Control"] = "private, no-store"
    return response
