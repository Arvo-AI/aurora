"""Self-heal for a rejected output-token limit (``_sampling_guard``).

Bedrock Converse stops a reply at 4096 output tokens unless the request sets a limit,
so Aurora now sends one. A model whose own ceiling is lower rejects it by stating the
ceiling; the adaptive subclass clamps to it and retries, with no per-model table.
"""
import asyncio
import importlib.util
import logging
import os

import pytest

_GUARD_PATH = os.path.join(
    os.path.dirname(__file__), os.pardir, os.pardir,
    "chat", "backend", "agent", "providers", "_sampling_guard.py",
)
# Bedrock's own wording, as returned for a model whose ceiling is 10000.
_LIMIT_ERROR = (
    "An error occurred (ValidationException) when calling the Converse operation: "
    "The maximum tokens you requested exceeds the model limit of 10000. "
    "Try again with a maximum tokens value that is lower than 10000."
)
_SAMPLING_ERROR = "ValidationException: temperature is deprecated for this model"
_LOG = logging.getLogger(__name__)


@pytest.fixture()
def guard():
    """Loaded by path so the test does not import the whole providers package."""
    spec = importlib.util.spec_from_file_location("_sampling_guard_under_test", _GUARD_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Model:
    def __init__(self, max_tokens=32000, temperature=0.4):
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.model_id = "some.model"


class _Base:
    """Stands in for a chat client: rejects a limit above 10000 and any temperature."""

    ceiling = 10000
    rejects_temperature = False

    def __init__(self, max_tokens=32000, temperature=None):
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.model_id = "some.model"
        self.calls = 0

    def _check(self):
        self.calls += 1
        if self.rejects_temperature and self.temperature is not None:
            raise ValueError(_SAMPLING_ERROR)
        if self.max_tokens is not None and self.max_tokens > self.ceiling:
            raise ValueError(_LIMIT_ERROR)

    def _generate(self, *args, **kwargs):
        self._check()
        return "ok"

    def _stream(self, *args, **kwargs):
        self._check()
        yield "a"
        yield "b"

    async def _agenerate(self, *args, **kwargs):
        self._check()
        return "ok"

    async def _astream(self, *args, **kwargs):
        self._check()
        yield "a"
        yield "b"


class TestClampRejectedOutputLimit:
    def test_clamps_to_the_ceiling_the_error_states(self, guard):
        model = _Model(max_tokens=32000)
        assert guard.clamp_rejected_output_limit(model, ValueError(_LIMIT_ERROR), _LOG) is True
        assert model.max_tokens == 10000

    def test_drops_the_limit_when_no_ceiling_is_stated(self, guard):
        model = _Model(max_tokens=32000)
        err = ValueError("input length and max_tokens exceed context limit: 190000 + 32000 > 200000")
        assert guard.clamp_rejected_output_limit(model, err, _LOG) is True
        assert model.max_tokens is None

    def test_same_rejection_at_the_ceiling_drops_the_limit(self, guard):
        model = _Model(max_tokens=10000)
        assert guard.clamp_rejected_output_limit(model, ValueError(_LIMIT_ERROR), _LOG) is True
        assert model.max_tokens is None

    def test_unrelated_error_is_left_alone(self, guard):
        model = _Model(max_tokens=32000)
        assert guard.clamp_rejected_output_limit(model, ValueError("ThrottlingException: Too many tokens"), _LOG) is False
        assert model.max_tokens == 32000

    def test_nothing_to_do_when_no_limit_is_set(self, guard):
        model = _Model(max_tokens=None)
        assert guard.clamp_rejected_output_limit(model, ValueError(_LIMIT_ERROR), _LOG) is False


class TestAdaptiveClass:
    def test_generate_retries_with_the_models_ceiling(self, guard):
        cls = guard.make_adaptive_sampling_cls(_Base, heal_output_limit=True)
        model = cls(max_tokens=32000)
        assert model._generate() == "ok"
        assert (model.max_tokens, model.calls) == (10000, 2)
        assert model._generate() == "ok"  # remembered: no second rejection
        assert model.calls == 3

    def test_both_fixes_in_one_call(self, guard):
        base = type("_BaseBoth", (_Base,), {"rejects_temperature": True})
        cls = guard.make_adaptive_sampling_cls(base, heal_output_limit=True)
        model = cls(max_tokens=32000, temperature=0.4)
        assert model._generate() == "ok"
        assert (model.temperature, model.max_tokens, model.calls) == (None, 10000, 3)

    def test_off_by_default_so_other_providers_are_unchanged(self, guard):
        cls = guard.make_adaptive_sampling_cls(_Base)
        model = cls(max_tokens=32000)
        with pytest.raises(ValueError, match="model limit of 10000"):
            model._generate()
        assert (model.max_tokens, model.calls) == (32000, 1)

    def test_sampling_heal_still_works_alone(self, guard):
        base = type("_BaseTemp", (_Base,), {"rejects_temperature": True})
        cls = guard.make_adaptive_sampling_cls(base)
        model = cls(max_tokens=None, temperature=0.4)
        assert model._generate() == "ok"
        assert (model.temperature, model.calls) == (None, 2)

    def test_falls_back_to_no_limit_when_the_clamp_is_rejected_too(self, guard):
        base = type("_BaseAnyLimit", (_Base,), {"ceiling": -1})  # rejects every limit
        cls = guard.make_adaptive_sampling_cls(base, heal_output_limit=True)
        model = cls(max_tokens=32000)
        assert model._generate() == "ok"  # clamp to 10000, then drop the limit
        assert (model.max_tokens, model.calls) == (None, 3)

    def test_a_rejection_no_fix_changes_is_raised(self, guard):
        class _AlwaysFails(_Base):
            def _check(self):
                self.calls += 1
                raise ValueError(_LIMIT_ERROR)

        cls = guard.make_adaptive_sampling_cls(_AlwaysFails, heal_output_limit=True)
        model = cls(max_tokens=32000)
        with pytest.raises(ValueError, match="model limit of 10000"):
            model._generate()
        assert (model.max_tokens, model.calls) == (None, 3)  # bounded, no retry loop

    def test_stream_retries_before_anything_is_yielded(self, guard):
        cls = guard.make_adaptive_sampling_cls(_Base, heal_output_limit=True)
        model = cls(max_tokens=32000)
        assert list(model._stream()) == ["a", "b"]
        assert (model.max_tokens, model.calls) == (10000, 2)

    def test_stream_does_not_retry_after_a_chunk(self, guard):
        class _Breaks(_Base):
            def _stream(self, *args, **kwargs):
                self.calls += 1
                yield "a"
                raise ValueError(_LIMIT_ERROR)

        cls = guard.make_adaptive_sampling_cls(_Breaks, heal_output_limit=True)
        model = cls(max_tokens=32000)
        seen = []
        with pytest.raises(ValueError):
            for chunk in model._stream():
                seen.append(chunk)
        assert (seen, model.calls, model.max_tokens) == (["a"], 1, 32000)

    def test_async_paths(self, guard):
        cls = guard.make_adaptive_sampling_cls(_Base, heal_output_limit=True)

        async def run():
            model = cls(max_tokens=32000)
            assert await model._agenerate() == "ok"
            assert (model.max_tokens, model.calls) == (10000, 2)
            streamed = cls(max_tokens=32000)
            assert [c async for c in streamed._astream()] == ["a", "b"]
            assert (streamed.max_tokens, streamed.calls) == (10000, 2)

        asyncio.run(run())
