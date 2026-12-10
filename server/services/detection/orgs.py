"""Per-org helpers shared by the chat-reading tasks."""

import logging
from contextlib import contextmanager

from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[DetectionRunner]"


def _org_representatives():
    """[(user_id, org_id)], one user per org. `users` is not RLS-protected."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (org_id) id, org_id "
            "FROM users WHERE org_id IS NOT NULL "
            "ORDER BY org_id, id"
        )
        return cur.fetchall()


@contextmanager
def _org_cursor(user_id: str, org_id: str):
    """Yield (cursor, conn) scoped to *org_id*, or (None, None) when it cannot be."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
            yield cur, conn
        else:
            yield None, None


def _for_each_org(work, what: str) -> None:
    """Run work(cursor, conn, user_id, org_id) per org; one org failing skips only itself."""
    try:
        representatives = _org_representatives()
    except Exception:
        logger.exception("%s Failed to list orgs for %s", _LOG, what)
        return
    for user_id, org_id in representatives:
        try:
            with _org_cursor(user_id, org_id) as (cur, conn):
                if cur is not None:
                    work(cur, conn, user_id, org_id)
        except Exception:
            logger.exception("%s %s failed for org %s", _LOG, what, sanitize(org_id))
