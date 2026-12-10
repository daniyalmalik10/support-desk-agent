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

### Gemini (live)

**Not run yet.** The numbers will go here, with the date and model, once a live run is done:

```bash
export GEMINI_API_KEY=...            # free AI Studio key
export SUPPORTDESK_PROVIDERS='["gemini"]'
export SUPPORTDESK_CASSETTE_MODE=record   # also saves the responses for CI
uv run supportdesk eval --out eval/results/gemini --label "Gemini 3.5 Flash-Lite" --resume --delay 5
```

The run needs about 80 to 120 model calls. If the free daily quota runs out, scenarios fail with a
quota error; run the same command again the next day and `--resume` reruns only those. Commit
`eval/cassettes/gemini.jsonl` afterwards, and CI replays the recorded responses on every push.

With Ollama instead (no quota, slower): `SUPPORTDESK_PROVIDERS='["ollama"]'`.

## Reading failures

`eval/results/<run>/summary.md` lists each failed scenario with the checks it missed, and
`results.jsonl` has the full record (tool calls, guardrail events, reply, model calls, latency).
With Langfuse keys set, each scenario also appears as a trace.
