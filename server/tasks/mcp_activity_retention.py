"""Daily cleanup of MCP token activity older than its retention period."""

import logging

from aurora_mcp.activity import prune_old_calls
from celery_config import celery_app
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)


@celery_app.task(name="tasks.mcp_activity_retention.prune")
def prune_mcp_token_calls() -> int:
    with db_pool.get_admin_connection() as conn:
        deleted = prune_old_calls(conn)
    logger.info("[MCP activity] pruned %d calls past retention", deleted)
    return deleted
