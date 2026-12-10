"""Add public-playlist columns to rounds and their streaming playlists."""

import logging

from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)

_COLUMNS = {
    "round": {
        "playlist_title": "VARCHAR(100)",
        "playlist_public_after": "TIMESTAMP",
    },
    "round_playlist": {
        "is_public": "BOOLEAN DEFAULT FALSE NOT NULL",
        "synced_songs": "TEXT",
        "synced_title": "VARCHAR(100)",
        "last_error": "VARCHAR(300)",
        "last_attempt_at": "TIMESTAMP",
    },
}


def run_migration():
    """Add the columns that are missing; True when something changed, None otherwise."""
    try:
        from musicround import db

        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        changes_made = False
        with db.engine.connect() as conn:
            preparer = conn.dialect.identifier_preparer
            for table, columns in _COLUMNS.items():
                if table not in tables:
                    logger.info("Skipping playlist publishing columns: %s table is missing", table)
                    continue
                existing = {column["name"] for column in inspector.get_columns(table)}
                for name, column_type in columns.items():
                    if name not in existing:
                        conn.execute(text(
                            f"ALTER TABLE {preparer.quote(table)} ADD COLUMN {name} {column_type}"
                        ))
                        changes_made = True
            if changes_made:
                conn.commit()
        return True if changes_made else None
    except Exception as exc:  # pragma: no cover - logged for the startup migration runner
        logger.error("Playlist publishing migration failed: %s", exc)
        return False
