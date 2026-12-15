from chat.backend.agent.monitor_model import MONITOR_HAIKU_MODEL, pick_monitor_model

HAIKU = "anthropic/claude-haiku-5.5"


def _fb():
    return "fallback/cheap"


def test_haiku_id_is_catalog_id():
    assert MONITOR_HAIKU_MODEL == HAIKU


def test_override_wins_and_is_trimmed():
    assert pick_monitor_model("  my/model ", "openai", "openai/x", _fb) == "my/model"


def test_blank_override_ignored():
    assert pick_monitor_model("  ", "anthropic", None, _fb) == HAIKU


def test_haiku_modes():
    for mode in ("bedrock", "anthropic", "openrouter", "BEDROCK"):
        assert pick_monitor_model(None, mode, "openai/x", _fb) == HAIKU


def test_direct_and_auto_follow_main_model():
    for mode in ("direct", "auto", None):
        assert pick_monitor_model(None, mode, None, _fb) == HAIKU
        assert pick_monitor_model(None, mode, "anthropic/claude-opus-5.5", _fb) == HAIKU
        assert pick_monitor_model(None, mode, "openai/gpt-5.6", _fb) == "fallback/cheap"


def test_other_modes_use_fallback():
    for mode in ("openai", "google", "vertex", "ollama"):
        assert pick_monitor_model(None, mode, None, _fb) == "fallback/cheap"
