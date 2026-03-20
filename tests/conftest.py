from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import date

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import RunnableConfig

from supportdesk.config import Settings
from supportdesk.service import SupportService, local_policy_tool
from supportdesk.store import Store

TODAY = date(2026, 1, 15)


class ScriptedRunner:
    """Returns prepared replies in order and records what the model was shown."""

    name = "scripted"

    def __init__(self, *replies: AIMessage) -> None:
        self.replies = list(replies)
        self.seen: list[list[BaseMessage]] = []

    async def ainvoke(self, messages: Sequence[BaseMessage], config: RunnableConfig | None = None) -> AIMessage:
        self.seen.append(list(messages))
        if not self.replies:
            raise AssertionError("the model was called more often than scripted")
        return self.replies.pop(0)


def tool_call(name: str, call_id: str = "c1", **args: object) -> AIMessage:
    return AIMessage("", tool_calls=[{"name": name, "args": dict(args), "id": call_id}])


@pytest.fixture
def settings() -> Settings:
    return Settings(providers=["offline"], _env_file=None)


@pytest.fixture
def store() -> Iterator[Store]:
    s = Store(":memory:", today=TODAY)
    s.seed_demo_data()
    yield s
    s.close()


@pytest.fixture
def service(settings: Settings, store: Store) -> SupportService:
    return SupportService(settings, store, policy_tools=[local_policy_tool()], canary="CANARY-123")


def scripted_service(settings: Settings, store: Store, *replies: AIMessage) -> tuple[SupportService, ScriptedRunner]:
    runner = ScriptedRunner(*replies)
    svc = SupportService(settings, store, policy_tools=[local_policy_tool()], runner=runner, canary="CANARY-123")
    return svc, runner
