"""Langfuse tracing. Off unless both Langfuse keys are set; every payload is redacted first."""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from supportdesk.config import Settings
from supportdesk.guardrails.pii import mask_for_tracing

log = logging.getLogger(__name__)


class Tracer:
    def __init__(self, settings: Settings) -> None:
        self.enabled = settings.tracing_enabled
        self._client: Any = None
        if not self.enabled or settings.langfuse_secret_key is None:
            return
        from langfuse import Langfuse

        self._client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
            host=settings.langfuse_host,
            environment=settings.environment,
            mask=mask_for_tracing,
        )
        log.info("Langfuse tracing on (%s)", settings.langfuse_host)

    def callbacks(self) -> list[BaseCallbackHandler]:
        if not self.enabled:
            return []
        from langfuse.langchain import CallbackHandler

        return [CallbackHandler()]

    @staticmethod
    def metadata(*, thread_id: str, customer_id: str, tags: list[str]) -> dict[str, Any]:
        return {"langfuse_session_id": thread_id, "langfuse_user_id": customer_id, "langfuse_tags": tags}

    def flush(self) -> None:
        if self._client is not None:
            self._client.flush()
