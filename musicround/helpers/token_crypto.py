"""Transparent at-rest encryption for stored OAuth tokens.

OAuth access/refresh tokens (Spotify, Google, Authentik, Dropbox) are stored
in ``User`` columns that use :class:`EncryptedToken`.  Values are encrypted
with Fernet before they reach the database and decrypted when loaded, so
application code keeps reading and assigning plain strings.

Key material follows the existing Deezer token encryption:

* ``OAUTH_TOKEN_ENCRYPTION_KEY`` (a Fernet key) when configured, otherwise
* a key derived from ``SECRET_KEY`` (SHA-256, urlsafe base64).

The ``SECRET_KEY``-derived key is always kept as a decryption fallback, so
introducing ``OAUTH_TOKEN_ENCRYPTION_KEY`` later does not orphan tokens that
were encrypted before it existed.

Compatibility rules:

* Ciphertext carries the ``enc:v1:`` prefix.  Values without the prefix are
  legacy plaintext rows and are returned unchanged, so existing users keep
  working.  They are encrypted the next time they are written (and by the
  ``encrypt_oauth_tokens`` startup migration).
* If no key is available, writes fall back to plaintext and encrypted reads
  return ``None`` (treated as "not connected"; the user can reconnect).
  Neither case raises, so login is never broken by key problems.
"""

from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy.types import Text, TypeDecorator

logger = logging.getLogger(__name__)

ENCRYPTED_PREFIX = "enc:v1:"

# User columns holding OAuth tokens that must be encrypted at rest.
OAUTH_TOKEN_COLUMNS = (
    "spotify_token",
    "spotify_refresh_token",
    "google_token",
    "google_refresh_token",
    "authentik_token",
    "authentik_refresh_token",
    "dropbox_token",
    "dropbox_refresh_token",
)


class TokenEncryptionError(RuntimeError):
    """Raised when token encryption is not configured."""


def derive_fernet_key(secret) -> bytes:
    """Derive a Fernet key from an arbitrary secret (same scheme as Deezer)."""
    return base64.urlsafe_b64encode(hashlib.sha256(str(secret).encode()).digest())


def _as_bytes(value) -> bytes:
    return value.encode() if isinstance(value, str) else value


def build_token_fernet(configured_key=None, secret_key=None):
    """Return a MultiFernet for the configured key and/or SECRET_KEY fallback.

    Encryption always uses the first key.  Raises TokenEncryptionError when no
    usable key exists.
    """
    fernets = []
    if configured_key:
        try:
            fernets.append(Fernet(_as_bytes(configured_key)))
        except (ValueError, TypeError):
            logger.error(
                "OAUTH_TOKEN_ENCRYPTION_KEY is not a valid Fernet key; "
                "falling back to the SECRET_KEY-derived key."
            )
    if secret_key:
        fernets.append(Fernet(derive_fernet_key(secret_key)))
    if not fernets:
        raise TokenEncryptionError("OAuth token encryption is not configured.")
    return MultiFernet(fernets)


def _current_fernet():
    """Return the app's token MultiFernet, or None when unavailable."""
    try:
        from flask import current_app

        config = current_app.config
    except RuntimeError:  # outside an application context
        return None
    try:
        return build_token_fernet(
            config.get("OAUTH_TOKEN_ENCRYPTION_KEY"),
            config.get("SECRET_KEY"),
        )
    except TokenEncryptionError:
        return None


def is_encrypted_token(value) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def encrypt_token(value, fernet=None):
    """Encrypt a token for storage. Already-encrypted and empty values pass through."""
    if value is None or value == "":
        return value
    value = str(value)
    if is_encrypted_token(value):
        return value
    fernet = fernet or _current_fernet()
    if fernet is None:
        logger.warning("OAuth token encryption key unavailable; storing token unencrypted.")
        return value
    return ENCRYPTED_PREFIX + fernet.encrypt(value.encode()).decode()


def decrypt_token(value, fernet=None):
    """Decrypt a stored token. Legacy plaintext values are returned unchanged."""
    if not is_encrypted_token(value):
        return value
    fernet = fernet or _current_fernet()
    if fernet is None:
        logger.warning("OAuth token encryption key unavailable; cannot decrypt stored token.")
        return None
    try:
        return fernet.decrypt(value[len(ENCRYPTED_PREFIX):].encode()).decode()
    except (InvalidToken, UnicodeDecodeError, ValueError):
        logger.warning(
            "Stored OAuth token could not be decrypted (key changed?); "
            "treating it as disconnected."
        )
        return None


class EncryptedToken(TypeDecorator):
    """Text column that transparently encrypts OAuth tokens at rest."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt_token(value)

    def process_result_value(self, value, dialect):
        return decrypt_token(value)


def encrypt_legacy_oauth_tokens(connection, fernet=None) -> int:
    """Encrypt plaintext OAuth tokens left in the ``user`` table.

    Works on raw column values (bypassing the TypeDecorator) and is
    idempotent.  Returns the number of rows updated.  Rows are only touched
    when a key is available, so nothing is lost if encryption is unconfigured.
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    fernet = fernet or _current_fernet()
    if fernet is None:
        logger.warning("Skipping OAuth token encryption backfill: no encryption key available.")
        return 0

    inspector = sa_inspect(connection)
    if "user" not in inspector.get_table_names():
        return 0
    existing = {column["name"] for column in inspector.get_columns("user")}
    columns = [name for name in OAUTH_TOKEN_COLUMNS if name in existing]
    if not columns:
        return 0

    quote = connection.dialect.identifier_preparer.quote
    table = quote("user")
    select_sql = text(
        f"SELECT id, {', '.join(quote(c) for c in columns)} FROM {table}"
    )
    updated = 0
    for row in connection.execute(select_sql).mappings().all():
        changes = {
            column: encrypt_token(row[column], fernet)
            for column in columns
            if row[column] and not is_encrypted_token(row[column])
        }
        if not changes:
            continue
        assignments = ", ".join(f"{quote(c)} = :{c}" for c in changes)
        connection.execute(
            text(f"UPDATE {table} SET {assignments} WHERE id = :row_id"),
            {**changes, "row_id": row["id"]},
        )
        updated += 1
    return updated
