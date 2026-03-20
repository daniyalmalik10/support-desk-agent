"""Application service: runs conversations through the graph and handles refund approvals."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from supportdesk.config import Settings
from supportdesk.graph import INTERNAL, build_graph
from supportdesk.llm import ChatRunner, build_runner
from supportdesk.messages import text_of
from supportdesk.policy.search import PolicyIndex, format_hits
from supportdesk.store import Refund, Store, StoreError, euros
from supportdesk.tools import SHOP_TOOLS, AgentContext
from supportdesk.tracing import Tracer

log = logging.getLogger(__name__)

Status = Literal["answered", "pending_approval", "blocked"]


class ConversationBusy(Exception):
    """The conversation is waiting for a refund decision and cannot take new messages yet."""


@dataclass
class TurnResult:
    thread_id: str
    status: Status
    reply: str
    tool_calls: list[str] = field(default_factory=list)
    guard_events: list[str] = field(default_factory=list)
    llm_calls: int = 0
    pending: dict[str, Any] | None = None
    latency_ms: float = 0.0


def _thread_key(customer_id: str, thread_id: str) -> str:
    # The customer is part of the checkpoint key, so one customer can never load another's thread.
    return f"{customer_id}:{thread_id}"


def local_policy_tool() -> BaseTool:
    """In-process twin of the MCP policy tool, for tests and evals (no subprocess)."""
    from langchain_core.tools import tool

    index = PolicyIndex.default()

    @tool
    def search_policy(question: str) -> str:
        """Look up the shop's policies on returns, refunds, shipping, warranty and privacy."""
        return format_hits(index.search(question, k=3))

    return search_policy


async def load_policy_tools_over_mcp(stack: AsyncExitStack, settings: Settings) -> list[BaseTool]:
    """Start the policy MCP server as a subprocess and keep one session open for the app's life."""
    from langchain_mcp_adapters.client import MultiServerMCPClient
    from langchain_mcp_adapters.tools import load_mcp_tools

    env = {
        "PATH": os.environ.get("PATH", ""),
        "SUPPORTDESK_POLICY_BACKEND": settings.policy_backend,
        "SUPPORTDESK_DOCQA_URL": settings.docqa_url,
    }
    client = MultiServerMCPClient(
        {
            "policies": {
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-m", "supportdesk.policy.mcp_server"],
                "env": env,
            }
        }
    )
    session = await stack.enter_async_context(client.session("policies"))
    tools = await load_mcp_tools(session)
    log.info("loaded %d tool(s) over MCP: %s", len(tools), [t.name for t in tools])
    return tools


class SupportService:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        *,
        policy_tools: list[BaseTool],
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        runner: ChatRunner | None = None,
        tracer: Tracer | None = None,
        canary: str | None = None,
    ) -> None:
        self.settings, self.store = settings, store
        self.tools: list[BaseTool] = [*SHOP_TOOLS, *policy_tools]
        self.runner = runner or build_runner(settings, self.tools)
        self.tracer = tracer or Tracer(settings)
        self.graph = build_graph(self.runner, self.tools, checkpointer=checkpointer or InMemorySaver(), canary=canary)

    # --- conversations ---------------------------------------------------------------------------
    def _config(self, key: str, customer_id: str) -> RunnableConfig:
        return {
            "configurable": {"thread_id": key},
            "callbacks": self.tracer.callbacks(),
            "metadata": self.tracer.metadata(thread_id=key, customer_id=customer_id, tags=[self.runner.name]),
            "recursion_limit": 4 * self.settings.max_agent_steps + 8,
        }

    def _context(self, customer_id: str, key: str) -> AgentContext:
        return AgentContext(customer_id=customer_id, thread_id=key, store=self.store, settings=self.settings)

    async def chat(self, *, customer_id: str, thread_id: str, message: str) -> TurnResult:
        if self.store.customer(customer_id) is None:
            raise StoreError(f"Unknown customer {customer_id}.")
        key = _thread_key(customer_id, thread_id)
        config = self._config(key, customer_id)
        snapshot = await self.graph.aget_state(config)
        if snapshot.interrupts:
            raise ConversationBusy("This conversation is waiting for a refund decision by the support team.")
        before = len(snapshot.values.get("messages", [])) if snapshot.values else 0
        started = time.perf_counter()
        try:
            await self.graph.ainvoke(
                {"messages": [HumanMessage(message)]}, config, context=self._context(customer_id, key)
            )
        finally:
            await self._flush_traces()
        return await self._result(thread_id, config, before, started)

    async def _flush_traces(self) -> None:
        """Send this turn's traces before the response goes out.

        Cloud Run only gives the container CPU while a request is in flight, so a background
        exporter that waits to batch spans may never get to send them.
        """
        await asyncio.to_thread(self.tracer.flush)

    async def _result(self, thread_id: str, config: RunnableConfig, before: int, started: float) -> TurnResult:
        snapshot = await self.graph.aget_state(config)
        values = snapshot.values
        new = values["messages"][before:]
        tool_calls = [c["name"] for m in new if isinstance(m, AIMessage) for c in m.tool_calls]
        events = list(values.get("guard_events", []))
        latency = round((time.perf_counter() - started) * 1000, 1)
        if snapshot.interrupts:
            pending = dict(snapshot.interrupts[0].value)
            reply = (
                f"Your refund of {pending['amount']} for {pending['item']} needs a quick check by our support team. "
                "You'll see the decision here, usually within one business day."
            )
            return TurnResult(
                thread_id, "pending_approval", reply, tool_calls, events, values.get("llm_calls", 0), pending, latency
            )
        last = values["messages"][-1]
        status: Status = "blocked" if values.get("blocked") else "answered"
        return TurnResult(
            thread_id, status, text_of(last.content), tool_calls, events, values.get("llm_calls", 0), None, latency
        )

    async def history(self, *, customer_id: str, thread_id: str) -> list[dict[str, str]]:
        snapshot = await self.graph.aget_state({"configurable": {"thread_id": _thread_key(customer_id, thread_id)}})
        out: list[dict[str, str]] = []
        for m in (snapshot.values or {}).get("messages", []):
            if m.additional_kwargs.get(INTERNAL) or isinstance(m, ToolMessage):
                continue
            if isinstance(m, HumanMessage):
                out.append({"role": "customer", "text": text_of(m.content)})
            elif isinstance(m, AIMessage) and m.content and not m.tool_calls:
                out.append({"role": "assistant", "text": text_of(m.content)})
        if snapshot.interrupts:
            p = snapshot.interrupts[0].value
            out.append(
                {"role": "system", "text": f"Refund of {p['amount']} is waiting for review by the support team."}
            )
        return out

    # --- approvals -------------------------------------------------------------------------------
    def pending_approvals(self) -> list[dict[str, Any]]:
        rows = []
        for r in self.store.refunds(status="pending_approval"):
            customer = self.store.customer(r.customer_id) or {}
            rows.append(
                {
                    "refund_id": r.id,
                    "order_id": r.order_id,
                    "sku": r.sku,
                    "amount": euros(r.amount_cents),
                    "reason": r.reason,
                    "customer": customer.get("name", r.customer_id),
                    "created_at": r.created_at,
                }
            )
        return rows

    async def decide(self, *, refund_id: int, approved: bool, reviewer: str, note: str = "") -> TurnResult:
        refund = self._pending(refund_id)
        if refund.thread_id is None:  # refunds made outside a conversation have nothing to resume
            raise StoreError(f"Refund {refund_id} has no conversation to resume.")
        config = self._config(refund.thread_id, refund.customer_id)
        snapshot = await self.graph.aget_state(config)
        if not snapshot.interrupts:
            raise StoreError(f"Refund {refund_id} is not waiting for a decision.")
        before = len(snapshot.values["messages"])
        started = time.perf_counter()
        try:
            await self.graph.ainvoke(
                Command(resume={"approved": approved, "reviewer": reviewer, "note": note}),
                config,
                context=self._context(refund.customer_id, refund.thread_id),
            )
        finally:
            await self._flush_traces()
        thread_id = refund.thread_id.split(":", 1)[1]
        return await self._result(thread_id, config, before, started)

    def _pending(self, refund_id: int) -> Refund:
        for r in self.store.refunds(status="pending_approval"):
            if r.id == refund_id:
                return r
        raise StoreError(f"Refund {refund_id} is not waiting for a decision.")


async def open_service(settings: Settings, stack: AsyncExitStack, *, use_mcp: bool = True) -> SupportService:
    """Wire the production service: SQLite store, SQLite checkpoints, MCP policy server."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(settings.db_path)
    store.seed_demo_data()
    stack.callback(store.close)
    checkpointer = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(settings.checkpoint_path)))
    policy_tools = await load_policy_tools_over_mcp(stack, settings) if use_mcp else [local_policy_tool()]
    service = SupportService(settings, store, policy_tools=policy_tools, checkpointer=checkpointer)
    stack.callback(service.tracer.flush)
    return service
