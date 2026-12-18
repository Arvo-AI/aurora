"""
Alert-to-incident correlation orchestrator.

Combines topology, time-window and similarity strategies with weighted
scoring to decide whether an incoming alert should be attached to an
existing open incident.
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from services.correlation.strategies import (
    SimilarityStrategy,
    TimeWindowStrategy,
    TopologyStrategy,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CorrelationResult:
    """Outcome of an alert-to-incident correlation attempt."""

    is_correlated: bool
    incident_id: Optional[str] = None
    score: float = 0.0
    strategy: str = ""
    details: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class AlertCorrelator:
    """Weighted multi-strategy correlator with shadow-mode support."""

    _NOT_CORRELATED = CorrelationResult(is_correlated=False)

    DEFAULT_ENABLED: bool = True
    DEFAULT_SHADOW_MODE: bool = False
    DEFAULT_TIME_WINDOW_SECONDS: int = 300
    DEFAULT_SCORE_THRESHOLD: float = 0.6
    DEFAULT_TOPOLOGY_WEIGHT: float = 0.5
    DEFAULT_TIME_WEIGHT: float = 0.3
    DEFAULT_SIMILARITY_WEIGHT: float = 0.2
    DEFAULT_MAX_GROUP_SIZE: int = 50

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        shadow_mode: Optional[bool] = None,
        time_window_seconds: Optional[int] = None,
        score_threshold: Optional[float] = None,
        topology_weight: Optional[float] = None,
        time_weight: Optional[float] = None,
        similarity_weight: Optional[float] = None,
        max_group_size: Optional[int] = None,
    ) -> None:
        self.enabled = enabled if enabled is not None else self.DEFAULT_ENABLED
        self.shadow_mode = shadow_mode if shadow_mode is not None else self.DEFAULT_SHADOW_MODE
        self.time_window_seconds = (
            time_window_seconds
            if time_window_seconds is not None
            else self.DEFAULT_TIME_WINDOW_SECONDS
        )
        self.score_threshold = (
            score_threshold if score_threshold is not None else self.DEFAULT_SCORE_THRESHOLD
        )
        self.topology_weight = (
            topology_weight if topology_weight is not None else self.DEFAULT_TOPOLOGY_WEIGHT
        )
        self.time_weight = time_weight if time_weight is not None else self.DEFAULT_TIME_WEIGHT
        self.similarity_weight = (
            similarity_weight
            if similarity_weight is not None
            else self.DEFAULT_SIMILARITY_WEIGHT
        )
        self.max_group_size = (
            max_group_size if max_group_size is not None else self.DEFAULT_MAX_GROUP_SIZE
        )

        # Instantiate strategies
        self._topology = TopologyStrategy()
        self._time_window = TimeWindowStrategy(
            time_window_seconds=self.time_window_seconds
        )
        self._similarity = SimilarityStrategy()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def correlate(
        self,
        cursor,
        user_id: str,
        source_type: str,
        source_alert_id: int,
        alert_title: str,
        alert_service: str,
        alert_severity: str,
        alert_metadata: Optional[Dict[str, Any]] = None,
        org_id: Optional[str] = None,
    ) -> CorrelationResult:
        """Attempt to correlate an alert with an existing open incident.

        The caller is responsible for providing an active database *cursor*
        (inside an open transaction).  This method never opens new DB
        connections.

        Args:
            cursor: An open ``psycopg2`` cursor.
            user_id: Owner / tenant identifier.
            source_type: Alert source (e.g. ``grafana``).
            source_alert_id: Numeric alert ID from the source system.
            alert_title: Title or summary of the incoming alert.
            alert_service: Service name from the alert.
            alert_severity: Severity label (e.g. ``critical``).
            alert_metadata: Optional dict with extra alert data.  If it
                contains a ``received_at`` key the value is used as the
                alert timestamp (datetime or ISO-8601 string).
            org_id: Optional organization ID for org-scoped correlation.

        Returns:
            CorrelationResult: describes whether (and how) the alert matched.
        """
        try:
            if not self.enabled:
                logger.debug("[CORRELATION] Disabled")
                return self._NOT_CORRELATED

            alert_received_at = self._resolve_received_at(alert_metadata)

            candidates = self._get_candidate_incidents(
                cursor,
                user_id,
                alert_received_at,
                org_id=org_id,
            )
            # Metadata also carries credential-derived URLs, so don't log fields from it
            logger.info(
                "[CORRELATION] Found %d candidate incidents for user %s",
                len(candidates),
                user_id,
            )
            if not candidates:
                logger.info("[CORRELATION] No candidate incidents found")
                return self._NOT_CORRELATED

            best_result: Optional[CorrelationResult] = None

            for candidate in candidates:
                result = self._score_candidate(
                    candidate=candidate,
                    user_id=user_id,
                    alert_title=alert_title,
                    alert_service=alert_service,
                    alert_received_at=alert_received_at,
                )
                if best_result is None or result.score > best_result.score:
                    best_result = result

            if best_result is None or best_result.score < self.score_threshold:
                logger.info(
                    "[CORRELATION] Best score %.3f below threshold %.3f",
                    best_result.score if best_result else 0.0,
                    self.score_threshold,
                )
                return self._NOT_CORRELATED

            # Shadow mode: log the decision but report not-correlated
            if self.shadow_mode:
                logger.info(
                    "[CORRELATION][SHADOW] Would correlate alert '%s' to incident %s "
                    "(score=%.3f, strategy=%s)",
                    alert_title,
                    best_result.incident_id,
                    best_result.score,
                    best_result.strategy,
                )
                return self._NOT_CORRELATED

            # Max group-size guard (uses denormalised count from incidents row)
            incident_id = best_result.incident_id
            group_count = best_result.details.get("correlated_alert_count", 0)
            if group_count >= self.max_group_size:
                logger.warning(
                    "[CORRELATION] Incident %s has %d alerts (max %d), skipping",
                    incident_id,
                    group_count,
                    self.max_group_size,
                )
                return self._NOT_CORRELATED

            logger.info(
                "[CORRELATION] Correlated alert '%s' to incident %s "
                "(score=%.3f, strategy=%s)",
                alert_title,
                incident_id,
                best_result.score,
                best_result.strategy,
            )
            return best_result

        except Exception:
            logger.exception("[CORRELATION] Unexpected error during correlation")
            return self._NOT_CORRELATED

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_received_at(
        alert_metadata: Optional[Dict[str, Any]],
    ) -> datetime:
        """Extract or derive the alert received-at timestamp."""
        if alert_metadata and "received_at" in alert_metadata:
            val = alert_metadata["received_at"]
            if isinstance(val, datetime):
                return val
            if isinstance(val, str):
                try:
                    return datetime.fromisoformat(val.replace("Z", "+00:00"))
                except ValueError:
                    # Same metadata field as above — log that it was invalid, not the value
                    logger.warning(
                        "[CORRELATION] Invalid received_at timestamp, using now()"
                    )
        return datetime.now(timezone.utc)

    def _get_candidate_incidents(
        self,
        cursor,
        user_id: str,
        alert_received_at: datetime,
        org_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch open incidents updated within the time window.

        Returns at most 20 rows ordered by most-recently updated first.
        When org_id is provided, scopes to the organization instead of just user_id.
        """
        cutoff = alert_received_at - timedelta(seconds=self.time_window_seconds)

        scope_col = "org_id" if org_id else "user_id"
        scope_val = org_id if org_id else user_id
        cursor.execute(
            f"""
            SELECT id, alert_title, alert_service, affected_services,
                   correlated_alert_count, started_at, updated_at
            FROM incidents
            WHERE {scope_col} = %s
              AND status = 'investigating'
              AND updated_at >= %s
            ORDER BY updated_at DESC
            LIMIT 20
            """,
            (scope_val, cutoff),
        )
        rows = cursor.fetchall()
        return [
            {
                "id": str(row[0]),
                "alert_title": row[1] or "",
                "alert_service": row[2] or "",
                "affected_services": row[3] if row[3] else [],
                "correlated_alert_count": row[4] if row[4] else 0,
                "started_at": row[5],
                "updated_at": row[6],
            }
            for row in rows
        ]

    def _score_candidate(
        self,
        candidate: Dict[str, Any],
        user_id: str,
        alert_title: str,
        alert_service: str,
        alert_received_at: datetime,
    ) -> CorrelationResult:
        """Compute weighted score for a single candidate incident."""

        incident_id = candidate["id"]
        incident_title = candidate["alert_title"]
        incident_updated_at = candidate["updated_at"]

        # Prefer affected_services; fall back to single alert_service
        incident_services = candidate.get("affected_services") or []
        if not incident_services and candidate.get("alert_service"):
            incident_services = [candidate["alert_service"]]

        scores: Dict[str, float] = {}

        try:
            scores["topology"] = self._topology.score(
                alert_service,
                incident_services,
                user_id,
            )
        except Exception:
            logger.warning("[CORRELATION] TopologyStrategy error", exc_info=True)
            scores["topology"] = 0.0

        try:
            scores["time_window"] = self._time_window.score(
                alert_received_at,
                incident_updated_at,
            )
        except Exception:
            logger.warning("[CORRELATION] TimeWindowStrategy error", exc_info=True)
            scores["time_window"] = 0.0

        try:
            scores["similarity"] = self._similarity.score(
                alert_title,
                alert_service,
                incident_title,
                incident_services,
            )
        except Exception:
            logger.warning("[CORRELATION] SimilarityStrategy error", exc_info=True)
            scores["similarity"] = 0.0

        weighted = (
            self.topology_weight * scores["topology"]
            + self.time_weight * scores["time_window"]
            + self.similarity_weight * scores["similarity"]
        )

        dominant = max(scores, key=scores.get)  # type: ignore[arg-type]

        return CorrelationResult(
            is_correlated=True,
            incident_id=incident_id,
            score=weighted,
            strategy=dominant,
            details={
                **scores,
                "correlated_alert_count": candidate.get("correlated_alert_count", 0),
            },
        )


# ---------------------------------------------------------------------------
# Unified correlated alert handler
# ---------------------------------------------------------------------------


def bump_incident_alert_stats(
    cursor, incident_id: str, alert_service: Optional[str] = None
) -> None:
    """Increment an incident's correlated_alert_count and merge *alert_service*
    into affected_services (NULL-safe on both columns). Shared by the rule
    correlator's attach path and the recurrence fold."""
    if alert_service:
        cursor.execute(
            """UPDATE incidents
               SET correlated_alert_count = COALESCE(correlated_alert_count, 0) + 1,
                   affected_services = CASE
                       WHEN affected_services IS NULL THEN ARRAY[%s]
                       WHEN NOT (%s = ANY(affected_services)) THEN array_append(affected_services, %s)
                       ELSE affected_services
                   END,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = %s""",
            (alert_service, alert_service, alert_service, incident_id),
        )
    else:
        cursor.execute(
            """UPDATE incidents
               SET correlated_alert_count = COALESCE(correlated_alert_count, 0) + 1,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = %s""",
            (incident_id,),
        )


def handle_correlated_alert(
    cursor,
    user_id: str,
    incident_id: str,
    source_type: str,
    source_alert_id: int,
    alert_title: str,
    alert_service: str,
    alert_severity: str,
    correlation_result: CorrelationResult,
    alert_metadata: Dict[str, Any],
    raw_payload: Dict[str, Any],
    org_id: Optional[str] = None,
) -> None:
    """Handle a correlated alert: record it, update incident, notify SSE, and enqueue RCA context update.

    This is the unified function that all integrations should call when AlertCorrelator
    determines an alert is correlated to an existing incident.

    Args:
        cursor: An open psycopg2 cursor (inside a transaction).
        user_id: Owner / tenant identifier.
        incident_id: The ID of the incident this alert correlates to.
        source_type: Alert source (e.g. 'grafana', 'pagerduty', 'datadog').
        source_alert_id: Numeric alert ID from the source-specific table.
        alert_title: Title or summary of the incoming alert.
        alert_service: Service name from the alert.
        alert_severity: Severity label (e.g. 'critical').
        correlation_result: The CorrelationResult from AlertCorrelator.correlate().
        alert_metadata: Dict with source-specific metadata.
        raw_payload: The complete raw webhook payload for context injection.
        org_id: Optional organization ID to include in the incident_alerts record.
    """
    # 1. Insert into incident_alerts
    cursor.execute(
        """INSERT INTO incident_alerts
           (user_id, org_id, incident_id, source_type, source_alert_id, alert_title, alert_service,
            alert_severity, correlation_strategy, correlation_score,
            correlation_details, alert_metadata)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            user_id,
            org_id,
            incident_id,
            source_type,
            source_alert_id,
            alert_title,
            alert_service,
            alert_severity,
            correlation_result.strategy,
            correlation_result.score,
            json.dumps(correlation_result.details),
            json.dumps(alert_metadata),
        ),
    )

    # 2. Update incident (increment count, add service to affected_services)
    bump_incident_alert_stats(cursor, incident_id, alert_service)

    # 3. Broadcast SSE notification
    try:
        from routes.incidents_sse import broadcast_incident_update_to_user_connections

        broadcast_incident_update_to_user_connections(
            user_id,
            {
                "type": "alert_correlated",
                "incident_id": str(incident_id),
                "source": source_type,
                "alert_title": alert_title,
                "correlation_score": correlation_result.score,
            },
            org_id=org_id,
        )
    except Exception as e:
        logger.warning("[CORRELATION] Failed to notify SSE: %s", e)

    # 4. Enqueue RCA context update if there's an active RCA session
    try:
        from chat.background.context_updates import enqueue_rca_context_update

        cursor.execute(
            """
            SELECT aurora_chat_session_id
            FROM incidents
            WHERE id = %s AND user_id = %s
            """,
            (incident_id, user_id),
        )
        row = cursor.fetchone()
        if row and row[0]:
            session_id = str(row[0])
            enqueue_rca_context_update(
                user_id=user_id,
                session_id=session_id,
                source=source_type,
                payload=raw_payload,
                incident_id=str(incident_id),
                event_id=str(source_alert_id) if source_alert_id else None,
            )
            logger.info(
                "[CORRELATION][RCA-UPDATE] Enqueued context update for correlated %s alert to session %s (incident=%s)",
                source_type,
                session_id,
                incident_id,
            )
    except Exception as e:
        logger.warning("[CORRELATION][RCA-UPDATE] Failed to enqueue context update: %s", e)

    logger.info(
        "[CORRELATION] Alert correlated to incident %s (source=%s, score=%.2f, strategy=%s)",
        incident_id,
        source_type,
        correlation_result.score,
        correlation_result.strategy,
    )


# ---------------------------------------------------------------------------
# Recurrence-detection integration (root-cause dedup layer 1)
# ---------------------------------------------------------------------------


def attach_correlation_hint(
    alert_metadata: Dict[str, Any], result: CorrelationResult
) -> None:
    """Stamp the rule correlator's decision onto alert_metadata as a hint.

    In live recurrence mode the correlator no longer attaches alerts; its
    score survives as ``alert_metadata["correlation_hint"]``, flows into
    ``incidents.alert_metadata`` via the existing INSERT, and is later read by
    the recurrence agent (and stored as recurrence_verdicts.correlator_score).
    """
    alert_metadata["correlation_hint"] = {
        "incident_id": str(result.incident_id) if result.incident_id else None,
        "score": result.score,
        "strategy": result.strategy,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }


def apply_correlation_outcome(
    cursor,
    user_id: str,
    incident_id: str,
    source_type: str,
    source_alert_id: int,
    alert_title: str,
    alert_service: str,
    alert_severity: str,
    correlation_result: CorrelationResult,
    alert_metadata: Dict[str, Any],
    raw_payload: Dict[str, Any],
    org_id: Optional[str] = None,
    hint_only_eligible: bool = True,
) -> bool:
    """Apply a positive correlation according to RECURRENCE_DETECTION_MODE.

    off/shadow: legacy behavior — attach the alert to the existing incident
    (handle_correlated_alert) and return True (caller commits and skips
    incident creation).
    If the incident has stopped being open since the correlator read it,
    nothing is attached and the return is False.

    live: the rule correlator becomes hint-only — stamp the hint onto
    alert_metadata and return False (caller falls through to normal incident
    creation; the mutated dict reaches incidents.alert_metadata via the
    existing INSERT). The recurrence agent decides grouping after the
    investigation completes.

    hint_only_eligible: pass False when the caller's fall-through path would
    NOT create an incident for this event (RCA disabled, result/status outside
    the incident-creation gate). Hint-only mode is meaningless without a
    subsequent investigation, so such events keep the legacy attach even in
    live mode — otherwise a correlated alert would be dropped entirely.
    """
    from services.correlation.recurrence_config import is_live

    if not is_live() or not hint_only_eligible:
        # The correlator read the incident without a lock, and it can have
        # been resolved or merged since. Attaching to it now would leave the
        # alert on an incident nobody is working: no investigation, nothing
        # open. The row lock makes this wait for a resolve that is under way;
        # an incident that is no longer open is not attached to, and the
        # caller goes on as for an alert that matched nothing.
        cursor.execute(
            "SELECT 1 FROM incidents WHERE id = %s AND status = 'investigating' FOR UPDATE",
            (incident_id,),
        )
        if not cursor.fetchone():
            logger.info("[CORRELATION] Incident %s is no longer open; alert not attached", incident_id)
            return False
        handle_correlated_alert(
            cursor=cursor,
            user_id=user_id,
            incident_id=incident_id,
            source_type=source_type,
            source_alert_id=source_alert_id,
            alert_title=alert_title,
            alert_service=alert_service,
            alert_severity=alert_severity,
            correlation_result=correlation_result,
            alert_metadata=alert_metadata,
            raw_payload=raw_payload,
            org_id=org_id,
        )
        return True

    attach_correlation_hint(alert_metadata, correlation_result)
    logger.info(
        "[CORRELATION] Live recurrence mode: hint-only for alert '%s' "
        "(would have attached to incident %s, score=%.2f)",
        alert_title,
        incident_id,
        correlation_result.score,
    )
    return False
