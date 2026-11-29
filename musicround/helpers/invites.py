"""Admin user invitations: token generation, lookup and acceptance."""
import hashlib
import secrets
from datetime import timedelta

from flask import current_app

from musicround.models import UserInvite, db, utc_now_naive

MAX_INVITE_EXPIRY_DAYS = 30


def normalize_email(email):
    return (email or '').strip().lower()


def hash_invite_token(token):
    return hashlib.sha256((token or '').encode('utf-8')).hexdigest()


def invite_expiry_days(requested=None):
    """Clamp the requested lifetime to 1..30 days, defaulting to INVITE_EXPIRY_DAYS."""
    default = current_app.config.get('INVITE_EXPIRY_DAYS', 7) or 7
    try:
        days = int(requested) if requested not in (None, '') else int(default)
    except (TypeError, ValueError):
        days = int(default)
    return max(1, min(days, MAX_INVITE_EXPIRY_DAYS))


def create_invite(email, created_by=None, grant_admin=False, expiry_days=None):
    """Create an invite and return ``(invite, plain_token)``.

    The plain token is never persisted; callers must deliver it right away.
    """
    token = secrets.token_urlsafe(32)
    invite = UserInvite(
        email=normalize_email(email),
        token_hash=hash_invite_token(token),
        grant_admin=bool(grant_admin),
        created_by_id=getattr(created_by, 'id', None),
        created_at=utc_now_naive(),
        expires_at=utc_now_naive() + timedelta(days=invite_expiry_days(expiry_days)),
    )
    db.session.add(invite)
    db.session.commit()
    return invite, token


def find_valid_invite(token):
    """Return the pending invite for ``token`` or None (unknown, used, revoked, expired)."""
    if not token or len(token) > 256:
        return None
    invite = UserInvite.query.filter_by(token_hash=hash_invite_token(token)).first()
    if invite is None or not invite.is_pending:
        return None
    return invite


def claim_invite(invite, user):
    """Atomically mark ``invite`` as used by ``user`` within the current transaction.

    Returns False when another request consumed, revoked or outlived the invite
    in the meantime. The caller commits (or rolls back) the session.
    """
    now = utc_now_naive()
    claimed = (
        UserInvite.query.filter(
            UserInvite.id == invite.id,
            UserInvite.used_at.is_(None),
            UserInvite.revoked_at.is_(None),
            UserInvite.expires_at > now,
        ).update({'used_at': now, 'used_by_id': user.id}, synchronize_session=False)
    )
    return claimed == 1


def revoke_invite(invite):
    if invite.used_at or invite.revoked_at:
        return False
    invite.revoked_at = utc_now_naive()
    db.session.commit()
    return True
