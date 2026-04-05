"""Settings, read from environment variables prefixed with ``SUPPORTDESK_`` (or a ``.env`` file)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Provider = Literal["gemini", "ollama", "offline"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SUPPORTDESK_", env_file=".env", extra="ignore")

    # --- model providers -------------------------------------------------------------------------
    # Tried in order; the next one is used when a call fails (quota, network). "offline" is the
    # deterministic rule-based planner used in CI and for demos without a key.
    providers: list[Provider] = Field(default_factory=lambda: list[Provider](["gemini", "ollama"]))
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    gemini_model: str = "gemini-3.5-flash-lite"
    ollama_model: str = "qwen2.5:7b"
    ollama_base_url: str = "http://localhost:11434"
    temperature: float = 0.0
    # Recorded model responses ("cassettes") for evals: off, record or replay.
    cassette_mode: Literal["off", "record", "replay"] = "off"
    cassette_path: Path = Path("eval/cassettes/gemini.jsonl")

    # --- cost and abuse limits ---------------------------------------------------------------------
    daily_llm_call_budget: int = 200
    max_agent_steps: int = 6
    max_message_chars: int = 2000
    rate_limit_per_10_min: int = 20

    # --- business rules (enforced in code, never by the prompt) --------------------------------------
    refund_approval_threshold_eur: float = 50.0
    refund_hard_limit_eur: float = 1000.0
    return_window_days: int = 30

    # --- storage ------------------------------------------------------------------------------------
    data_dir: Path = Path("data")

    # --- policy knowledge (MCP server) ---------------------------------------------------------------
    # "local": BM25 over the bundled policy documents. "docqa": ask a running grounded-doc-qa service.
    policy_backend: Literal["local", "docqa"] = "local"
    docqa_url: str = "http://localhost:8000"

    # --- operations ---------------------------------------------------------------------------------
    # Token for the approvals API. When empty, approvals are open (local use and the public demo).
    admin_token: SecretStr | None = None
    langfuse_public_key: str | None = Field(default=None, validation_alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: SecretStr | None = Field(default=None, validation_alias="LANGFUSE_SECRET_KEY")
    langfuse_host: str = Field(default="https://cloud.langfuse.com", validation_alias="LANGFUSE_HOST")
    environment: str = "local"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "store.db"

    @property
    def checkpoint_path(self) -> Path:
        return self.data_dir / "checkpoints.db"

    @property
    def tracing_enabled(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
