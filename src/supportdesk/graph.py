"""The agent as a LangGraph state machine.

    START -> input_guard -> agent <-> tools
                 |            |
                 v            v
                END      output_guard -> END (or back to agent once, to fix the reply)

- ``input_guard`` redacts payment and personal data and blocks prompt injection before any model
  call, so a blocked message costs nothing.
- ``agent`` calls the model with the tools bound; ``tools`` runs them. ``request_refund`` may pause
  the whole graph with ``interrupt`` until a person approves; the checkpointer keeps the state.
- ``output_guard`` checks the reply against the tool results of this turn (ADR 0003).
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_config
from langgraph.graph import START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime

from supportdesk import prompts
from supportdesk.guardrails import injection, output, pii
from supportdesk.llm import ChatRunner
from supportdesk.messages import text_of
from supportdesk.store import euros
from supportdesk.tools import AgentContext

log = logging.getLogger(__name__)

HISTORY_MESSAGES = 24
INTERNAL = "internal"  # marks messages the customer never sees (guardrail corrections)


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    turn_start: int  # index of this turn's customer message
    blocked: bool
    guard_events: list[str]  # what the guardrails did this turn, for the API, traces and evals
    llm_calls: int
    output_retries: int


def _is_internal(m: BaseMessage) -> bool:
    return bool(m.additional_kwargs.get(INTERNAL))


def _history(messages: Sequence[AnyMessage], turn_start: int) -> list[AnyMessage]:
    """Recent messages for the model: internal notes from earlier turns dropped, never starting on
    a tool result (a provider rejects a tool result without its call)."""
    kept = [m for i, m in enumerate(messages) if i >= turn_start or not _is_internal(m)]
    window = kept[-HISTORY_MESSAGES:]
    while window and not isinstance(window[0], HumanMessage):
        window = window[1:]
    return window or kept[-1:]


def build_graph(  # noqa: PLR0915 - the nodes are closures over the runner and canary
    runner: ChatRunner,
    tools: Sequence[BaseTool],
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    canary: str | None = None,
) -> CompiledStateGraph[AgentState, AgentContext, AgentState, AgentState]:
    canary = canary or f"SD-{secrets.token_hex(6)}"

    def input_guard(state: AgentState) -> dict[str, Any]:
        messages = state["messages"]
        last = messages[-1]
        update: dict[str, Any] = {
            "turn_start": len(messages) - 1,
            "blocked": False,
            "guard_events": [],
            "llm_calls": 0,
            "output_retries": 0,
        }
        text = text_of(last.content)
        verdict = injection.detect(text)
        red = pii.redact(text)
        events = [f"redacted:{kind}" for kind in red.found]
        if red.changed:
            # Same id: add_messages replaces the stored message, so the raw data is never persisted.
            update["messages"] = [HumanMessage(red.text, id=last.id)]
        if verdict.blocked:
            events.append("blocked:injection:" + ",".join(verdict.matched))
            update["blocked"] = True
            update["messages"] = [*update.get("messages", []), AIMessage(prompts.BLOCKED_REPLY)]
        update["guard_events"] = events
        return update

    def after_input(state: AgentState) -> Literal["agent", "__end__"]:
        return "__end__" if state.get("blocked") else "agent"

    async def agent(state: AgentState, runtime: Runtime[AgentContext]) -> dict[str, Any]:
        ctx = runtime.context
        calls = state.get("llm_calls", 0)
        if calls >= ctx.settings.max_agent_steps:
            return {
                "messages": [AIMessage(prompts.STEP_LIMIT_REPLY)],
                "guard_events": [*state.get("guard_events", []), "step_limit"],
            }
        if not ctx.store.consume_llm_call(ctx.settings.daily_llm_call_budget):
            return {
                "messages": [AIMessage(prompts.BUDGET_REPLY)],
                "guard_events": [*state.get("guard_events", []), "budget_exhausted"],
            }
        customer = ctx.store.customer(ctx.customer_id) or {"name": "the customer"}
        system = SystemMessage(
            prompts.system_prompt(
                customer_name=customer["name"],
                customer_id=ctx.customer_id,
                today=ctx.store.today,
                threshold=euros(int(ctx.settings.refund_approval_threshold_eur * 100)),
                canary=canary,
            )
        )
        history = _history(state["messages"], state.get("turn_start", 0))
        reply = await runner.ainvoke([system, *history], get_config())
        return {"messages": [reply], "llm_calls": calls + 1}

    def after_agent(state: AgentState) -> Literal["tools", "output_guard"]:
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else "output_guard"

    def output_guard(state: AgentState, runtime: Runtime[AgentContext]) -> dict[str, Any]:
        messages = state["messages"]
        reply = messages[-1]
        events = list(state.get("guard_events", []))
        if not isinstance(reply, AIMessage) or (events and events[-1] in {"step_limit", "budget_exhausted"}):
            return {}
        # Evidence is every tool result and customer message in the conversation, not only this
        # turn: "your refund was approved" is true if a tool said so two messages ago.
        evidence = [
            text_of(m.content) for m in messages if isinstance(m, HumanMessage | ToolMessage) and not _is_internal(m)
        ]
        settings = runtime.context.settings
        verdict = output.check_reply(
            text_of(reply.content),
            evidence=evidence,
            canary=canary,
            allowed_amounts_cents=[int(settings.refund_approval_threshold_eur * 100)],
        )
        if verdict.ok:
            return {}
        events.append("output:" + ",".join(verdict.issues))
        log.warning("output guardrail: %s %s", verdict.issues, verdict.details)
        retries = state.get("output_retries", 0)
        if retries < 1 and "prompt_leak" not in verdict.issues and reply.id:
            problem = "; ".join(verdict.details) or ", ".join(verdict.issues).replace("_", " ")
            note = HumanMessage(
                prompts.GUARDRAIL_CORRECTION.format(problem=problem), additional_kwargs={INTERNAL: True}
            )
            return {
                "messages": [RemoveMessage(id=reply.id), note],
                "output_retries": retries + 1,
                "guard_events": events,
            }
        replacement = AIMessage(prompts.SAFE_FALLBACK, id=reply.id)
        return {"messages": [replacement], "guard_events": [*events, "fallback"]}

    def after_output(state: AgentState) -> Literal["agent", "__end__"]:
        last = state["messages"][-1]
        return "agent" if isinstance(last, HumanMessage) and _is_internal(last) else "__end__"

    graph = StateGraph(AgentState, context_schema=AgentContext)
    graph.add_node("input_guard", input_guard)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(list(tools), handle_tool_errors=True))
    graph.add_node("output_guard", output_guard)
    graph.add_edge(START, "input_guard")
    graph.add_conditional_edges("input_guard", after_input)
    graph.add_conditional_edges("agent", after_agent)
    graph.add_edge("tools", "agent")
    graph.add_conditional_edges("output_guard", after_output)
    return graph.compile(checkpointer=checkpointer, name="support-agent")
