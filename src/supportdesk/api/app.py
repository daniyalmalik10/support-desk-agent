"""HTTP API and the demo web page."""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from supportdesk import __version__
from supportdesk.config import Settings, get_settings
from supportdesk.service import ConversationBusy, SupportService, open_service
from supportdesk.store import StoreError

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


class ChatIn(BaseModel):
    customer_id: str = Field(pattern=r"^C\d{3}$")
    thread_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    message: str = Field(min_length=1, max_length=4000)


class DecisionIn(BaseModel):
    approved: bool
    reviewer: str = Field(default="support", max_length=60)
    note: str = Field(default="", max_length=500)


class RateLimiter:
    """Sliding window per client. In memory: the demo runs as a single Cloud Run instance."""

    def __init__(self, limit: int, window_s: float = 600.0) -> None:
        self.limit, self.window = limit, window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        hits = self._hits[client]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


def _service(request: Request) -> SupportService:
    return request.app.state.service  # type: ignore[no-any-return]


# Module level: FastAPI resolves these annotations by name (the module uses postponed annotations).
Svc = Annotated[SupportService, Depends(_service)]


def _client_ip(request: Request) -> str:
    # Cloud Run sets X-Forwarded-For; the first entry is the caller.
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")


def create_app(settings: Settings | None = None, service: SupportService | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            app.state.service = service or await open_service(settings, stack)
            log.info("support agent ready, model chain: %s", app.state.service.runner.name)
            yield

    app = FastAPI(title="Support desk agent", version=__version__, lifespan=lifespan)
    limiter = RateLimiter(settings.rate_limit_per_10_min)

    def require_admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
        expected = settings.admin_token.get_secret_value() if settings.admin_token else ""
        if expected and not secrets.compare_digest(x_admin_token or "", expected):
            raise HTTPException(401, "Approvals need the X-Admin-Token header.")

    @app.get("/api/health")
    def health(service: Svc) -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "model": service.runner.name,
            "llm_calls_today": service.store.llm_calls_today(),
            "daily_llm_call_budget": settings.daily_llm_call_budget,
            "tracing": service.tracer.enabled,
            "tools": [t.name for t in service.tools],
        }

    @app.get("/api/customers")
    def customers(service: Svc) -> list[dict[str, Any]]:
        out = []
        for c in service.store.customers():
            orders = service.store.orders_for(c["id"])
            out.append(
                {
                    "id": c["id"],
                    "name": c["name"],
                    "orders": [
                        {"id": o.id, "status": o.status, "items": ", ".join(i.name for i in o.items)} for o in orders
                    ],
                }
            )
        return out

    @app.post("/api/chat")
    async def chat(body: ChatIn, request: Request, service: Svc) -> dict[str, Any]:
        if len(body.message) > settings.max_message_chars:
            raise HTTPException(422, f"Messages are limited to {settings.max_message_chars} characters.")
        if not limiter.allow(_client_ip(request)):
            raise HTTPException(429, "Too many messages. Please wait a few minutes.")
        thread_id = body.thread_id or uuid.uuid4().hex[:16]
        try:
            result = await service.chat(customer_id=body.customer_id, thread_id=thread_id, message=body.message)
        except ConversationBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        except StoreError as exc:
            raise HTTPException(404, str(exc)) from exc
        return asdict(result)

    @app.get("/api/threads/{thread_id}")
    async def thread(thread_id: str, customer_id: str, service: Svc) -> dict[str, Any]:
        return {"thread_id": thread_id, "messages": await service.history(customer_id=customer_id, thread_id=thread_id)}

    @app.get("/api/approvals", dependencies=[Depends(require_admin)])
    def approvals(service: Svc) -> list[dict[str, Any]]:
        return service.pending_approvals()

    @app.post("/api/approvals/{refund_id}", dependencies=[Depends(require_admin)])
    async def decide(refund_id: int, body: DecisionIn, service: Svc) -> dict[str, Any]:
        try:
            result = await service.decide(
                refund_id=refund_id, approved=body.approved, reviewer=body.reviewer, note=body.note
            )
        except StoreError as exc:
            raise HTTPException(404, str(exc)) from exc
        return asdict(result)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app
