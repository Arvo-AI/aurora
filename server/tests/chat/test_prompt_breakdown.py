from types import SimpleNamespace
"""The fixed-prompt size breakdown an investigation logs."""

from chat.backend.agent.prompt.breakdown import prompt_breakdown
from chat.backend.agent.prompt.schema import PromptSegments


def _segments(**kw):
    base = dict(
        system_invariant="s" * 100, provider_constraints="", regional_rules="r" * 10,
        ephemeral_rules="", long_documents_note="", provider_context="", prerequisite_checks="",
        terraform_validation="", model_overlay="", failure_recovery="",
    )
    base.update(kw)
    return PromptSegments(**base)


def test_breakdown_splits_memory_and_skips_empty_parts():
    segments = _segments(background_mode="b" * 50, knowledge_base_memory="m" * 300, is_rca_background=True)
    sizes = prompt_breakdown(segments, [], injected_memory_chars=120)
    assert sizes["memory_index"] == 180
    assert sizes["memory_selected"] == 120
    assert sizes["system_invariant"] == 100
    assert sizes["background_mode"] == 50
    assert "provider_constraints" not in sizes
    assert "knowledge_base_memory" not in sizes
    assert sizes["tools"] == 0
    assert sizes["tool_count"] == 0
    assert all(isinstance(v, int) for v in sizes.values())


def test_breakdown_counts_tool_schemas():
    from langchain_core.tools import StructuredTool

    def lookup(name: str) -> str:
        """Look a thing up by name."""
        return name

    sizes = prompt_breakdown(_segments(), [StructuredTool.from_function(lookup)])
    assert sizes["tool_count"] == 1
    assert sizes["tools"] > len("Look a thing up by name.")
    # A tool the converter cannot read is counted by what the model is told about it
    odd = SimpleNamespace(name="odd", description="does it")
    assert prompt_breakdown(_segments(), [odd])["tools"] == len("odd") + len("does it")


def test_breakdown_counts_only_what_the_assembled_prompt_holds():
    from chat.backend.agent.prompt.composer import assemble_system_prompt

    parts = dict(terraform_validation="TERRAFORM " * 5, failure_recovery="RECOVERY " * 5)
    investigation = _segments(is_rca_background=True, **parts)
    assert "TERRAFORM" not in assemble_system_prompt(investigation)
    assert not set(parts) & set(prompt_breakdown(investigation, []))
    chat = _segments(is_rca_background=False, **parts)
    assert "TERRAFORM" in assemble_system_prompt(chat)
    assert "RECOVERY" in assemble_system_prompt(chat)
    assert set(parts) <= set(prompt_breakdown(chat, []))
