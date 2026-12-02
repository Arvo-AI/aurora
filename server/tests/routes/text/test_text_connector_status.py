"""The Text Messages connector card: connected once a member confirmed a number."""

from routes import connector_status as status
from utils.notifications import text_recipients, text_service


def _set_up(monkeypatch, configured: bool, numbers: int):
    monkeypatch.setattr(text_service, "is_text_configured", lambda: configured)
    monkeypatch.setattr(text_recipients, "confirmed_count", lambda org_id: numbers)


def test_connected_when_a_number_is_confirmed(monkeypatch):
    _set_up(monkeypatch, configured=True, numbers=2)
    assert status._check_text("org-1") == {"connected": True, "numbers": 2}


def test_not_connected_without_a_confirmed_number(monkeypatch):
    _set_up(monkeypatch, configured=True, numbers=0)
    assert status._check_text("org-1") == {"connected": False, "numbers": 0}


def test_not_connected_when_texting_is_not_set_up(monkeypatch):
    _set_up(monkeypatch, configured=False, numbers=3)
    assert status._check_text("org-1") == {"connected": False}


def test_not_connected_without_an_organization(monkeypatch):
    _set_up(monkeypatch, configured=True, numbers=3)
    assert status._check_text("") == {"connected": False}
