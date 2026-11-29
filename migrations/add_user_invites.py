"""Create the user_invite table for admin-issued registration invitations."""
import logging

from sqlalchemy import inspect

logger = logging.getLogger(__name__)


def run_migration():
    """Create user_invite (and its indexes) on existing databases.

    Returns True when the table was created, None when it already existed and
    False on errors.
    """
    try:
        from musicround import db
        from musicround.models import UserInvite

        if UserInvite.__tablename__ in set(inspect(db.engine).get_table_names()):
            logger.info("user_invite table already exists")
            return None

        UserInvite.__table__.create(db.engine, checkfirst=True)
        logger.info("Created user_invite table")
        return True
    except Exception as e:
        logger.error(f"Migration add_user_invites failed: {str(e)}")
        return False
