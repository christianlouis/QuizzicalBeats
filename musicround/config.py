import os
from dotenv import load_dotenv
from datetime import timedelta

from musicround.helpers.database_config import bool_from_config

# Load environment variables from .env file
load_dotenv()

# Get the base directory of the application
basedir = os.path.abspath(os.path.dirname(__file__))


def _int_from_env(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float_from_env(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


class Config:
    # Debug settings
    DEBUG = os.getenv("DEBUG", "False") == "True"
    DEBUG2 = os.getenv("DEBUG2", "False") == "True"
    SECRET_KEY = os.getenv('SECRET_KEY')
    if not SECRET_KEY:
        raise ValueError("SECRET_KEY environment variable must be set. Generate a secure key with: python -c 'import secrets; print(secrets.token_hex(32))'")
    
    # API Keys
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    DEEPL_API_KEY = os.getenv("DEEPL_API_KEY")
    MEANINGCLOUD_API_KEY = os.getenv("MEANINGCLOUD_API_KEY")
    LASTFM_API_KEY = os.getenv("LASTFM_API_KEY")
    SETLISTFM_API_KEY = os.getenv("SETLISTFM_API_KEY")
    ACRCLOUD_TOKEN = os.getenv("ACRCLOUD_TOKEN")
    ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
    OPENAI_URL = os.getenv("OPENAI_URL", "https://api.openai.com/v1")
    OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    OPENAI_SEARCH_MODEL = os.getenv("OPENAI_SEARCH_MODEL", "gpt-4o-mini-search")
    
    SQLALCHEMY_DATABASE_URI = os.environ.get('SQLALCHEMY_DATABASE_URI')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    DATABASE_REQUIRE_MANAGED = bool_from_config(os.getenv("DATABASE_REQUIRE_MANAGED", "False"))

    
    # Spotify API credentials    
    SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
    SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
    SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI")
    # Spotify Developer Terms (effective 2027-01-07): QB runs in the Personal
    # tier for its owner only. Request just what QB uses: reading playlists for
    # import, writing the per-round playlist (private first, public once played)
    # and the e-mail address for login matching. Never add listening-history or
    # library scopes without a concrete feature.
    SPOTIFY_SCOPE = os.getenv(
        "SPOTIFY_SCOPE",
        "playlist-read-private playlist-read-collaborative playlist-modify-private "
        "playlist-modify-public user-read-email",
    )
    # Per-round Spotify playlists: background sync and when they turn public.
    ROUND_PLAYLIST_AUTO_SYNC = os.getenv("ROUND_PLAYLIST_AUTO_SYNC", "true")
    ROUND_PLAYLIST_SYNC_INTERVAL = int(os.getenv("ROUND_PLAYLIST_SYNC_INTERVAL", "600"))
    ROUND_PLAYLIST_SYNC_BATCH = int(os.getenv("ROUND_PLAYLIST_SYNC_BATCH", "5"))
    ROUND_PLAYLIST_PUBLIC_AFTER_DAYS = int(os.getenv("ROUND_PLAYLIST_PUBLIC_AFTER_DAYS", "14"))
    
    # Deezer API credentials
    DEEZER_APP_ID = os.getenv("DEEZER_APP_ID", "")
    DEEZER_APP_SECRET = os.getenv("DEEZER_APP_SECRET", "")
    DEEZER_REDIRECT_URI = os.getenv("DEEZER_REDIRECT_URI")
    DEEZER_TOKEN_ENCRYPTION_KEY = os.getenv("DEEZER_TOKEN_ENCRYPTION_KEY", "")

    # Optional Fernet key for encrypting stored OAuth tokens (Spotify, Google,
    # Authentik, Dropbox). Falls back to a key derived from SECRET_KEY.
    OAUTH_TOKEN_ENCRYPTION_KEY = os.getenv("OAUTH_TOKEN_ENCRYPTION_KEY", "")
    
    # Google OAuth credentials
    GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
    
    # Authentik OAuth credentials
    AUTHENTIK_CLIENT_ID = os.getenv("AUTHENTIK_CLIENT_ID", "")
    AUTHENTIK_CLIENT_SECRET = os.getenv("AUTHENTIK_CLIENT_SECRET", "")
    AUTHENTIK_METADATA_URL = os.getenv("AUTHENTIK_METADATA_URL", "")
    
    # Dropbox OAuth credentials
    DROPBOX_APP_KEY = os.getenv("DROPBOX_APP_KEY", "")
    DROPBOX_APP_SECRET = os.getenv("DROPBOX_APP_SECRET", "")
    DROPBOX_REDIRECT_URI = os.getenv("DROPBOX_REDIRECT_URI", "http://localhost:5000/users/dropbox/callback")
    
    MAIL_HOST = os.getenv("MAIL_HOST", "localhost")
    try:
        MAIL_PORT = int(os.getenv("MAIL_PORT", "25"))
    except (ValueError, TypeError):
        MAIL_PORT = 25
    MAIL_USE_TLS = os.getenv("MAIL_USE_TLS", "False") == "True"
    MAIL_USE_SSL = os.getenv("MAIL_USE_SSL", "False") == "True"
    MAIL_USERNAME = os.getenv("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.getenv("MAIL_PASSWORD", "")
    MAIL_SENDER = os.getenv("MAIL_SENDER", "quizzical-beats@example.com")
    MAIL_RECIPIENT = os.getenv("MAIL_RECIPIENT", "admin@example.com")
    EMAIL_VERIFICATION_REQUIRED = bool_from_config(
        os.getenv("EMAIL_VERIFICATION_REQUIRED", "False")
    )
    IMPORT_JOB_EMAIL_NOTIFICATIONS = bool_from_config(
        os.getenv("IMPORT_JOB_EMAIL_NOTIFICATIONS", "False")
    )

    # Round artifact storage. These directories must already exist and be
    # writable before MP3/PDF generation, export, scheduling, or delivery.
    DATA_DIR = os.getenv("DATA_DIR", "/data")
    ROUND_MP3_DIR = os.getenv("ROUND_MP3_DIR", "/data/rounds")
    ROUND_MP3_CLIP_SECONDS = float(os.getenv("ROUND_MP3_CLIP_SECONDS", "30"))
    # CBR bitrate for the single final encode of a round MP3 (e.g. 320k).
    ROUND_MP3_BITRATE = os.getenv("ROUND_MP3_BITRATE", "320k")
    # Preview sources for round MP3s, tried in order. Apple previews are AAC
    # at ~256 kbps; Deezer previews are 128 kbps MP3 and serve as fallback.
    ROUND_PREVIEW_SOURCES = os.getenv("ROUND_PREVIEW_SOURCES", "apple,deezer")
    APPLE_PREVIEW_COUNTRY = os.getenv("APPLE_PREVIEW_COUNTRY", "DE")
    NUMBER_AUDIO_TTS_SERVICE = os.getenv("NUMBER_AUDIO_TTS_SERVICE", "")
    ROUND_PDF_DIR = os.getenv("ROUND_PDF_DIR", "/data/pdfs")
    ROUND_PREVIEW_TARGET_DBFS = _float_from_env("ROUND_PREVIEW_TARGET_DBFS", -16.0)
    ROUND_PREVIEW_PEAK_DBFS = _float_from_env("ROUND_PREVIEW_PEAK_DBFS", -1.0)
    ROUND_PREVIEW_MAX_BOOST_DB = _float_from_env("ROUND_PREVIEW_MAX_BOOST_DB", 12.0)
    ROUND_ARTIFACT_STORAGE_BACKEND = os.getenv("ROUND_ARTIFACT_STORAGE_BACKEND", "filesystem")
    ROUND_ARTIFACT_CACHE_DIR = os.getenv("ROUND_ARTIFACT_CACHE_DIR", "/tmp/quizzicalbeats-artifacts")
    ROUND_ARTIFACT_S3_ENDPOINT_URL = os.getenv("ROUND_ARTIFACT_S3_ENDPOINT_URL", "")
    ROUND_ARTIFACT_S3_BUCKET = os.getenv("ROUND_ARTIFACT_S3_BUCKET", "")
    ROUND_ARTIFACT_S3_PREFIX = os.getenv("ROUND_ARTIFACT_S3_PREFIX", "round-artifacts")
    ROUND_ARTIFACT_S3_REGION = os.getenv("ROUND_ARTIFACT_S3_REGION", "")
    ROUND_ARTIFACT_S3_ACCESS_KEY_ID = os.getenv("ROUND_ARTIFACT_S3_ACCESS_KEY_ID", "")
    ROUND_ARTIFACT_S3_SECRET_ACCESS_KEY = os.getenv("ROUND_ARTIFACT_S3_SECRET_ACCESS_KEY", "")
    ROUND_ARTIFACT_S3_ADDRESSING_STYLE = os.getenv("ROUND_ARTIFACT_S3_ADDRESSING_STYLE", "auto")
    # Folder of the native PostgreSQL (barman/CloudNativePG) backups inside
    # ROUND_ARTIFACT_S3_BUCKET. When set, backup readiness checks their age.
    DATABASE_BACKUP_S3_PREFIX = os.getenv("DATABASE_BACKUP_S3_PREFIX", "")
    DATABASE_BACKUP_MAX_AGE_HOURS = _int_from_env("DATABASE_BACKUP_MAX_AGE_HOURS", 36)
    # Openmusic demo endpoint is the default discovery source. A local mirror is optional.
    OMDB_SERVER_URL = os.getenv("OMDB_SERVER_URL", "https://server.openmusic.app")
    OMDB_SERVER_TIMEOUT = _int_from_env("OMDB_SERVER_TIMEOUT", 10)
    OMDB_DATABASE_URL = os.getenv("OMDB_DATABASE_URL")
    OMDB_SCHEMA = os.getenv("OMDB_SCHEMA", "public")
    OMDB_TRACKS_TABLE = os.getenv("OMDB_TRACKS_TABLE", "tracks")
    OMDB_ALBUMS_TABLE = os.getenv("OMDB_ALBUMS_TABLE", "albums")
    OMDB_ARTISTS_TABLE = os.getenv("OMDB_ARTISTS_TABLE", "artists")
    OMDB_ARTIST_TRACKS_TABLE = os.getenv("OMDB_ARTIST_TRACKS_TABLE", "artist_track")
    APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Europe/Berlin")
    
    # Automation settings
    AUTOMATION_TOKEN = os.getenv("AUTOMATION_TOKEN")
    # Seconds the anonymous /healthz result is cached per process.
    HEALTHZ_CACHE_SECONDS = int(os.getenv("HEALTHZ_CACHE_SECONDS", "60"))
    if not AUTOMATION_TOKEN:
        raise ValueError("AUTOMATION_TOKEN environment variable must be set. Generate a secure token with: python -c 'import secrets; print(secrets.token_urlsafe(32))'")

    # Versioned music API (/api/v1) for external clients such as Quizarium.
    # MUSIC_API_TOKEN grants metadata access; if unset, MCP_BEARER_TOKEN is used
    # so the MCP and REST surfaces can share one secret. MUSIC_API_AUDIO_TOKEN is
    # a separate secret for snippet MP3 access (own use only); leave it unset to
    # allow audio only for logged-in Quizzical Beats users.
    MUSIC_API_TOKEN = os.getenv("MUSIC_API_TOKEN")
    MCP_BEARER_TOKEN = os.getenv("MCP_BEARER_TOKEN")
    MUSIC_API_AUDIO_TOKEN = os.getenv("MUSIC_API_AUDIO_TOKEN")
    # Read-only metadata token (songs:read only), e.g. for Quizarium's catalog sync.
    MUSIC_API_READ_TOKEN = os.getenv("MUSIC_API_READ_TOKEN")
    # Explicit scoped tokens, comma-separated "name|token|scope+scope" entries,
    # e.g. "quizarium|<secret>|songs:read+rounds:write". Scopes: songs:read,
    # rounds:write, audio:read. See docs/developer-guide/music-api-v1.md.
    MUSIC_API_TOKENS = os.getenv("MUSIC_API_TOKENS")
    MUSIC_API_RATE_LIMIT_PER_MINUTE = _int_from_env("MUSIC_API_RATE_LIMIT_PER_MINUTE", 120)
    MUSIC_API_TRUST_X_FORWARDED_FOR = os.getenv("MUSIC_API_TRUST_X_FORWARDED_FOR", "False") == "True"

    # Reverse proxy settings
    USE_HTTPS = os.getenv("USE_HTTPS", "False") == "True"  # Force HTTPS URL generation
    PREFERRED_URL_SCHEME = os.getenv("PREFERRED_URL_SCHEME", 'https' if USE_HTTPS else 'http')
    # Public base URL for links in mails sent outside a request (cron jobs).
    PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL")
    # Raw attachment budget per mail; larger files go out as a download link.
    MAIL_MAX_ATTACHMENT_BYTES = int(os.getenv("MAIL_MAX_ATTACHMENT_BYTES", str(7 * 1024 * 1024)))

    # Session and remember-cookie security defaults
    SESSION_COOKIE_SECURE = USE_HTTPS
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
    REMEMBER_COOKIE_SECURE = USE_HTTPS
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = os.getenv("REMEMBER_COOKIE_SAMESITE", "Lax")
    try:
        PERMANENT_SESSION_LIFETIME = timedelta(
            hours=int(os.getenv("PERMANENT_SESSION_LIFETIME_HOURS", "12"))
        )
    except (TypeError, ValueError):
        PERMANENT_SESSION_LIFETIME = timedelta(hours=12)

    SECURITY_HEADERS_ENABLED = bool_from_config(os.getenv("SECURITY_HEADERS_ENABLED", "True"))
    SECURITY_HSTS_ENABLED = bool_from_config(os.getenv("SECURITY_HSTS_ENABLED", "True"))
    SECURITY_HSTS_MAX_AGE = _int_from_env("SECURITY_HSTS_MAX_AGE", 31536000)
    SECURITY_HSTS_INCLUDE_SUBDOMAINS = bool_from_config(
        os.getenv("SECURITY_HSTS_INCLUDE_SUBDOMAINS", "False")
    )
    SECURITY_FRAME_OPTIONS = os.getenv("SECURITY_FRAME_OPTIONS", "DENY")
    SECURITY_REFERRER_POLICY = os.getenv(
        "SECURITY_REFERRER_POLICY",
        "strict-origin-when-cross-origin",
    )
    SECURITY_PERMISSIONS_POLICY = os.getenv(
        "SECURITY_PERMISSIONS_POLICY",
        "camera=(), microphone=(), geolocation=()",
    )
    RESPONSE_COMPRESSION_ENABLED = bool_from_config(os.getenv("RESPONSE_COMPRESSION_ENABLED", "True"))
    RESPONSE_COMPRESSION_MIN_BYTES = _int_from_env("RESPONSE_COMPRESSION_MIN_BYTES", 1024)
    RESPONSE_COMPRESSION_MIMETYPES = os.getenv(
        "RESPONSE_COMPRESSION_MIMETYPES",
        ",".join(
            [
                "application/javascript",
                "application/json",
                "application/manifest+json",
                "application/xml",
                "image/svg+xml",
                "text/css",
                "text/csv",
                "text/html",
                "text/javascript",
                "text/plain",
                "text/xml",
            ]
        ),
    )
    STATIC_ASSET_CACHE_ENABLED = bool_from_config(os.getenv("STATIC_ASSET_CACHE_ENABLED", "True"))
    STATIC_ASSET_CACHE_SECONDS = _int_from_env("STATIC_ASSET_CACHE_SECONDS", 86400)

    # Minimal in-app authentication throttles. These are per-process safety nets,
    # not a replacement for edge/WAF rate limiting.
    LOGIN_RATE_LIMIT_ATTEMPTS = _int_from_env("LOGIN_RATE_LIMIT_ATTEMPTS", 5)
    LOGIN_RATE_LIMIT_WINDOW_SECONDS = _int_from_env("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 900)
    AUTOMATION_RATE_LIMIT_ATTEMPTS = _int_from_env("AUTOMATION_RATE_LIMIT_ATTEMPTS", 10)
    AUTOMATION_RATE_LIMIT_WINDOW_SECONDS = _int_from_env("AUTOMATION_RATE_LIMIT_WINDOW_SECONDS", 300)
    # Admin invitations: default lifetime and throttle for invalid invite tokens.
    INVITE_EXPIRY_DAYS = _int_from_env("INVITE_EXPIRY_DAYS", 7)
    INVITE_RATE_LIMIT_ATTEMPTS = _int_from_env("INVITE_RATE_LIMIT_ATTEMPTS", 10)
    INVITE_RATE_LIMIT_WINDOW_SECONDS = _int_from_env("INVITE_RATE_LIMIT_WINDOW_SECONDS", 900)
    
    # Static OAuth URL configuration (for production environments)
    STATIC_OAUTH_URLS = os.getenv("STATIC_OAUTH_URLS", "False") == "True"
    ENABLE_OAUTH_DEBUG = os.getenv("ENABLE_OAUTH_DEBUG", "False") == "True"
    # Default for the admin "Allow New User Registrations" setting (local and OAuth).
    # Closed by default; admins can open registrations in System Settings.
    ALLOW_SIGNUPS = os.getenv("ALLOW_SIGNUPS", "False").strip().lower() in ("1", "true", "yes")
    # Per-user rate limit for /api/friendly-error (LLM-backed error explanations).
    FRIENDLY_ERROR_RATE_LIMIT = _int_from_env("FRIENDLY_ERROR_RATE_LIMIT", 10)
    FRIENDLY_ERROR_RATE_WINDOW = _int_from_env("FRIENDLY_ERROR_RATE_WINDOW", 60)
    OAUTH_SPOTIFY_AUTH_URL = os.getenv("OAUTH_SPOTIFY_AUTH_URL")
    OAUTH_SPOTIFY_LINK_URL = os.getenv("OAUTH_SPOTIFY_LINK_URL")
    OAUTH_GOOGLE_URL = os.getenv("OAUTH_GOOGLE_URL")
    OAUTH_AUTHENTIK_URL = os.getenv("OAUTH_AUTHENTIK_URL")
    OAUTH_DROPBOX_URL = os.getenv("OAUTH_DROPBOX_URL")
