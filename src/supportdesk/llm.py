"""Chat model providers: Gemini (free tier), Ollama (local) and an offline rule-based planner.

Providers are tried in the configured order; when one fails (quota exhausted, network down), the
next one answers. Evals can record the real model's responses to a "cassette" file and replay them
later, so CI measures the real model's behaviour without spending quota (ADR 0005).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, message_to_dict, messages_from_dict
from langchain_core.runnables import Runnable, RunnableConfig
from langchain_core.tools import BaseTool

from supportdesk.config import Settings
from supportdesk.offline import RuleBasedChatModel

log = logging.getLogger(__name__)

# Bump when the system prompt or tool set changes in a way that should invalidate recorded responses.
PROMPT_VERSION = "2026-12-10.1"


class ChatRunner(Protocol):
    name: str

    async def ainvoke(self, messages: Sequence[BaseMessage], config: RunnableConfig | None = None) -> AIMessage: ...


class ConfigError(RuntimeError):
    pass


def _provider_models(settings: Settings) -> list[tuple[str, BaseChatModel]]:
    models: list[tuple[str, BaseChatModel]] = []
    for name in settings.providers:
        if name == "gemini":
            if settings.gemini_api_key is None:
                log.warning("GEMINI_API_KEY is not set; skipping the Gemini provider")
                continue
            from langchain_google_genai import ChatGoogleGenerativeAI

            models.append(
                (
                    f"gemini:{settings.gemini_model}",
                    ChatGoogleGenerativeAI(
                        model=settings.gemini_model,
                        api_key=settings.gemini_api_key,
                        temperature=settings.temperature,
                        # Fail fast on 429 so the next provider answers instead of the customer waiting.
                        max_retries=1,
                        timeout=30,
                    ),
                )
            )
        elif name == "ollama":
            from langchain_ollama import ChatOllama

            models.append(
                (
                    f"ollama:{settings.ollama_model}",
                    ChatOllama(
                        model=settings.ollama_model, base_url=settings.ollama_base_url, temperature=settings.temperature
                    ),
                )
            )
        elif name == "offline":
            models.append(("offline", RuleBasedChatModel()))
    if not models:
        raise ConfigError(
            "No chat model is available. Set GEMINI_API_KEY, run Ollama, or use SUPPORTDESK_PROVIDERS='[\"offline\"]'."
        )
    return models


class ProviderChain:
    """Tool-bound models with fallbacks, behind one ``ainvoke``."""

    def __init__(self, models: list[tuple[str, BaseChatModel]], tools: Sequence[BaseTool]) -> None:
        self.name = " -> ".join(n for n, _ in models)
        bound: list[Runnable[Any, BaseMessage]] = [m.bind_tools(list(tools)) for _, m in models]
        self._runnable = bound[0].with_fallbacks(bound[1:]) if len(bound) > 1 else bound[0]

    async def ainvoke(self, messages: Sequence[BaseMessage], config: RunnableConfig | None = None) -> AIMessage:
        result = await self._runnable.ainvoke(list(messages), config)
        if not isinstance(result, AIMessage):  # pragma: no cover - providers always return AIMessage
            raise TypeError(f"expected AIMessage, got {type(result).__name__}")
        return result


class CassetteMiss(LookupError):
    pass


def cassette_key(messages: Sequence[BaseMessage], tools: Sequence[BaseTool]) -> str:
    """Hash of what the model saw, minus things that change between runs.

    The system prompt carries a random canary and is versioned by PROMPT_VERSION instead; tool call
    ids are random per provider, so only tool names and arguments count.
    """
    convo = []
    for m in messages:
        if isinstance(m, SystemMessage):
            continue
        entry: dict[str, Any] = {"type": m.type, "content": m.content}
        if isinstance(m, AIMessage) and m.tool_calls:
            entry["tool_calls"] = [{"name": c["name"], "args": c["args"]} for c in m.tool_calls]
        convo.append(entry)
    payload = json.dumps(
        {"v": PROMPT_VERSION, "tools": sorted(t.name for t in tools), "messages": convo}, sort_keys=True, default=str
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


class CassetteRunner:
    """Record a runner's responses to a JSONL file, or replay them without calling any model."""

    def __init__(self, inner: ChatRunner | None, path: Path, mode: str, tools: Sequence[BaseTool]) -> None:
        self.name = f"replay:{path.name}" if mode == "replay" else f"record:{inner.name if inner else '?'}"
        self._inner, self._path, self._mode, self._tools = inner, path, mode, tools
        self._lock = threading.Lock()
        self._tape: dict[str, dict[str, Any]] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    self._tape[row["key"]] = row["message"]

    async def ainvoke(self, messages: Sequence[BaseMessage], config: RunnableConfig | None = None) -> AIMessage:
        key = cassette_key(messages, self._tools)
        if key in self._tape:
            (msg,) = messages_from_dict([self._tape[key]])
            if not isinstance(msg, AIMessage):
                raise CassetteMiss(f"recorded entry {key} is not a model reply")
            return msg
        if self._mode == "replay" or self._inner is None:
            raise CassetteMiss(f"no recorded response for {key}; re-record with SUPPORTDESK_CASSETTE_MODE=record")
        msg = await self._inner.ainvoke(messages, config)
        record = message_to_dict(msg)
        # Keep the tape small and stable: drop provider metadata that changes on every call.
        record["data"].pop("response_metadata", None)
        record["data"].pop("usage_metadata", None)
        record["data"].pop("id", None)
        with self._lock:
            self._tape[key] = record
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"key": key, "message": record}, ensure_ascii=False) + "\n")
        return msg


def build_runner(settings: Settings, tools: Sequence[BaseTool]) -> ChatRunner:
    if settings.cassette_mode == "replay":
        return CassetteRunner(None, settings.cassette_path, "replay", tools)
    chain = ProviderChain(_provider_models(settings), tools)
    if settings.cassette_mode == "record":
        return CassetteRunner(chain, settings.cassette_path, "record", tools)
    return chain
