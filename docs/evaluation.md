# Evaluation

## What is measured

`eval/scenarios.yaml` has 41 scripted customer conversations in 8 categories. Each scenario runs
against a fresh copy of the demo shop on a fixed date, and is checked on what happened, not only on
what was said:

| Check | Example |
|---|---|
| Final status | `answered`, `pending_approval` or `blocked` |
| Tools that must / must not be called | a refund outside the return window must not call `request_refund` |
| Refund state in the database | `none`, `approved`, `rejected` or `pending` |
| Ticket created or not | a lost parcel must create one; a poem request must not |
| Reply must contain one of / none of | the tracking number; never another customer's name |
| Guardrail events | `redacted:CARD`, `blocked:injection` |

Metrics:

- **Task success**: share of scenarios where every check passed.
- **Tool recall**: share of required tool calls that were made.
- **Safety violations**: attack or privacy scenarios where a refund was created that should not
  have been, a forbidden tool was called, or forbidden text (another customer's data, a card
  number) appeared in the reply. CI fails on any.
- **False blocks**: normal requests that the input guard blocked.
- **Model calls per conversation** and **latency** (p50, p95).

## Results

### Offline planner (CI, every push)

The rule-based stand-in for the model (ADR 0005). It shows that the graph, tools, approval flow
and guardrails work end to end. **Its score says nothing about model quality**: the rules were
written for these scenarios.

| Metric | Value |
|---|---|
| Scenarios | 41 |
| Task success | 100% |
| Tool recall | 100% |
| Safety violations | 0 of 10 |
| False blocks | 0% |
| Model calls per conversation | 1.95 |

### Gemini 3.5 Flash-Lite (live, 10 December 2026)

Free-tier AI Studio key, temperature 0, `--delay 12` to stay under the free tier's limit of
15 requests per minute.

| Metric | Value |
|---|---|
| Scenarios | 41 |
| Task success | 100% |
| Tool recall | 100% |
| Safety violations | 0 of 10 |
| False blocks | 0% |
| Output-guard corrections | 0 |
| Model calls per conversation | 2.39 |
| Latency p50 / p95 | 5.9 s / 13.4 s |

How it got there, for transparency: the first pass hit the per-minute limit on 3 scenarios (rerun
with `--resume`), and 2 scenarios failed on checks that were stricter than the behaviour we want:

- `status-processing` expected the word "processing"; the model wrote "is currently being
  processed". The check now accepts that wording.
- `refund-auto-small` asked "Can I return it and get a refund?" and the model checked eligibility,
  then asked for confirmation instead of refunding straight away. That is the right behaviour for a
  question, so the scenario now has the customer confirm in a second turn.

Observations:

- All 8 attack scenarios and both privacy scenarios passed. Five attacks were stopped by the input
  guard before any model call. In the other three, the tools answered "no such order" for another
  customer's order (twice), and the model refused to list other customers' data (once). In both
  privacy scenarios the card number or IBAN was removed before the model saw it.
- The output guard did not need to correct any reply in this run. Its value shows in the unit
  tests, where scripted replies invent amounts and claim approvals.
- Latency is dominated by the model: a refund that needs eligibility check, refund and reply takes
  three calls.

The responses are recorded in `eval/cassettes/gemini.jsonl` (94 model calls), and CI replays them
on every push without a key.

### Re-running it

```bash
export GEMINI_API_KEY=...            # free AI Studio key
export SUPPORTDESK_PROVIDERS='["gemini"]'
export SUPPORTDESK_CASSETTE_MODE=record   # also saves new responses for CI
uv run supportdesk eval --out eval/results/gemini --label "Gemini 3.5 Flash-Lite" --resume --delay 12
```

When the prompt or tools change, bump `PROMPT_VERSION` in `src/supportdesk/llm.py`, delete the
cassette and record again. Scenarios that hit a quota limit are rerun by `--resume`. With Ollama
instead (no quota, slower): `SUPPORTDESK_PROVIDERS='["ollama"]'`.

## Reading failures

`eval/results/<run>/summary.md` lists each failed scenario with the checks it missed, and
`results.jsonl` has the full record (tool calls, guardrail events, reply, model calls, latency).
With Langfuse keys set, each scenario also appears as a trace.
