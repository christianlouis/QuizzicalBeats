"""Tests for the native database backup freshness check."""
import io
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from musicround.helpers.backup_helper import backup_readiness_report
from musicround.helpers.database_backup_status import external_database_backup_status

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
BASE = "postgresql/qb-ha/base/"
CLIENT = "musicround.helpers.database_backup_status._backup_s3_client"


class FakeS3:
    """Minimal S3 stand-in holding backup.info bodies by backup id."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, backups):
        self.backups = backups

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix, Delimiter):
        assert (Bucket, Prefix, Delimiter) == ("artifacts", BASE, "/")
        # One folder per page, so pagination is covered too.
        yield {}
        for backup_id in self.backups:
            yield {"CommonPrefixes": [{"Prefix": f"{BASE}{backup_id}/"}]}

    def get_object(self, Bucket, Key):
        entry = self.backups[Key[len(BASE):].split("/")[0]]
        if entry is None:
            raise self.exceptions.NoSuchKey()
        status, modified = entry
        body = f"backup_label=None\nstatus={status}\nversion=170006\n"
        return {"Body": io.BytesIO(body.encode()), "LastModified": modified}


@pytest.fixture
def managed(app):
    app.config.update(
        SQLALCHEMY_DATABASE_URI="postgresql://qb:redaction-fixture@pg.example/qb",
        DATABASE_BACKEND="postgresql",
        DATABASE_BACKUP_S3_PREFIX="/postgresql/qb-ha/",
        DATABASE_BACKUP_MAX_AGE_HOURS=36,
        ROUND_ARTIFACT_S3_BUCKET="artifacts",
    )
    with app.app_context():
        yield app


def test_not_configured_does_not_touch_storage(managed):
    managed.config["DATABASE_BACKUP_S3_PREFIX"] = ""
    with patch(CLIENT) as client:
        status = external_database_backup_status(NOW)
    assert status["configured"] is False
    client.assert_not_called()


def test_newest_completed_backup_wins_over_unfinished_ones(managed):
    backups = {
        "20261226T020001": ("DONE", NOW - timedelta(hours=54)),
        "20261228T020001": ("DONE", NOW - timedelta(hours=6)),
        "20261228T030001": ("FAILED", NOW - timedelta(hours=5)),
        "20261228T040001": None,
    }
    with patch(CLIENT, return_value=FakeS3(backups)):
        status = external_database_backup_status(NOW)
    assert status["ok"] is True
    assert status["latest_backup"] == "20261228T020001"
    assert status["error"] is None


@pytest.mark.parametrize(
    "backups, expected",
    [
        ({}, "No completed database backup"),
        ({"20261228T020001": ("STARTED", NOW)}, "No completed database backup"),
        ({"20261226T020001": ("DONE", NOW - timedelta(hours=37))}, "older than 36 hours"),
    ],
)
def test_missing_or_stale_backup_is_reported(managed, backups, expected):
    with patch(CLIENT, return_value=FakeS3(backups)):
        status = external_database_backup_status(NOW)
    assert status["ok"] is False
    assert expected in status["error"]


def test_readiness_is_ok_with_a_current_native_backup(managed):
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    with patch(CLIENT, return_value=FakeS3({"20261228T020001": ("DONE", recent)})):
        report = backup_readiness_report()
    assert report["ok"] is True
    assert report["issues"] == []
    assert report["application_backup_supported"] is False
    assert report["recommended_scheduler_command"] is None
    assert report["next_action"] == "native database backups are current"
    assert report["database_backup"]["external_backup"]["latest_backup"] == "20261228T020001"
    json.dumps(report)


def test_readiness_reports_storage_errors_without_details(managed):
    with patch(CLIENT, side_effect=RuntimeError("secret-endpoint")):
        report = backup_readiness_report()
    assert report["ok"] is False
    assert [issue["code"] for issue in report["issues"]] == [
        "managed_database_backup_not_current"
    ]
    assert "secret-endpoint" not in json.dumps(report)
    assert "redaction-fixture" not in json.dumps(report)
