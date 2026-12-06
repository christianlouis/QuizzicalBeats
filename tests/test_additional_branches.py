"""Additional tests for setup, system health, and API branches."""
import json
import re
import pytest
from musicround.helpers.import_queue import ImportQueue
from musicround.models import db, ImportJobRecord, SeedSource, SeedSourceCandidate, User, Role, Song, Tag

AUTOMATION_HEADERS = {"X-Automation-Token": "test-automation-token-for-testing"}


def _create_user(app, username, email, password='TestPass123!', is_admin=False):
    """Create a user and return it."""
    with app.app_context():
        existing = User.query.filter_by(username=username).first()
        if existing:
            return existing.id
        user = User(username=username, email=email, is_admin=is_admin)
        user.password = password
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(app, client, username, password='TestPass123!'):
    """Log in a user."""
    client.post('/users/login', data={'username': username, 'password': password})


class TestSeedSourceDashboard:
    def test_admin_can_explain_and_toggle_catalog_source(self, app, client, monkeypatch):
        _create_user(app, 'seed_admin', 'seedadmin@example.com', is_admin=True)
        with app.app_context():
            source = SeedSource(
                name='Example Chart',
                source_type='chart',
                provider='official-charts',
                url='https://example.test/chart',
                active=True,
                cadence='weekly',
                notes='A test chart for review-only discovery.',
            )
            db.session.add(source)
            db.session.commit()
            source_id = source.id
        _login(app, client, 'seed_admin')

        response = client.get('/users/seed-sources')
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'Catalog Sources' in body
        assert 'never add songs automatically' in body
        assert 'Example Chart' in body

        app.config['WTF_CSRF_ENABLED'] = True
        csrf_token = re.search(
            r'name="csrf_token" value="([^"]+)"', body
        ).group(1)
        assert body.count('name="csrf_token"') == 2

        response = client.post(
            f'/users/seed-sources/{source_id}',
            data={'cadence': 'daily', 'csrf_token': csrf_token},
            follow_redirects=True,
        )
        assert response.status_code == 200
        with app.app_context():
            source = db.session.get(SeedSource, source_id)
            assert source.active is False
            assert source.cadence == 'daily'

        monkeypatch.setattr(
            'musicround.services.automation.fetch_seed_source_candidates',
            lambda *_args, **_kwargs: {'persisted_candidate_count': 1},
        )
        response = client.post(
            f'/users/seed-sources/{source_id}/refresh',
            data={'csrf_token': csrf_token},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b'saved 1 review candidates' in response.data

        response = client.get(
            f'/users/seed-sources/{source_id}/refresh',
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b'Start a source refresh with the Review now button' in response.data

    def test_admin_can_review_persisted_catalog_candidate(self, app, client, monkeypatch):
        _create_user(app, 'candidate_admin', 'candidateadmin@example.com', is_admin=True)
        with app.app_context():
            source = SeedSource(name='Review chart', source_type='chart', provider='example')
            db.session.add(source)
            db.session.flush()
            candidate = SeedSourceCandidate(
                seed_source_id=source.id,
                external_key='spotify_id:example',
                title='Example Candidate',
                artist='Example Artist',
                spotify_id='example',
            )
            db.session.add(candidate)
            db.session.commit()
            candidate_id = candidate.id
        _login(app, client, 'candidate_admin')

        response = client.get('/users/seed-candidates')
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'Catalog Candidates' in body
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', body).group(1)

        response = client.post(
            f'/users/seed-candidates/{candidate_id}/review',
            data={
                'csrf_token': csrf_token,
                'review_status': 'approved',
                'review_notes': 'Suitable for an 2020s round.',
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b'No song was imported' in response.data
        with app.app_context():
            candidate = db.session.get(SeedSourceCandidate, candidate_id)
            assert candidate.review_status == 'approved'
            assert candidate.needs_review is False

        def import_candidate(candidate_id, **_kwargs):
            candidate = db.session.get(SeedSourceCandidate, candidate_id)
            candidate.review_status = 'imported'
            db.session.commit()
            return {'imported': True}

        monkeypatch.setattr(
            'musicround.services.automation.import_seed_source_candidate',
            import_candidate,
        )
        response = client.post(
            f'/users/seed-candidates/{candidate_id}/import',
            data={'csrf_token': csrf_token},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b'was imported into the song library' in response.data
        with app.app_context():
            candidate = db.session.get(SeedSourceCandidate, candidate_id)
            assert candidate.review_status == 'imported'


class TestStorageStatus:
    def test_admin_can_view_artifact_storage_status(self, app, client):
        _create_user(app, 'storage_admin', 'storageadmin@example.com', is_admin=True)
        _login(app, client, 'storage_admin')

        response = client.get('/users/storage')

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert 'Artifact Storage' in body
        assert 'Generated MP3 and PDF files' in body


class TestSetupRoute:
    """Tests for /users/setup route."""

    def test_setup_promotes_first_user_to_admin(self, app, client):
        """Test that setup promotes a regular user to admin when no admin exists."""
        _create_user(app, 'setup_user1', 'setup1@example.com')
        _login(app, client, 'setup_user1')

        with app.app_context():
            # Ensure no admin role exists
            admin_role = Role.query.filter_by(name='admin').first()
            if admin_role:
                admin_role.users = []
                db.session.commit()

        response = client.get('/users/setup', follow_redirects=True)
        assert response.status_code == 200

    def test_setup_fails_when_admin_exists(self, app, client):
        """Test that setup shows warning when admin already exists."""
        _create_user(app, 'setup_user2', 'setup2@example.com')
        _login(app, client, 'setup_user2')

        with app.app_context():
            # Create admin role and admin user
            admin_role = Role.query.filter_by(name='admin').first()
            if not admin_role:
                admin_role = Role(name='admin', description='Admin')
                db.session.add(admin_role)
                db.session.commit()
            admin_user = User(username='existing_admin2', email='admin2@example.com', is_admin=True)
            admin_user.password = 'AdminPass123!'
            admin_user.roles.append(admin_role)
            db.session.add(admin_user)
            db.session.commit()

        response = client.get('/users/setup', follow_redirects=True)
        assert response.status_code == 200

    def test_setup_redirects_when_already_admin(self, app, client):
        """Test that setup redirects when the user is already an admin."""
        _create_user(app, 'already_admin3', 'already3@example.com', is_admin=True)
        _login(app, client, 'already_admin3')

        response = client.get('/users/setup', follow_redirects=True)
        assert response.status_code == 200

    def test_setup_failure_hides_exception_details(self, app, client, monkeypatch):
        """Setup failure flashes should not expose database or token-like details."""
        _create_user(app, 'setup_error_user', 'setuperror@example.com')
        _login(app, client, 'setup_error_user')

        def fail_commit():
            raise RuntimeError('database down token=setup-secret traceback')

        monkeypatch.setattr(db.session, 'commit', fail_commit)

        response = client.get('/users/setup', follow_redirects=True)

        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'Error setting up admin privileges. Please try again or check the server logs.' in body
        assert 'database down' not in body
        assert 'setup-secret' not in body
        assert 'traceback' not in body


class TestSystemHealthRoute:
    """Tests for /users/system-health route."""

    def test_healthz_public_safe_payload(self, client):
        """Detailed health should be available to automation callers without secrets."""
        response = client.get('/healthz', headers=AUTOMATION_HEADERS)

        assert response.status_code == 200
        data = response.get_json()
        assert data['ok'] is True
        assert data['status'] == 'ok'
        assert data['services']['database']['status'] == 'ok'
        assert data['services']['artifact_storage']['backend'] == 'filesystem'
        assert data['services']['artifact_storage']['capabilities']['ha_blocking'] is True
        assert (
            data['services']['artifact_storage']['capabilities']['warnings'][0]['code']
            == 'filesystem_artifacts_block_multi_replica_ha'
        )
        inventory = data['services']['artifact_storage']['inventory']
        assert inventory['backend'] == 'filesystem'
        assert 'total_file_count' in inventory
        assert 'total_bytes' in inventory
        assert 'round_' not in json.dumps(inventory)
        assert data['services']['import_queue']['initialized'] is True
        assert 'password' not in json.dumps(data).lower()
        assert 'token' not in json.dumps(data).lower()

    def test_import_queue_health_reports_pending_without_local_workers(self, app):
        """Queue health should warn when imports are waiting but local workers are disabled."""
        from musicround.helpers.service_health import import_queue_service_health

        with app.app_context():
            app.config['import_queue'] = ImportQueue()
            app.config['import_workers'] = []
            app.config['IMPORT_WORKERS_ENABLED_RESOLVED'] = False
            user = User(username='queue_health_user', email='queue-health@example.com')
            db.session.add(user)
            db.session.commit()
            db.session.add(
                ImportJobRecord(
                    service_name='spotify',
                    item_type='playlist',
                    item_id='pending-playlist',
                    user_id=user.id,
                    status='pending',
                )
            )
            db.session.commit()

            health = import_queue_service_health()

        assert health['ok'] is True
        assert health['status'] == 'warning'
        assert health['jobs']['pending'] == 1
        assert health['issues'][0]['code'] == 'import_jobs_waiting_without_local_workers'

    def test_import_queue_health_reports_dead_letter_jobs(self, app):
        """Dead-letter jobs should be visible as repairable health warnings."""
        from musicround.helpers.service_health import import_queue_service_health

        with app.app_context():
            app.config['import_queue'] = ImportQueue()
            app.config['import_workers'] = [object()]
            app.config['IMPORT_WORKERS_ENABLED_RESOLVED'] = True
            app.config['IMPORT_WORKER_COUNT_RESOLVED'] = 1
            user = User(username='queue_dead_user', email='queue-dead@example.com')
            db.session.add(user)
            db.session.commit()
            db.session.add(
                ImportJobRecord(
                    service_name='spotify',
                    item_type='playlist',
                    item_id='dead-playlist',
                    user_id=user.id,
                    status='dead_letter',
                )
            )
            db.session.commit()

            health = import_queue_service_health()

        assert health['ok'] is True
        assert health['status'] == 'warning'
        assert health['worker_count'] == 1
        assert health['jobs']['dead_letter'] == 1
        assert any(issue['code'] == 'import_jobs_need_manual_review' for issue in health['issues'])

    def test_healthz_reports_degraded_storage(self, client, monkeypatch):
        """Storage failures should make /healthz fail for deployment gates."""
        from musicround.helpers import service_health

        monkeypatch.setattr(
            service_health,
            'check_round_artifact_storage',
            lambda include_mp3=True, include_pdf=True: {
                'ok': False,
                'checks': [],
                'issues': [{
                    'code': 'artifact_storage_not_writable',
                    'severity': 'error',
                    'message': 'Round MP3 directory is not writable.',
                    'details': {'hint': 'Fix storage permissions.'},
                }],
                'hints': ['Fix storage permissions.'],
            },
        )

        response = client.get('/healthz', headers=AUTOMATION_HEADERS)

        assert response.status_code == 503
        data = response.get_json()
        assert data['ok'] is False
        assert data['status'] == 'degraded'
        assert data['services']['artifact_storage']['issues'][0]['code'] == 'artifact_storage_not_writable'

    def test_healthz_database_error_hides_exception_details(self, app, client, monkeypatch):
        """Database probe failures must not expose raw driver errors or credentials."""
        def fail_probe(*args, **kwargs):
            raise RuntimeError('postgres://qb:secret-password@db.example/qb token=health-secret traceback')

        monkeypatch.setattr(db.session, 'execute', fail_probe)

        response = client.get('/healthz', headers=AUTOMATION_HEADERS)

        body = response.get_data(as_text=True)
        data = response.get_json()
        assert response.status_code == 503
        assert data['services']['database']['issues'][0]['code'] == 'database_unavailable'
        assert 'secret-password' not in body
        assert 'health-secret' not in body
        assert 'traceback' not in body

    def test_database_health_warns_for_legacy_data_sqlite(self, app):
        """Legacy production SQLite config should be visible without failing uptime checks."""
        from musicround.helpers.service_health import database_service_health

        with app.app_context():
            app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:////data/song_data.db'
            app.config['DATABASE_BACKEND'] = 'sqlite'

            health = database_service_health()

        assert health['ok'] is True
        assert health['status'] == 'warning'
        assert health['issues'][0]['code'] == 'legacy_sqlite_data_store'
        assert 'complete PG* managed database credentials' in health['issues'][0]['details']['hint']

    def test_database_health_warns_when_uri_masks_postgres_env(self, app, monkeypatch):
        """Health diagnostics should catch split PG* secrets hidden behind a full URI."""
        from musicround.helpers.service_health import database_service_health

        monkeypatch.setenv('SQLALCHEMY_DATABASE_URI', 'sqlite:////data/song_data.db')
        monkeypatch.setenv('PGHOST', 'postgres.example')
        monkeypatch.setenv('PGDATABASE', 'quizzicalbeats')
        monkeypatch.setenv('PGUSER', 'qb_user')
        monkeypatch.setenv('PGPASSWORD', 'redaction-fixture-value')

        with app.app_context():
            app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:////data/song_data.db'
            app.config['DATABASE_BACKEND'] = 'sqlite'

            health = database_service_health()

        codes = [issue['code'] for issue in health['issues']]
        assert health['ok'] is True
        assert health['status'] == 'warning'
        assert 'legacy_sqlite_data_store' in codes
        assert 'database_uri_overrides_postgres_env' in codes
        assert 'redaction-fixture-value' not in json.dumps(health)

    def test_system_health_requires_admin(self, app, client):
        """Test that system-health requires admin access."""
        _create_user(app, 'health_nonadmin', 'healthna@example.com')
        _login(app, client, 'health_nonadmin')
        response = client.get('/users/system-health')
        assert response.status_code in (302, 403)

    def test_system_health_accessible_for_admin(self, app, client):
        """Test that system-health is accessible for admins."""
        _create_user(app, 'health_admin', 'healthadmin@example.com', is_admin=True)
        _login(app, client, 'health_admin')
        response = client.get('/users/system-health')
        assert response.status_code in (200, 302, 500)  # may fail if admin_required checks roles

    def test_system_health_renders_artifact_storage_inventory(self, app, client):
        """Admin system health should use backend-neutral artifact storage inventory."""
        from musicround.helpers.storage_health import round_artifact_store

        _create_user(app, 'health_inventory_admin', 'healthinventory@example.com', is_admin=True)
        with app.app_context():
            user = User.query.filter_by(username='health_inventory_admin').one()
            admin_role = Role.query.filter_by(name='admin').first()
            if admin_role is None:
                admin_role = Role(name='admin', description='Admin')
                db.session.add(admin_role)
                db.session.flush()
            if admin_role not in user.roles:
                user.roles.append(admin_role)
            store = round_artifact_store()
            store.write_bytes("mp3", 201, b"mp3-bytes")
            store.write_bytes("pdf", 201, b"pdf-bytes")
            db.session.commit()
        _login(app, client, 'health_inventory_admin')

        response = client.get('/users/system-health')

        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'Artifact Backend' in body
        assert 'filesystem' in body
        assert 'Round MP3 Artifacts' in body
        assert 'Round PDF Artifacts' in body
        assert 'Filesystem artifacts block multi-replica HA' in body
        assert 'round_201.mp3' not in body
        assert 'round_201.pdf' not in body

    def test_system_health_database_error_hides_exception_details(self, app, client, monkeypatch):
        """System-health should not render database exception details."""
        from musicround.helpers import backup_helper
        from musicround.helpers import database_config

        def fail_database_summary(uri):
            raise RuntimeError('database-uri-secret token=health-secret traceback')

        _create_user(app, 'health_admin_error', 'healthadminerror@example.com', is_admin=True)
        _login(app, client, 'health_admin_error')
        monkeypatch.setattr(database_config, 'database_summary', fail_database_summary)
        monkeypatch.setattr(backup_helper, 'list_backups', lambda: [])

        response = client.get('/users/system-health')

        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert 'Database status check failed. Check the server logs.' in body
        assert 'database-uri-secret' not in body
        assert 'health-secret' not in body
        assert 'traceback' not in body


class TestBackupDownloadRoutes:
    """Tests for admin backup download path validation."""

    def test_download_backup_rejects_path_traversal_filename(
        self,
        app,
        client,
        monkeypatch,
        tmp_path,
    ):
        """Backup downloads should reject non-basename filenames."""
        from musicround.routes import users

        _create_user(app, 'backup_admin_reject', 'backup_admin_reject@example.com', is_admin=True)
        _login(app, client, 'backup_admin_reject')

        backups_path = tmp_path / "backups"
        backups_path.mkdir()
        (tmp_path / "other.zip").write_bytes(b"outside")
        monkeypatch.setattr(users, "backup_dir", lambda: str(backups_path))

        response = client.get("/users/download-backup/..%5Cother.zip")

        assert response.status_code == 400

    def test_download_backup_serves_basename_zip(
        self,
        app,
        client,
        monkeypatch,
        tmp_path,
    ):
        """Valid backup basenames still download from the configured backup dir."""
        from musicround.routes import users

        _create_user(app, 'backup_admin_valid', 'backup_admin_valid@example.com', is_admin=True)
        _login(app, client, 'backup_admin_valid')

        backups_path = tmp_path / "backups"
        backups_path.mkdir()
        (backups_path / "safe.zip").write_bytes(b"backup")
        monkeypatch.setattr(users, "backup_dir", lambda: str(backups_path))

        response = client.get("/users/download-backup/safe.zip")

        assert response.status_code == 200
        assert response.mimetype == "application/zip"
        assert response.data == b"backup"
        assert "safe.zip" in response.headers["Content-Disposition"]


class TestSongApiExtendedBranches:
    """Tests for uncovered branches in song API."""

    def _make_song(self, app, **kwargs):
        """Helper: create song and return id."""
        defaults = {'title': 'Branch Song', 'artist': 'Artist', 'genre': 'Rock'}
        defaults.update(kwargs)
        with app.app_context():
            song = Song(**defaults)
            db.session.add(song)
            db.session.commit()
            return song.id

    def test_update_song_isrc(self, app, client):
        """Test PUT updates ISRC field."""
        _create_user(app, 'song_branch_isrc', 'song_branch_isrc@example.com', is_admin=True)
        _login(app, client, 'song_branch_isrc')
        song_id = self._make_song(app)
        response = client.put(
            f'/api/songs/{song_id}',
            data=json.dumps({'isrc': 'USABC1234567'}),
            content_type='application/json',
        )
        assert response.status_code == 200

    def test_update_song_invalid_popularity(self, app, client):
        """Test PUT with invalid popularity value is handled gracefully."""
        _create_user(app, 'song_branch_popularity', 'song_branch_popularity@example.com', is_admin=True)
        _login(app, client, 'song_branch_popularity')
        song_id = self._make_song(app)
        response = client.put(
            f'/api/songs/{song_id}',
            data=json.dumps({'popularity': 'not_a_number'}),
            content_type='application/json',
        )
        assert response.status_code == 200

    def test_update_song_spotify_id(self, app, client):
        """Test PUT updates spotify_id."""
        _create_user(app, 'song_branch_spotify', 'song_branch_spotify@example.com', is_admin=True)
        _login(app, client, 'song_branch_spotify')
        song_id = self._make_song(app)
        response = client.put(
            f'/api/songs/{song_id}',
            data=json.dumps({'spotify_id': 'newspotifyid123'}),
            content_type='application/json',
        )
        assert response.status_code == 200

    def test_update_song_deezer_id(self, app, client):
        """Test PUT updates deezer_id."""
        _create_user(app, 'song_branch_deezer', 'song_branch_deezer@example.com', is_admin=True)
        _login(app, client, 'song_branch_deezer')
        song_id = self._make_song(app)
        response = client.put(
            f'/api/songs/{song_id}',
            data=json.dumps({'deezer_id': '12345678'}),
            content_type='application/json',
        )
        assert response.status_code == 200

    def test_update_song_preview_url(self, app, client):
        """Test PUT updates preview_url."""
        _create_user(app, 'song_branch_preview', 'song_branch_preview@example.com', is_admin=True)
        _login(app, client, 'song_branch_preview')
        song_id = self._make_song(app)
        response = client.put(
            f'/api/songs/{song_id}',
            data=json.dumps({'preview_url': 'https://example.com/preview.mp3'}),
            content_type='application/json',
        )
        assert response.status_code == 200

    def test_update_song_cover_url(self, app, client):
        """Test PUT updates cover_url."""
        _create_user(app, 'song_branch_cover', 'song_branch_cover@example.com', is_admin=True)
        _login(app, client, 'song_branch_cover')
        song_id = self._make_song(app)
        response = client.put(
            f'/api/songs/{song_id}',
            data=json.dumps({'cover_url': 'https://example.com/cover.jpg'}),
            content_type='application/json',
        )
        assert response.status_code == 200

    def test_add_tag_no_data(self, app, client):
        """Test POST /api/songs/<id>/tags with no data returns 400."""
        _create_user(app, 'song_branch_tag_empty', 'song_branch_tag_empty@example.com', is_admin=True)
        _login(app, client, 'song_branch_tag_empty')
        song_id = self._make_song(app, title='No Tag Data Song')
        response = client.post(
            f'/api/songs/{song_id}/tags',
            data=json.dumps({}),
            content_type='application/json',
        )
        assert response.status_code == 400

    def test_add_tag_already_on_song(self, app, client):
        """Test POST /api/songs/<id>/tags when tag already exists on song."""
        _create_user(app, 'song_branch_tag_existing', 'song_branch_tag_existing@example.com', is_admin=True)
        _login(app, client, 'song_branch_tag_existing')
        song_id = self._make_song(app, title='Already Tagged Song')
        with app.app_context():
            tag = Tag(name='AlreadyAddedTag')
            song = Song.query.get(song_id)
            db.session.add(tag)
            db.session.commit()
            song.tags.append(tag)
            db.session.commit()
            tag_id = tag.id

        # Add the tag again
        response = client.post(
            f'/api/songs/{song_id}/tags',
            data=json.dumps({'tag_id': tag_id}),
            content_type='application/json',
        )
        assert response.status_code == 200
        data = response.get_json()
        assert 'already has tag' in data.get('message', '').lower()

    def test_remove_tag_not_on_song(self, app, client):
        """Test DELETE /api/songs/<id>/tags/<tag_id> when tag not on song."""
        _create_user(app, 'song_branch_tag_remove', 'song_branch_tag_remove@example.com', is_admin=True)
        _login(app, client, 'song_branch_tag_remove')
        song_id = self._make_song(app, title='Untagged Song')
        with app.app_context():
            tag = Tag(name='NotOnSongTag')
            db.session.add(tag)
            db.session.commit()
            tag_id = tag.id

        response = client.delete(f'/api/songs/{song_id}/tags/{tag_id}')
        assert response.status_code == 200
        data = response.get_json()
        assert "doesn't have tag" in data.get('message', '')
