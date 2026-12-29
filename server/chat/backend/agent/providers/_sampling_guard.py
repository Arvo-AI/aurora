"""
Shared sampling-parameter guard for chat-model providers.

Some Claude models (e.g. Anthropic Opus 4.7+) removed ``temperature`` / ``top_p`` /
``top_k`` and return a 400 when those params are sent — on the direct Anthropic API
(``"temperature is deprecated for this model"``) and on Bedrock Converse (a
``ValidationException`` naming the field). Aurora hardcodes ``temperature=0.4``, so any
call to such a model fails unless the param is dropped.

Rather than hardcode a per-model list (which would need updating for every future
model), we react to the model's own error: on a rejection whose message names a
sampling field, drop the offending params and retry once. :func:`make_adaptive_sampling_cls`
builds the thin adaptive subclass used by the Anthropic (``ChatAnthropic``), Bedrock-native
(``ChatBedrockConverse``), and Bedrock-gateway (OpenAI-compatible ``ChatOpenAI``) clients.

The same subclass can also heal a rejected output-token limit (``heal_output_limit=True``,
used by Bedrock native): Aurora sends an explicit limit there, and a model whose own
ceiling is lower answers with a validation error that states the ceiling. See
:func:`clamp_rejected_output_limit`.
"""

import copy
import logging
import re

logger = logging.getLogger(__name__)

# Bedrock Converse: "The maximum tokens you requested exceeds the model limit of 10000."
_MODEL_LIMIT_RE = re.compile(r"model limit of (\d+)")
# How an error names the output-token limit across providers.
_OUTPUT_LIMIT_MARKERS = ("max_tokens", "maxtokens", "maximum tokens", "max tokens")
# Distinct fixes one call can need: sampling params, a clamped limit, a dropped limit.
_MAX_HEALS = 3
# A call that passes one of these sends its own limit instead of the client's.
_CALL_LIMIT_KWARGS = {"max_tokens", "maxTokens", "inferenceConfig", "inference_config"}

# Sampling params some models accept and newer ones reject outright.
SAMPLING_FIELDS = ("temperature", "top_p", "top_k")


def _model_label(model) -> str:
    """Best-effort model identifier across client classes. Order matches
    ``llm.py``'s ``_model_label``: prefer ``model_name``, then ``model_id`` (the
    canonical attr on ChatBedrockConverse — ``.model`` there is only an input
    alias), then ``model``."""
    return (
        getattr(model, "model_name", None)
        or getattr(model, "model_id", None)
        or getattr(model, "model", None)
        or type(model).__name__
    )


def strip_rejected_sampling(model, err, logger) -> bool:
    """If ``err`` names a sampling param, clear the ones currently set on ``model``.

    Returns True only when something was actually stripped — so a retry differs from
    the failed call, and a second already-stripped call returns False (no retry loop).
    Errors that don't name a sampling field return False and should be re-raised.
    """
    msg = str(err).lower()
    if not any(field in msg for field in SAMPLING_FIELDS):
        return False
    stripped = False
    for field in SAMPLING_FIELDS:
        if getattr(model, field, None) is not None:
            setattr(model, field, None)
            stripped = True
    if stripped:
        logger.warning(
            "Model %s rejected a sampling parameter; retrying without it.",
            _model_label(model),
        )
    return stripped


def clamp_rejected_output_limit(model, sent, err, logger):
    """Return the client to retry with when ``err`` rejects the output-token limit
    ``sent`` by the failed call, or None to re-raise.

    When the error states the model's ceiling, it is stored on ``model``: it will not
    change. When it names the limit without a lower ceiling (e.g. input plus limit
    exceeds the context window), only this call goes without a limit, on a copy, so
    ``model`` keeps its own for later, shorter inputs. No per-model table to maintain.

    ``sent`` is read before the call, not from ``model`` afterwards: another call on
    the same client may have lowered it since.
    """
    if sent is None:
        return None
    msg = str(err).lower()
    if not any(marker in msg for marker in _OUTPUT_LIMIT_MARKERS):
        return None
    match = _MODEL_LIMIT_RE.search(msg)
    ceiling = int(match.group(1)) if match else 0
    if 0 < ceiling < sent:
        model.max_tokens = min(model.max_tokens, ceiling)
        retry, new_limit = model, model.max_tokens
    else:
        retry, new_limit = copy.copy(model), "the provider default for this call"
        retry.max_tokens = None
    logger.warning(
        "Model %s rejected an output limit of %s tokens; retrying with %s.",
        _model_label(model),
        sent,
        new_limit,
    )
    return retry


_adaptive_cache: dict = {}


def make_adaptive_sampling_cls(
    base_cls, *, wrap_async: bool = True, heal_output_limit: bool = False
):
    """Return (and cache) a subclass of ``base_cls`` that self-heals around rejected
    sampling params, reusing :func:`strip_rejected_sampling`.

    On an error naming a sampling field, the subclass strips it and retries once, then
    keeps it off for the life of the instance. Wraps the sync paths (``_generate`` /
    ``_stream``) always, and the async paths (``_agenerate`` / ``_astream``) when
    ``wrap_async`` is True. Pass ``wrap_async=False`` for a client whose async path
    dispatches to the sync one via ``BaseChatModel`` (e.g. ``ChatBedrockConverse``) —
    wrapping async there would retry twice. The deprecation 400 is raised before any
    tokens stream, and the streaming wrappers only retry when nothing has been yielded,
    so a retry never double-emits.

    With ``heal_output_limit=True`` the subclass also reacts to a rejected output-token
    limit via :func:`clamp_rejected_output_limit`. A call is retried once per distinct
    fix (at most ``_MAX_HEALS``); an error no fix applies to is re-raised unchanged,
    as is a rejected limit that the call itself passed.
    """
    cache_key = (base_cls, wrap_async, heal_output_limit)
    cached = _adaptive_cache.get(cache_key)
    if cached is not None:
        return cached

    def _heal(model, target, sent, kwargs, err):
        """The client to retry with after the first fix that applies; None means re-raise.
        ``target`` made the failed call: ``model``, or its copy without a limit."""
        if strip_rejected_sampling(target, err, logger):
            if target is not model:  # remember it on the client too
                strip_rejected_sampling(model, err, logger)
            return target
        if not heal_output_limit or _CALL_LIMIT_KWARGS & kwargs.keys():
            return None
        return clamp_rejected_output_limit(model, sent, err, logger)

    class _Adaptive(base_cls):
        """Drops or lowers params a model rejects, and remembers all but a limit that
        only did not fit one call."""

        def _generate(self, *args, **kwargs):
            target = self
            for _ in range(_MAX_HEALS):
                sent = getattr(target, "max_tokens", None)
                try:
                    return super(_Adaptive, target)._generate(*args, **kwargs)
                except Exception as err:  # noqa: BLE001
                    target = _heal(self, target, sent, kwargs, err)
                    if target is None:
                        raise
            return super(_Adaptive, target)._generate(*args, **kwargs)

        def _stream(self, *args, **kwargs):
            target = self
            for _ in range(_MAX_HEALS):
                sent = getattr(target, "max_tokens", None)
                yielded = False
                try:
                    for chunk in super(_Adaptive, target)._stream(*args, **kwargs):
                        yielded = True
                        yield chunk
                    return
                except Exception as err:  # noqa: BLE001
                    target = None if yielded else _heal(self, target, sent, kwargs, err)
                    if target is None:
                        raise
            yield from super(_Adaptive, target)._stream(*args, **kwargs)

        if wrap_async:

            async def _agenerate(self, *args, **kwargs):
                target = self
                for _ in range(_MAX_HEALS):
                    sent = getattr(target, "max_tokens", None)
                    try:
                        return await super(_Adaptive, target)._agenerate(*args, **kwargs)
                    except Exception as err:  # noqa: BLE001
                        target = _heal(self, target, sent, kwargs, err)
                        if target is None:
                            raise
                return await super(_Adaptive, target)._agenerate(*args, **kwargs)

            async def _astream(self, *args, **kwargs):
                target = self
                for _ in range(_MAX_HEALS):
                    sent = getattr(target, "max_tokens", None)
                    yielded = False
                    try:
                        async for chunk in super(_Adaptive, target)._astream(*args, **kwargs):
                            yielded = True
                            yield chunk
                        return
                    except Exception as err:  # noqa: BLE001
                        target = None if yielded else _heal(self, target, sent, kwargs, err)
                        if target is None:
                            raise
                async for chunk in super(_Adaptive, target)._astream(*args, **kwargs):
                    yield chunk

    _Adaptive.__name__ = f"_Adaptive{base_cls.__name__}"
    _Adaptive.__qualname__ = _Adaptive.__name__
    _adaptive_cache[cache_key] = _Adaptive
    return _Adaptive
