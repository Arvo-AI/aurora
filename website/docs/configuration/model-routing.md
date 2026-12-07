---
id: model-routing
title: Model Routing
sidebar_label: Model Routing
---

# Model Routing

An alert investigation is mostly tool calls. On each one the model re-reads the whole context and writes a few hundred tokens, so the bill is input tokens, and the choice of model for those steps decides the cost. The conclusion is one or two calls at the end and needs the strongest model.

With model routing on, a cheap model gathers the evidence and the strong model writes the conclusion. Both run on the provider you already use (`LLM_PROVIDER_MODE`): a Bedrock install stays on Bedrock, a Vertex install on Vertex.

Routing applies to incident investigations started by an alert or by **Trigger RCA**. Chat, Slack and Teams conversations, actions, postmortems and PR reviews keep their model.

## How a routed investigation runs

1. The cheap model investigates with the same tools and prompt as before. When it has the evidence it writes a short draft instead of the report.
2. The strong model reviews. It receives the alert, every tool call with its output, and the draft, as one message, with no tools and a short prompt. If the evidence proves the draft, it writes the report.
3. If the review finds a gap (a fact the conclusion depends on is not in the tool output, or another cause fits as well), it says what to check. The cheap model runs those checks and the review reads the additions.
4. If the second review still finds a gap, or a review's report is cut off at the model's output limit, the strong model takes over with the tools and writes the report.
5. A small call on the strong model compares the cheap model's first draft and the report: `confirmed`, `refined` or `overturned`. The result goes into the org's record.

The review is one call on about half the tokens of a takeover, since the agent prompt and tool definitions are left out. Each model keeps its own prompt cache, so the one round trip back to the cheap model reads both caches instead of paying for the context again. After a takeover the run stays on the strong model.

If the strong model cannot be reached at all (the provider keeps failing after its retries), the cheap model writes the full report from its own evidence. The incident says the conclusion was not reviewed, and the run does not count for or against the cheap model unless someone rates it.

The strong model skips the review and takes over when the cheap model:

| Trigger | Default |
|---|---|
| repeats the same tool call | 3 times |
| gets only tool errors | 4 in a row |
| fails at the provider (after its retries) | once |
| reaches the step limit | 40 steps |
| nears its next price tier | 90,000 prompt tokens |

## What Aurora learns

Every routed investigation is recorded per kind of alert. Alerts are grouped by source and title with ids, pod hashes and counts removed, so the next `KubePodCrashLooping` on another worker pod counts as the same kind. HTTP status codes and names such as IPv4 or p99 are kept: a 401 alert and a 503 alert are different kinds.

| Record on this kind of alert | Next investigation |
|---|---|
| New, or drafts still being corrected | Cheap model gathers, strong model concludes |
| Drafts confirmed about 7 times in a row | Cheap model concludes alone. 15% of these runs are still reviewed by the strong model |
| A reviewed run is overturned, or someone marks the root cause wrong | Back to the strong model concluding, until five conclusions in a row hold |
| Cheap model failed on most of 6 or more runs | Strong model runs the whole investigation. 1 in 10 still tries the cheap model |

The record is per organization and uses the last 30 scored runs of each kind of alert within 90 days. With more than one cheap model configured, the one whose drafts hold up more often on that kind of alert gets more of the work.

Alerts with severity `critical` always get a strong-model conclusion.

Each incident shows which model did what, the verdict and the cost, with a **Root cause right?** control. A "No" counts against the cheap model when it concluded alone, and when the strong model concluded but agreed with its draft.

## Turning it on

Admins can turn it on per organization under **Monitor → Usage → Model routing**. The same panel shows what routing saved and the record per kind of alert.

Or set it for the whole install:

| Variable | Default | |
|---|---|---|
| `MODEL_ROUTING` | off | `true` routes alert investigations for every org that has not chosen otherwise |
| `MODEL_ROUTING_STRONG_MODEL` | `RCA_MODEL` | Model that concludes. Must be served by the provider in `LLM_PROVIDER_MODE` |
| `MODEL_ROUTING_CHEAP_MODELS` | per provider | Comma-separated models to gather with |
| `MODEL_ROUTING_STRONG_SEVERITIES` | `critical` | Comma-separated severities whose conclusion always comes from the strong model |
| `MODEL_ROUTING_ALLOW_CHEAP_SOLO` | `true` | `false` keeps the strong model on every conclusion |
| `MODEL_ROUTING_AUDIT_RATE` | `0.15` | Share of cheap-solo runs the strong model still reviews |
| `MODEL_ROUTING_MAX_GATHER_STEPS` | `40` | Gather steps before the strong model takes over |
| `MODEL_ROUTING_MAX_GATHER_PROMPT_TOKENS` | `90000` | The strong model takes over before the cheap model's prompt reaches this size |
| `MODEL_ROUTING_LOCKED` | off | `true` makes the env settings final and hides the per-org switch |

Routing with its defaults cannot raise the bill. The strong model is the one RCA already runs on, and an org admin cannot choose one that costs more than the models the operator set (`RCA_MODEL`, `MODEL_ROUTING_STRONG_MODEL`).

If `RCA_MODEL` is already a small model there is nothing cheaper to gather with, and routing stays off. Naming a larger model in `MODEL_ROUTING_STRONG_MODEL` turns it into a review of the small model's work: answers are checked by the larger model and each investigation costs more than before. The panel then shows an extra cost, not a saving.

Default cheap models:

| Provider | Gathers |
|---|---|
| Anthropic, Bedrock | Claude Haiku 5.5 |
| Google AI, Vertex | Gemini 3.5 Flash-Lite, Gemini 3.8 Flash |
| OpenAI | GPT-5.6 Luna |
| OpenRouter | Claude Haiku 5.5, GPT-5.6 Luna, Gemini 3.5 Flash-Lite |

A cheap model must cost at most a third of the strong model's input price and be served by the same provider, or it is dropped. To try another model, add its id to `MODEL_ROUTING_CHEAP_MODELS` (on OpenRouter any model id works; on Bedrock use `bedrock/<model-id>`). It starts with the strong model checking every draft, and the panel shows how it does.

Ollama installs are not routed: local models have no token cost.

## How savings are measured

Each model call is recorded with its real token counts. The baseline is the investigation on `RCA_MODEL` alone, the model it ran on before routing: the cheap model's calls repriced on that model with the same tokens and cache hits, plus the final answer as a cached read. The strong model's uncached read of the evidence and any verification calls it makes are counted as cost but left out of the baseline, so the saving shown is on the low side.
