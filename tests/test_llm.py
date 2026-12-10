from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from supportdesk.config import Settings
from supportdesk.llm import CassetteMiss, CassetteRunner, ConfigError, build_runner, cassette_key
from supportdesk.tools import SHOP_TOOLS
from tests.conftest import ScriptedRunner

pytestmark = pytest.mark.asyncio


def _convo(system: str, call_id: str) -> list:  # type: ignore[type-arg]
    return [
        SystemMessage(system),
        HumanMessage("where is 1042"),
        AIMessage("", tool_calls=[{"name": "get_order", "args": {"order_id": "1042"}, "id": call_id}]),
        ToolMessage("Order 1042", tool_call_id=call_id),
    ]


async def test_cassette_key_ignores_system_prompt_and_call_ids() -> None:
    assert cassette_key(_convo("a", "x1"), SHOP_TOOLS) == cassette_key(_convo("b", "y2"), SHOP_TOOLS)
    assert cassette_key(_convo("a", "x1"), SHOP_TOOLS) != cassette_key(_convo("a", "x1")[:2], SHOP_TOOLS)


async def test_record_then_replay(tmp_path: Path) -> None:
    tape = tmp_path / "tape.jsonl"
    inner = ScriptedRunner(AIMessage("Order 1042 was delivered."))
    recorder = CassetteRunner(inner, tape, "record", SHOP_TOOLS)
    first = await recorder.ainvoke(_convo("s", "x"))
    replay = CassetteRunner(None, tape, "replay", SHOP_TOOLS)
    again = await replay.ainvoke(_convo("other prompt", "z"))
    assert again.content == first.content
    with pytest.raises(CassetteMiss):
        await replay.ainvoke([HumanMessage("something new")])


async def test_no_provider_available_is_a_clear_error() -> None:
    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        build_runner(Settings(providers=["gemini"], gemini_api_key=None, _env_file=None), SHOP_TOOLS)


async def test_provider_chain_names_models() -> None:
    runner = build_runner(Settings(providers=["offline"], _env_file=None), SHOP_TOOLS)
    assert runner.name == "offline"
