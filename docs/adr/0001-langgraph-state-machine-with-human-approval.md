# ADR 0001: A LangGraph state machine, with refunds paused for human approval

**Status:** accepted, December 2026

## Context
The agent takes actions that cost money (refunds). Some must be checked by a person first, and that
person may answer hours later, after the process has restarted. A plain tool-calling loop
(`while tool_calls: run tools`) has no place to stop, store the conversation and continue later,
and no place to put checks between the model and the customer.

## Decision
- The agent is an explicit `StateGraph`: `input_guard -> agent <-> tools -> output_guard`. Each
  guardrail is a node, so it shows up as its own step in traces and can be tested on its own.
- `request_refund` calls `interrupt()` for refunds above €50. The graph stops, the checkpointer
  (SQLite) stores the state, and the API answers "pending approval". A reviewer's decision resumes
  the graph with `Command(resume=...)`, and the model writes the final reply from the outcome.
- LangGraph re-runs an interrupted node from the start on resume, so the refund row is written
  idempotently under a key made of the thread and the tool-call id.
- The customer comes from `ToolRuntime.context`, set by the API from the session. It is never a
  tool argument, so the model cannot choose whose data it reads.
- Hard limits stop runaway loops: at most 6 model calls per customer message, and a daily
  model-call budget shared by all users.

## Consequences
- Approval works across restarts and across instances that share the checkpoint database.
- While a refund is pending, the conversation is locked (HTTP 409); the customer cannot pile up
  messages the agent would answer out of order.
- `create_react_agent` would have been fewer lines, but its loop hides the places where the
  guardrails and the approval step sit. The explicit graph is under 200 lines, including the guardrail nodes, and easier to reason about.
