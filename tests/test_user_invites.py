"""Tests for admin-issued user invitations."""
import re
from datetime import timedelta

import pytest

from musicround.helpers.invites import create_invite, hash_invite_token
from musicround.models import SystemSetting, User, UserInvite, db, utc_now_naive
from musicround.routes import users as users_routes

PASSWORD = 'InvitePass123!'


@pytest.fixture(autouse=True)
def _closed_signups_and_clean_limits(app):
    app.config['ALLOW_SIGNUPS'] = False
    for key in ('MAIL_HOST', 'MAIL_PORT', 'MAIL_USERNAME', 'MAIL_PASSWORD', 'MAIL_SENDER'):
        app.config[key] = None
    users_routes._INVITE_FAILURES.clear()
    yield
    users_routes._INVITE_FAILURES.clear()


def _create_user(username, is_admin=False):
    user = User(username=username, email=f'{username}@example.com', is_admin=is_admin)
    user.password = PASSWORD
    db.session.add(user)
    db.session.commit()
    return user


def _login(client, username):
    response = client.post('/users/login', data={'username': username, 'password': PASSWORD})
    assert response.status_code == 302


def _register(client, token, username='invitee', email='ignored@example.com'):
    return client.post('/users/register', data={
        'invite_token': token,
        'username': username,
        'email': email,
        'password': PASSWORD,
        'confirm_password': PASSWORD,
    })


def _admin_creates_invite(client, email='guest@example.com', **extra):
    _create_user('admin', is_admin=True)
    _login(client, 'admin')
    return client.post('/users/invites', data={'email': email, **extra})


def test_admin_creates_invite_and_sees_link_once_without_mail(app, client):
    response = _admin_creates_invite(client, email=' Guest@Example.com ')

    assert response.status_code == 201
    assert response.headers['Cache-Control'] == 'no-store'
    body = response.get_data(as_text=True)
    match = re.search(r'/users/register\?invite=([A-Za-z0-9_\-]+)', body)
    assert match, 'invite link must be shown once when mail is not configured'
    token = match.group(1)

    invite = UserInvite.query.one()
    assert invite.email == 'guest@example.com'
    assert invite.token_hash == hash_invite_token(token)
    assert token not in invite.token_hash
    assert invite.created_by.username == 'admin'
    assert invite.status == 'pending'
    assert timedelta(days=6, hours=23) < invite.expires_at - invite.created_at <= timedelta(days=7, minutes=1)

    listing = client.get('/users/invites').get_data(as_text=True)
    assert 'guest@example.com' in listing
    assert token not in listing


def test_admin_invite_is_emailed_when_mail_configured(app, client, monkeypatch):
    app.config.update(MAIL_HOST='smtp.example.com', MAIL_PORT=587, MAIL_USERNAME='u',
                      MAIL_PASSWORD='p', MAIL_SENDER='qb@example.com')
    sent = []
    monkeypatch.setattr(users_routes, 'send_user_invite_email',
                        lambda **kwargs: sent.append(kwargs) or (True, 'ok'))

    response = _admin_creates_invite(client)

    assert response.status_code == 302
    assert len(sent) == 1 and sent[0]['recipient'] == 'guest@example.com'
    assert '/users/register?invite=' in sent[0]['invite_url']
    assert UserInvite.query.one().emailed_at is not None


def test_admin_cannot_invite_existing_user(app, client):
    response = _admin_creates_invite(client, email='admin@example.com')
    assert response.status_code == 400
    assert UserInvite.query.count() == 0


def test_invited_user_registers_with_signups_disabled(app, client):
    admin = _create_user('admin', is_admin=True)
    invite, token = create_invite('guest@example.com', created_by=admin, grant_admin=True)

    page = client.get(f'/users/register?invite={token}')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'value="guest@example.com" readonly' in html

    response = _register(client, token, email='attacker@example.com')
    assert response.status_code == 302
    # Signed in straight away: no second login after accepting the invitation.
    assert '/users/login' not in response.headers['Location']

    user = User.query.filter_by(username='invitee').one()
    assert user.email == 'guest@example.com'  # form email is ignored
    assert user.is_admin is True
    assert user.email_verified_at is not None
    db.session.refresh(invite)
    assert invite.status == 'used'
    assert invite.used_by_id == user.id
    assert User.query.filter_by(email='attacker@example.com').first() is None


def test_invite_cannot_be_reused(app, client):
    _invite, token = create_invite('guest@example.com')
    assert _register(client, token).status_code == 302
    client.get('/users/logout')

    response = _register(client, token, username='second')
    assert response.status_code == 302
    assert User.query.filter_by(username='second').first() is None
    with client.session_transaction() as sess:
        messages = [m for _c, m in sess.get('_flashes', [])]
    assert 'This invitation link is invalid or has expired.' in messages


def test_expired_invite_is_rejected(app, client):
    invite, token = create_invite('guest@example.com')
    invite.expires_at = utc_now_naive() - timedelta(minutes=1)
    db.session.commit()

    assert client.get(f'/users/register?invite={token}').status_code == 302
    assert _register(client, token).status_code == 302
    assert User.query.filter_by(username='invitee').first() is None


def test_revoked_invite_is_rejected(app, client):
    _admin_creates_invite(client)
    invite = UserInvite.query.one()

    response = client.post(f'/users/invites/{invite.id}/revoke')
    assert response.status_code == 302
    db.session.refresh(invite)
    assert invite.status == 'revoked'
    client.get('/users/logout')

    # Tokens are only known to the admin page; issue another one to test the route.
    revoked, token = create_invite('other@example.com')
    revoked.revoked_at = utc_now_naive()
    db.session.commit()
    assert _register(client, token).status_code == 302
    assert User.query.filter_by(username='invitee').first() is None


def test_unknown_token_gives_generic_error_and_is_rate_limited(app, client):
    app.config['INVITE_RATE_LIMIT_ATTEMPTS'] = 3
    for _ in range(3):
        response = client.get('/users/register?invite=not-a-real-token')
        assert response.status_code == 302
    assert client.get('/users/register?invite=not-a-real-token').status_code == 429
    # A valid token is also blocked while the client is throttled.
    _invite, token = create_invite('guest@example.com')
    assert client.get(f'/users/register?invite={token}').status_code == 429


@pytest.mark.parametrize('method,path', [
    ('get', '/users/invites'),
    ('post', '/users/invites'),
])
def test_non_admin_cannot_manage_invites(app, client, method, path):
    _create_user('regular')
    _login(client, 'regular')
    response = getattr(client, method)(path, data={'email': 'guest@example.com'})
    assert response.status_code == 302
    assert '/users/profile' in response.headers['Location']
    assert UserInvite.query.count() == 0


def test_non_admin_cannot_revoke_invite(app, client):
    invite, _token = create_invite('guest@example.com')
    _create_user('regular')
    _login(client, 'regular')
    client.post(f'/users/invites/{invite.id}/revoke')
    db.session.refresh(invite)
    assert invite.status == 'pending'


def test_anonymous_cannot_manage_invites(client):
    response = client.post('/users/invites', data={'email': 'guest@example.com'})
    assert response.status_code == 302
    assert '/users/login' in response.headers['Location']
    assert UserInvite.query.count() == 0


def test_signups_disabled_still_blocks_uninvited_registration(app, client):
    _create_user('existing')
    SystemSetting.set('allow_signups', 'false')

    response = client.post('/users/register', data={
        'username': 'uninvited', 'email': 'uninvited@example.com',
        'password': PASSWORD, 'confirm_password': PASSWORD,
    })
    assert response.status_code == 302
    assert '/users/login' in response.headers['Location']
    assert User.query.filter_by(username='uninvited').first() is None


def test_migration_creates_invite_table(tmp_path):
    import sqlalchemy as sa
    from flask import Flask
    from musicround import db as app_db
    from migrations import add_user_invites

    test_app = Flask(__name__)
    test_app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{tmp_path / 'legacy.db'}"
    app_db.init_app(test_app)
    with test_app.app_context():
        assert add_user_invites.run_migration() is True
        assert add_user_invites.run_migration() is None
        assert 'user_invite' in sa.inspect(app_db.engine).get_table_names()
