"""Tests for at-rest encryption of stored OAuth tokens."""
import os
import sqlite3
import zipfile

from cryptography.fernet import Fernet
from sqlalchemy import text

from musicround.helpers.token_crypto import (
    ENCRYPTED_PREFIX,
    OAUTH_TOKEN_COLUMNS,
    build_token_fernet,
    decrypt_token,
    encrypt_legacy_oauth_tokens,
    encrypt_token,
)
from musicround.models import User, db


def _raw_tokens(user_id):
    columns = ", ".join(OAUTH_TOKEN_COLUMNS)
    row = db.session.execute(
        text(f'SELECT {columns} FROM "user" WHERE id = :id'), {"id": user_id}
    ).mappings().one()
    return dict(row)


def _make_user(username="tokenuser", **tokens):
    user = User(username=username, email=f"{username}@example.com", **tokens)
    db.session.add(user)
    db.session.commit()
    return user.id


def test_tokens_are_encrypted_in_database_and_decrypted_on_read(app):
    with app.app_context():
        values = {column: f"secret-{column}-value" for column in OAUTH_TOKEN_COLUMNS}
        user_id = _make_user(**values)

        raw = _raw_tokens(user_id)
        for column, plaintext in values.items():
            assert raw[column].startswith(ENCRYPTED_PREFIX)
            assert plaintext not in raw[column]

        db.session.expire_all()
        user = db.session.get(User, user_id)
        for column, plaintext in values.items():
            assert getattr(user, column) == plaintext


def test_none_and_updates_round_trip(app):
    with app.app_context():
        user_id = _make_user(spotify_token=None)
        assert _raw_tokens(user_id)["spotify_token"] is None

        user = db.session.get(User, user_id)
        user.spotify_token = "rotated-access-token"
        db.session.commit()
        db.session.expire_all()
        assert db.session.get(User, user_id).spotify_token == "rotated-access-token"
        assert _raw_tokens(user_id)["spotify_token"].startswith(ENCRYPTED_PREFIX)

        user = db.session.get(User, user_id)
        user.spotify_token = None
        db.session.commit()
        assert _raw_tokens(user_id)["spotify_token"] is None


def test_legacy_plaintext_values_remain_readable_and_are_reencrypted_on_write(app):
    with app.app_context():
        user_id = _make_user()
        db.session.execute(
            text('UPDATE "user" SET dropbox_token = :t, google_refresh_token = :r WHERE id = :id'),
            {"t": "legacy-plain-dropbox", "r": "legacy-plain-refresh", "id": user_id},
        )
        db.session.commit()
        db.session.expire_all()

        user = db.session.get(User, user_id)
        assert user.dropbox_token == "legacy-plain-dropbox"
        assert user.google_refresh_token == "legacy-plain-refresh"

        user.dropbox_token = "new-dropbox-token"
        db.session.commit()
        raw = _raw_tokens(user_id)
        assert raw["dropbox_token"].startswith(ENCRYPTED_PREFIX)
        # Untouched legacy column stays readable as-is until it is written.
        assert raw["google_refresh_token"] == "legacy-plain-refresh"


def test_backfill_encrypts_legacy_rows_idempotently(app):
    with app.app_context():
        user_id = _make_user()
        db.session.execute(
            text('UPDATE "user" SET spotify_refresh_token = :t WHERE id = :id'),
            {"t": "legacy-refresh", "id": user_id},
        )
        db.session.commit()

        with db.engine.begin() as conn:
            assert encrypt_legacy_oauth_tokens(conn) == 1
        with db.engine.begin() as conn:
            assert encrypt_legacy_oauth_tokens(conn) == 0

        raw = _raw_tokens(user_id)
        assert raw["spotify_refresh_token"].startswith(ENCRYPTED_PREFIX)
        db.session.expire_all()
        assert db.session.get(User, user_id).spotify_refresh_token == "legacy-refresh"


def test_startup_migration_encrypts_legacy_rows(app):
    import importlib.util

    path = os.path.join(os.path.dirname(__file__), "..", "migrations", "encrypt_oauth_tokens.py")
    spec = importlib.util.spec_from_file_location("encrypt_oauth_tokens", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with app.app_context():
        user_id = _make_user()
        db.session.execute(
            text('UPDATE "user" SET authentik_token = :t WHERE id = :id'),
            {"t": "legacy-authentik", "id": user_id},
        )
        db.session.commit()

        assert module.run_migration() is True
        assert module.run_migration() is None
        assert _raw_tokens(user_id)["authentik_token"].startswith(ENCRYPTED_PREFIX)


def test_wrong_key_reads_as_disconnected_instead_of_raising(app):
    with app.app_context():
        user_id = _make_user(spotify_token="token-under-old-key")
        app.config["SECRET_KEY"] = "a-completely-different-secret"
        db.session.expire_all()
        user = db.session.get(User, user_id)
        assert user.spotify_token is None


def test_configured_key_keeps_secret_key_tokens_readable(app):
    with app.app_context():
        user_id = _make_user(google_token="encrypted-with-secret-key")
        app.config["OAUTH_TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
        db.session.expire_all()
        user = db.session.get(User, user_id)
        assert user.google_token == "encrypted-with-secret-key"

        user.google_token = "encrypted-with-configured-key"
        db.session.commit()
        app.config["OAUTH_TOKEN_ENCRYPTION_KEY"] = ""
        db.session.expire_all()
        # Without the configured key that new value can no longer be decrypted.
        assert db.session.get(User, user_id).google_token is None


def test_invalid_configured_key_falls_back_to_secret_key():
    fernet = build_token_fernet("not-a-fernet-key", "secret")
    stored = encrypt_token("abc", fernet)
    assert decrypt_token(stored, build_token_fernet(None, "secret")) == "abc"


def test_missing_key_outside_app_context_does_not_raise():
    assert encrypt_token("plain") == "plain"
    assert decrypt_token(ENCRYPTED_PREFIX + "garbage") is None
    assert decrypt_token("legacy") == "legacy"


def test_backup_archive_contains_no_plaintext_tokens(app, monkeypatch, tmp_path):
    from musicround.helpers import backup_helper

    with app.app_context():
        user_id = _make_user(spotify_token="already-encrypted-token")
        db.session.execute(
            text('UPDATE "user" SET dropbox_refresh_token = :t WHERE id = :id'),
            {"t": "legacy-plaintext-dropbox-refresh", "id": user_id},
        )
        db.session.commit()

        monkeypatch.setattr(backup_helper, "backup_dir", lambda: str(tmp_path))
        result = backup_helper.create_backup("token-test", include_mp3s=False, include_config=False)
        assert result["status"] == "success", result

        with zipfile.ZipFile(tmp_path / "token-test.zip") as zipf:
            member = next(name for name in zipf.namelist() if name.endswith(".db"))
            zipf.extract(member, tmp_path / "extract")
        connection = sqlite3.connect(tmp_path / "extract" / member)
        stored = connection.execute(
            'SELECT spotify_token, dropbox_refresh_token FROM "user" WHERE id = ?', (user_id,)
        ).fetchone()
        connection.close()
        db_bytes = (tmp_path / "extract" / member).read_bytes()

        assert all(value.startswith(ENCRYPTED_PREFIX) for value in stored)
        assert b"legacy-plaintext-dropbox-refresh" not in db_bytes
        assert b"already-encrypted-token" not in db_bytes
        # Live database is left alone by the backup scrub.
        assert _raw_tokens(user_id)["dropbox_refresh_token"] == "legacy-plaintext-dropbox-refresh"
        # Values in the backup stay decryptable with the app key.
        assert decrypt_token(stored[1]) == "legacy-plaintext-dropbox-refresh"
