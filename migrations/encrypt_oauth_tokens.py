"""Encrypt legacy plaintext OAuth tokens stored on the user table.

Idempotent: only values without the ``enc:v1:`` prefix are rewritten. No
schema change is needed because the token columns are already TEXT.
"""

import logging

logger = logging.getLogger(__name__)


def run_migration():
    """Encrypt plaintext OAuth tokens in place.

    Returns:
        True when rows were encrypted, None when nothing needed changing,
        False on error.
    """
    from musicround import db
    from musicround.helpers.token_crypto import encrypt_legacy_oauth_tokens

    try:
        with db.engine.begin() as conn:
            updated = encrypt_legacy_oauth_tokens(conn)
    except Exception as exc:  # pragma: no cover - logged and reported to the runner
        logger.error("Encrypting legacy OAuth tokens failed: %s", type(exc).__name__)
        return False
    if updated:
        logger.info("Encrypted legacy OAuth tokens for %d user(s)", updated)
        return True
    return None
