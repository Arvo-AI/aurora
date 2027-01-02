"""What a tool result hands the model when it carries text, structured data or both."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from connectors.mcp_connector.client import flatten_content

NO_CONTENT = "(tool returned no content)"


def _text(*texts):
    return [SimpleNamespace(text=t) for t in texts]


def _result(content=(), structuredContent=None, isError=False):
    return SimpleNamespace(
        content=list(content), structuredContent=structuredContent, isError=isError
    )


@pytest.mark.parametrize("content", [[], _text("")])
def test_structured_only_result_is_returned_as_json(content):
    structured = {"items": [1, 2], "next": None}
    result = _result(content=content, structuredContent=structured)

    assert flatten_content(result) == json.dumps(structured)


def test_text_takes_precedence_over_structured_content():
    result = _result(content=_text("hello"), structuredContent={"count": 3})

    assert flatten_content(result) == "hello"


def test_no_text_and_no_structured_content_reports_no_content():
    assert flatten_content(_result(content=[])) == NO_CONTENT


def test_error_with_structured_detail_reports_the_detail():
    result = _result(
        content=[], structuredContent={"reason": "quota"}, isError=True
    )

    detail = json.dumps({"reason": "quota"})

    assert flatten_content(result) == f"Tool reported an error: {detail}"


def test_error_without_any_detail_keeps_the_fallback():
    result = _result(content=[], isError=True)

    assert flatten_content(result) == "Tool reported an error: no detail provided"


def test_structured_content_wins_over_a_binary_placeholder():
    blob = SimpleNamespace(resource=SimpleNamespace(text=None, blob="AAAA"))
    result = _result(content=[blob], structuredContent={"ok": True})

    assert flatten_content(result) == json.dumps({"ok": True})


def test_binary_placeholder_is_kept_when_nothing_else_is_returned():
    blob = SimpleNamespace(resource=SimpleNamespace(text=None, blob="AAAA"))

    assert flatten_content(_result(content=[blob])) == "[binary content omitted]"
