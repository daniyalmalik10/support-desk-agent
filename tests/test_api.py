from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from supportdesk.api.app import create_app
from supportdesk.config import Settings
from supportdesk.service import SupportService


@pytest.fixture
def client(settings: Settings, service: SupportService) -> Iterator[TestClient]:
    with TestClient(create_app(settings, service)) as c:
        yield c


def test_health(client: TestClient) -> None:
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert "search_policy" in body["tools"]


def test_index_page(client: TestClient) -> None:
    assert "Support desk agent" in client.get("/").text


def test_customers_with_orders(client: TestClient) -> None:
    anna = client.get("/api/customers").json()[0]
    assert anna["name"] == "Anna Becker"
    assert anna["orders"]


def test_chat_and_history(client: TestClient) -> None:
    r = client.post("/api/chat", json={"customer_id": "C001", "message": "Where is my order 1043?"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "answered"
    assert body["tool_calls"] == ["get_order"]
    history = client.get(f"/api/threads/{body['thread_id']}", params={"customer_id": "C001"}).json()
    assert [m["role"] for m in history["messages"]] == ["customer", "assistant"]


def test_approval_flow(client: TestClient) -> None:
    r = client.post("/api/chat", json={"customer_id": "C001", "thread_id": "t1", "message": "Refund order 1042"}).json()
    assert r["status"] == "pending_approval"
    busy = client.post("/api/chat", json={"customer_id": "C001", "thread_id": "t1", "message": "hello"})
    assert busy.status_code == 409
    [pending] = client.get("/api/approvals").json()
    decided = client.post(f"/api/approvals/{pending['refund_id']}", json={"approved": True}).json()
    assert decided["status"] == "answered"
    assert "€89.99" in decided["reply"]
    assert client.get("/api/approvals").json() == []
    again = client.post(f"/api/approvals/{pending['refund_id']}", json={"approved": True})
    assert again.status_code == 404


def test_unknown_customer(client: TestClient) -> None:
    assert client.post("/api/chat", json={"customer_id": "C999", "message": "hi"}).status_code == 404


def test_message_length_limit(client: TestClient) -> None:
    r = client.post("/api/chat", json={"customer_id": "C001", "message": "x" * 2500})
    assert r.status_code == 422


def test_rate_limit(settings: Settings, service: SupportService) -> None:
    settings.rate_limit_per_10_min = 2
    with TestClient(create_app(settings, service)) as c:
        codes = [c.post("/api/chat", json={"customer_id": "C001", "message": "hi"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_admin_token_protects_approvals(settings: Settings, service: SupportService) -> None:
    settings.admin_token = SecretStr("s3cret")
    with TestClient(create_app(settings, service)) as c:
        assert c.get("/api/approvals").status_code == 401
        assert c.get("/api/approvals", headers={"X-Admin-Token": "s3cret"}).status_code == 200
