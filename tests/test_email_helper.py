"""Tests for email helper SMTP transport behavior."""
import smtplib
from email import message_from_string, policy
from unittest.mock import patch

from musicround.helpers.email_helper import (
    EMAIL_CONFIGURATION_ERROR,
    EMAIL_DELIVERY_ERROR,
    send_email,
    verify_email_delivery,
)
from musicround.helpers.round_email import round_email_bundle


class FakeSmtpServer:
    """Small SMTP test double that records how it was used."""

    instances = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_called = False
        self.login_args = None
        self.sendmail_args = None
        self.__class__.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def starttls(self):
        self.starttls_called = True

    def login(self, username, password):
        self.login_args = (username, password)

    def sendmail(self, sender, recipient, message):
        self.sendmail_args = (sender, recipient, message)


class FailingSmtpServer(FakeSmtpServer):
    """SMTP test double that fails during delivery."""

    def sendmail(self, sender, recipient, message):
        super().sendmail(sender, recipient, message)
        raise smtplib.SMTPException('smtp password=secret failed')


def _configure_mail(app, use_tls=False, use_ssl=False):
    app.config.update(
        MAIL_HOST='smtp.example.test',
        MAIL_PORT=465 if use_ssl else 587,
        MAIL_USERNAME='mailer',
        MAIL_PASSWORD='secret',
        MAIL_SENDER='sender@example.test',
        MAIL_USE_TLS=use_tls,
        MAIL_USE_SSL=use_ssl,
    )


def test_send_email_uses_smtp_ssl_when_configured(app, monkeypatch):
    """Test implicit TLS uses SMTP_SSL and does not call STARTTLS."""
    _configure_mail(app, use_tls=False, use_ssl=True)
    FakeSmtpServer.instances = []

    def unexpected_smtp(*_args, **_kwargs):
        raise AssertionError("SMTP should not be used when MAIL_USE_SSL is enabled")

    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', unexpected_smtp)
    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP_SSL', FakeSmtpServer)

    success, message = send_email('to@example.test', 'Subject', 'Body')

    assert success is True
    assert message == 'Email sent successfully to to@example.test!'
    server = FakeSmtpServer.instances[0]
    assert server.host == 'smtp.example.test'
    assert server.port == 465
    assert server.timeout == 30
    assert server.starttls_called is False
    assert server.login_args == ('mailer', 'secret')
    assert server.sendmail_args[0:2] == ('sender@example.test', 'to@example.test')


def test_send_email_uses_starttls_only_when_configured(app, monkeypatch):
    """Test STARTTLS is controlled by MAIL_USE_TLS."""
    _configure_mail(app, use_tls=True, use_ssl=False)
    FakeSmtpServer.instances = []

    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', FakeSmtpServer)

    success, _message = send_email('to@example.test', 'Subject', 'Body')

    assert success is True
    assert FakeSmtpServer.instances[0].starttls_called is True


def test_send_email_plain_smtp_does_not_start_tls_when_disabled(app, monkeypatch):
    """Test plain SMTP remains possible for local mail relays."""
    _configure_mail(app, use_tls=False, use_ssl=False)
    FakeSmtpServer.instances = []

    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', FakeSmtpServer)

    success, _message = send_email('to@example.test', 'Subject', 'Body')

    assert success is True
    assert FakeSmtpServer.instances[0].starttls_called is False


def test_send_email_returns_safe_message_for_missing_configuration(app):
    """Missing SMTP configuration should not leak exact missing secret names."""
    app.config.update(
        MAIL_HOST=None,
        MAIL_PORT=None,
        MAIL_USERNAME=None,
        MAIL_PASSWORD=None,
        MAIL_SENDER=None,
    )

    success, message = send_email('to@example.test', 'Subject', 'Body')

    assert success is False
    assert message == EMAIL_CONFIGURATION_ERROR
    assert 'MAIL_PASSWORD' not in message
    assert 'MAIL_HOST' not in message


def test_send_email_returns_safe_message_for_smtp_errors(app, monkeypatch):
    """SMTP exception details should stay in logs, not helper return values."""
    _configure_mail(app)
    FakeSmtpServer.instances = []

    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', FailingSmtpServer)

    success, message = send_email('to@example.test', 'Subject', 'Body')

    assert success is False
    assert message == EMAIL_DELIVERY_ERROR
    assert 'secret' not in message
    assert 'password' not in message


def test_send_email_returns_safe_message_for_unexpected_transport_errors(app, monkeypatch):
    """Unexpected transport errors should return the same safe delivery message."""
    _configure_mail(app)

    def failing_smtp(*_args, **_kwargs):
        raise RuntimeError('socket token=transport-secret failed')

    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', failing_smtp)

    success, message = send_email('to@example.test', 'Subject', 'Body')

    assert success is False
    assert message == EMAIL_DELIVERY_ERROR
    assert 'transport-secret' not in message
    assert 'token' not in message


def test_verify_email_delivery_dry_run_reports_safe_configuration(app):
    """Email verification dry-run should not expose SMTP values."""
    _configure_mail(app)
    app.config['MAIL_RECIPIENT'] = 'admin@example.test'

    result = verify_email_delivery()

    assert result['ok'] is True
    assert result['dry_run'] is True
    assert result['recipient'] == 'admin@example.test'
    assert result['sent'] is False
    assert result['config']['password_configured'] is True
    assert 'secret' not in str(result).lower()


def test_verify_email_delivery_send_uses_configured_recipient(app, monkeypatch):
    """Email verification can send a test message when explicitly requested."""
    _configure_mail(app)
    app.config['MAIL_RECIPIENT'] = 'admin@example.test'

    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', FakeSmtpServer)

    result = verify_email_delivery(send=True)

    assert result['ok'] is True
    assert result['sent'] is True
    assert FakeSmtpServer.instances[-1].sendmail_args[1] == 'admin@example.test'


def test_verify_email_delivery_requires_recipient_when_sending(app):
    """Sending a verification email should fail safely without a target."""
    _configure_mail(app)
    app.config['MAIL_RECIPIENT'] = None

    result = verify_email_delivery(send=True)

    assert result['ok'] is False
    assert result['sent'] is False
    assert 'recipient' in result['missing']
    assert 'secret' not in str(result).lower()


def test_send_email_links_attachments_that_exceed_the_size_limit(app, monkeypatch):
    """A 20 MB round MP3 must not break the mail: it goes out as a link."""
    _configure_mail(app, use_tls=True)
    app.config['MAIL_MAX_ATTACHMENT_BYTES'] = 1000
    FakeSmtpServer.instances = []
    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', FakeSmtpServer)

    success, _message = send_email('to@example.test', 'Round', 'Body', [
        {'data': b'p' * 200, 'filename': 'round_1.pdf', 'mimetype': 'application/pdf',
         'url': 'https://qb.example.test/rounds/download/pdf/round_1'},
        {'data': b'm' * 5000, 'filename': 'round_1.mp3', 'mimetype': 'audio/mpeg',
         'url': 'https://qb.example.test/rounds/download/mp3/round_1'},
    ])

    assert success is True
    message = FakeSmtpServer.instances[0].sendmail_args[2]
    assert 'filename=round_1.pdf' in message
    assert 'filename=round_1.mp3' not in message
    assert 'https://qb.example.test/rounds/download/mp3/round_1' in message


def test_send_email_refuses_oversized_attachment_without_link(app, monkeypatch):
    _configure_mail(app, use_tls=True)
    app.config['MAIL_MAX_ATTACHMENT_BYTES'] = 1000
    FakeSmtpServer.instances = []
    monkeypatch.setattr('musicround.helpers.email_helper.smtplib.SMTP', FakeSmtpServer)

    success, message = send_email('to@example.test', 'Round', 'Body', [
        {'data': b'm' * 5000, 'filename': 'round_1.mp3', 'mimetype': 'audio/mpeg'},
    ])

    assert success is False
    assert 'round_1.mp3' in message
    assert FakeSmtpServer.instances == []


def test_ipad_copy_does_not_displace_an_mp3_that_fits(app):
    """A smaller optional attachment cannot take the MP3's place in a scheduled mail."""
    app.config.update(MAIL_MAX_ATTACHMENT_BYTES=100, PUBLIC_BASE_URL="https://qb.example.test/")
    with (
        patch("musicround.helpers.round_email.has_request_context", return_value=False),
        patch("musicround.helpers.mp3_variants.m4a_bytes", return_value=b"a" * 24),
    ):
        body, files = round_email_bundle(7, b"p" * 5, b"m" * 80, "Custom message")

    assert [item["filename"] for item in files] == ["round_7.pdf", "round_7.mp3"]
    assert "https://qb.example.test/rounds/download/m4a/round_7" in body
    assert body.startswith("Custom message")
    assert "AirDrop" in body


def test_m4a_fits_alongside_pdf_when_mp3_is_linked(app, monkeypatch):
    """Send only the iPad mix if even the smallest MP3 exceeds the budget."""
    _configure_mail(app)
    app.config.update(MAIL_MAX_ATTACHMENT_BYTES=100, PUBLIC_BASE_URL="https://qb.example.test")
    monkeypatch.setattr("musicround.helpers.email_helper.smtplib.SMTP", FakeSmtpServer)
    master = b"m" * 250
    with (
        patch("musicround.helpers.mp3_variants.best_for_budget", return_value=(128, b"s" * 100)),
        patch("musicround.helpers.mp3_variants.m4a_bytes", return_value=b"a" * 90) as encode,
    ):
        body, files = round_email_bundle(7, b"p" * 10, master, "Round")
    encode.assert_called_once_with(master, 96)
    assert send_email("to@example.test", "Round", body, files)[0]
    sent = message_from_string(FakeSmtpServer.instances[-1].sendmail_args[2], policy=policy.default)
    assert "/rounds/download/mp3/round_7" in sent.get_body().get_content()
    pdf, audio = sent.iter_attachments()
    assert pdf.get_filename() == "round_7.pdf"
    assert audio.get_filename() == "round_7.m4a"
    assert audio.get_content_type() == "audio/mp4"
    assert audio.get_payload(decode=True) == b"a" * 90


def test_optional_m4a_failure_or_missing_link_leaves_original_mail_intact(app):
    """Preserve existing delivery if encoding fails or an oversized M4A cannot be linked."""
    app.config.update(MAIL_MAX_ATTACHMENT_BYTES=100, PUBLIC_BASE_URL=None)
    with (
        patch("musicround.helpers.round_email.has_request_context", return_value=False),
        patch("musicround.helpers.mp3_variants.m4a_bytes", side_effect=[OSError(), b"a" * 30]),
    ):
        for _ in range(2):
            body, files = round_email_bundle(7, b"p" * 10, b"m" * 80, "Body")
            assert body == "Body"
            assert [item["data"] for item in files] == [b"p" * 10, b"m" * 80]
