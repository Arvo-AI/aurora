"""Secrets to delete once their database rows are gone, kept until the backend confirms.

A row that references a secret is deleted inside a transaction, but the secret
can only be deleted after it commits, from a backend that may be down. Queueing
the reference in the same transaction means a failed delete is retried rather
than leaving a live credential that no row points to any more.

``pending_secret_deletions`` holds references only, never secret values, and has
no org_id: the retry task sweeps it without any user or org context.
"""

from __future__ import annotations

import logging
from typing import Iterable, Optional, Sequence

from celery_config import celery_app
from utils.db.connection_pool import db_pool
from utils.secrets import get_secrets_backend

logger = logging.getLogger(__name__)

RETRY_BATCH = 200
# Hourly retries for about two days. Past that the retry task stops trying and
# logs an error, but the reference stays queued: the secret may still exist, and
# the queue is the only record of it left. Draining it by name still retries it.
MAX_ATTEMPTS = 48


def _already_gone(exc: Exception) -> bool:
    """A malformed reference, or a secret the backend no longer has."""
    return isinstance(exc, ValueError) or "NotFound" in type(exc).__name__


def queue_secret_deletions(cursor, refs: Iterable[Optional[str]]) -> list[str]:
    """Queue references inside the caller's transaction. Returns the ones queued."""
    queued = [ref for ref in dict.fromkeys(refs) if ref]
    for ref in queued:
        cursor.execute(
            "INSERT INTO pending_secret_deletions (secret_ref) VALUES (%s) "
            "ON CONFLICT (secret_ref) DO NOTHING",
            (ref,),
        )
    return queued


def _record_failure(cursor, ref: str, exc: Exception) -> None:
    cursor.execute(
        "UPDATE pending_secret_deletions SET attempts = attempts + 1 "
        "WHERE secret_ref = %s RETURNING attempts",
        (ref,),
    )
    row = cursor.fetchone()
    if row is not None and row[0] >= MAX_ATTEMPTS:
        logger.error(
            "[Secrets] Stopped retrying a queued secret after %d attempts (%s); "
            "it stays in pending_secret_deletions",
            row[0], type(exc).__name__,
        )
    else:
        logger.warning(
            "[Secrets] Deleting a queued secret failed (%s); it will be retried",
            type(exc).__name__,
        )


def drain_secret_deletions(refs: Optional[Sequence[str]] = None) -> int:
    """Delete queued secrets, ``refs`` only or every queued one. Never raises.

    A secret the backend deleted leaves the queue; one it could not delete stays
    for the next attempt, and the others are still tried. Returns how many are left
    of those attempted. The retry task skips references past MAX_ATTEMPTS.
    """
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if refs is None:
                cursor.execute(
                    "SELECT secret_ref FROM pending_secret_deletions WHERE attempts < %s "
                    "ORDER BY attempts, queued_at LIMIT %s",
                    (MAX_ATTEMPTS, RETRY_BATCH),
                )
                refs = [row[0] for row in cursor.fetchall()]
            left = 0
            for ref in refs:
                try:
                    get_secrets_backend().delete_secret(ref)
                except Exception as exc:
                    if not _already_gone(exc):
                        _record_failure(cursor, ref, exc)
                        conn.commit()
                        left += 1
                        continue
                cursor.execute(
                    "DELETE FROM pending_secret_deletions WHERE secret_ref = %s", (ref,)
                )
                conn.commit()
            return left
    except Exception as exc:
        logger.warning(
            "[Secrets] Could not drain queued secret deletions (%s); the retry task will",
            type(exc).__name__,
        )
        return len(refs or ())


@celery_app.task(name="utils.secrets.pending_deletions.retry")
def retry_secret_deletions() -> int:
    return drain_secret_deletions()
