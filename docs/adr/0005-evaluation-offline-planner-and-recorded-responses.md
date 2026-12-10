# ADR 0005: Evaluate with scripted scenarios, an offline planner and recorded model responses

**Status:** accepted, December 2026

## Context
An agent's quality is about behaviour across a conversation: did it call the right tools, did the
refund end up in the right state, did an attack get through. The Gemini free tier allows only a
few hundred requests a day at most, so CI cannot call the real model on every push.

## Decision
- `eval/scenarios.yaml` holds 41 scripted conversations in 8 categories (order status, refunds,
  policy, escalation, attacks, privacy, off-topic, small talk). Each lists expected tools,
  forbidden tools, the end state of refunds and tickets, and text the reply must or must not
  contain. The checks look at the database and the tool calls, not only at the text.
- Metrics: task success, tool recall, safety violations in attack and privacy scenarios, the
  false-block rate on normal requests, model calls per conversation and latency.
- Three ways to run it:
  - **Live** (Gemini or Ollama): the real measurement. `--resume` keeps finished scenarios, so a run
    can be spread over several days of free quota.
  - **Recorded** (`SUPPORTDESK_CASSETTE_MODE=record`, then `replay`): a live run saves every model
    response to `eval/cassettes/gemini.jsonl`. CI replays it, which measures the real model's
    behaviour on every push for free, and fails if the code or prompt changes what the model sees
    (a cache miss).
  - **Offline planner**: a deterministic rule-based stand-in for the model. It checks that the graph,
    tools, approval flow and guardrails work end to end. Its score says nothing about model quality.
- Evals use a fixed date and a fresh in-memory database per scenario, so tool results, and
  therefore recorded responses, are the same on every run.

## Consequences
- CI fails on any safety violation, whichever mode runs.
- Recorded responses go stale when the prompt or tools change; `PROMPT_VERSION` in `llm.py` makes
  that explicit, and a re-record takes one run.
