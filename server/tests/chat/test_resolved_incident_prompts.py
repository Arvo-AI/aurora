"""What the report writer and the next-step recommender are told about an
incident that is already resolved.

Neither was told. Both wrote for an open incident, so a report produced after
the resolve still ended in "acknowledge the incident" and "restore service",
and that text went out in the PagerDuty note and the incident.io update.
"""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

import chat.background.recommender as recommender
import chat.background.summarization as summarization

INCIDENT = "0b0e4b6c-3a0e-4d53-9b4e-0d2b5a6f1c11"
RESOLVED_AT = "2026-12-15T10:42:00+00:00"
NO_RESOLVE_STEPS = "Do NOT tell the reader to acknowledge, triage, escalate, mitigate, resolve or close"


def _summary_prompt(**overrides):
    args = {
        "source_type": "pagerduty",
        "alert_title": "Checkout latency",
        "severity": "high",
        "service": "checkout",
        "triggered_at": "2026-12-15T10:00:00+00:00",
        "investigation_transcript": "user: what happened\nassistant: the pool was exhausted",
    }
    args.update(overrides)
    return summarization._build_summary_prompt_with_chat(**args)


def _citations():
    from chat.background.citation_extractor import Citation

    return [Citation(index=1, tool_name="cloud_exec", command="kubectl get pods", output="Running",
                     timestamp=datetime(2026, 12, 15, 10, 5), tool_call_id="call-1")]


@pytest.mark.parametrize("with_citations", [False, True])
def test_resolved_incident_prompt_forbids_resolve_steps(with_citations):
    prompt = _summary_prompt(
        resolved=True, resolved_at=RESOLVED_AT,
        citations=_citations() if with_citations else None,
    )

    assert f"- Status: RESOLVED at {RESOLVED_AT}" in prompt
    assert NO_RESOLVE_STEPS in prompt
    # With the alert's own facts, ahead of the evidence and the writing rules.
    assert prompt.index("- Status: RESOLVED") < prompt.index("Suggested Next Steps")
    assert prompt.index("- Triggered at:") < prompt.index("- Status: RESOLVED")


@pytest.mark.parametrize("with_citations", [False, True])
def test_open_incident_prompt_is_unchanged(with_citations):
    citations = _citations() if with_citations else None

    prompt = _summary_prompt(citations=citations)

    assert "RESOLVED" not in prompt
    assert prompt == _summary_prompt(citations=citations, resolved=False, resolved_at=RESOLVED_AT)


def test_a_resolved_incident_with_no_recorded_time_is_still_resolved():
    prompt = _summary_prompt(resolved=True, resolved_at=None)

    assert "- Status: RESOLVED\n" in prompt
    assert NO_RESOLVE_STEPS in prompt


def _basics_for(monkeypatch, status, resolved_at):
    cursor = MagicMock()
    cursor.fetchone.return_value = (
        "pagerduty", "Checkout latency", "high", "checkout", datetime(2026, 12, 15, 10, 0), 0, {},
        status, resolved_at,
    )
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(summarization, "db_pool", pool)
    monkeypatch.setattr(summarization, "set_rls_context", lambda *a, **k: "org-1")
    return summarization._fetch_incident_basics(INCIDENT, user_id="user-1"), cursor


def test_the_report_writer_reads_the_resolved_state(monkeypatch):
    basics, cursor = _basics_for(monkeypatch, "resolved", datetime(2026, 12, 15, 10, 42))

    assert "status, resolved_at" in cursor.execute.call_args[0][0]
    assert basics["resolved"] is True
    assert basics["resolved_at"] == RESOLVED_AT


@pytest.mark.parametrize("status", ["investigating", "analyzed", "merged"])
def test_an_open_incident_is_not_reported_as_resolved(monkeypatch, status):
    # A reopened incident can carry a stale time on rows written before the
    # time was cleared on reopen; the status decides.
    basics, _ = _basics_for(monkeypatch, status, datetime(2026, 12, 15, 10, 42))

    assert basics["resolved"] is False
    assert basics["resolved_at"] is None


def _recommender_prompt(**overrides):
    args = {
        "service": "checkout",
        "alert_title": "Checkout latency",
        "severity": "high",
        "trace_context": "TRACE",
        "hypothesis_ledger": "LEDGER",
        "self_exec_results": "",
    }
    args.update(overrides)
    return recommender._build_recommender_prompt(**args)


def test_resolved_incident_recommender_prompt_forbids_resolve_steps():
    note = summarization.resolved_incident_note(RESOLVED_AT)

    prompt = _recommender_prompt(resolved_note=note)

    assert f"- Status: RESOLVED at {RESOLVED_AT}" in prompt
    assert NO_RESOLVE_STEPS in prompt
    assert prompt.index("- Status: RESOLVED") < prompt.index("THE THREE-CLASS INVARIANT")


def test_open_incident_recommender_prompt_is_unchanged():
    assert "RESOLVED" not in _recommender_prompt()


@pytest.mark.parametrize("status", ["complete", None])
def test_writing_the_report_records_when(monkeypatch, status):
    """`analyzed_at` is set once. A report rewritten later needs its own time,
    or nothing can say whether the incident was resolved before or after it."""
    cursor = MagicMock()
    cursor.rowcount = 1
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    pool = MagicMock()
    pool.get_admin_connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(summarization, "db_pool", pool)
    monkeypatch.setattr(summarization, "set_rls_context", lambda *a, **k: "org-1")

    summarization._update_incident_summary(INCIDENT, "report", status=status, user_id="user-1")

    sql = cursor.execute.call_args_list[0][0][0]
    assert "aurora_summary = %s" in sql
    assert "aurora_summary_at = CURRENT_TIMESTAMP" in sql
