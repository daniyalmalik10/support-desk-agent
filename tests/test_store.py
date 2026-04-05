from __future__ import annotations

import pytest

from supportdesk.store import Store, StoreError, euros


def test_orders_are_scoped_to_the_customer(store: Store) -> None:
    assert store.order_for("C001", "1042").id == "1042"
    with pytest.raises(StoreError, match="No order 1060"):
        store.order_for("C001", "1060")  # belongs to C003: same answer as a missing order


def test_order_id_accepts_hash_prefix(store: Store) -> None:
    assert store.order_for("C001", " #1042 ").id == "1042"


@pytest.mark.parametrize(
    ("customer", "order", "eligible", "reason"),
    [
        ("C001", "1042", True, "days left"),
        ("C001", "1044", False, "return window is 30 days"),
        ("C001", "1043", False, "only delivered orders"),
        ("C002", "1052", False, "not returnable"),
        ("C004", "1070", False, "already exists"),
        ("C004", "1071", False, "cancelled"),
    ],
)
def test_return_eligibility(store: Store, customer: str, order: str, eligible: bool, reason: str) -> None:
    o = store.order_for(customer, order)
    result = store.return_eligibility(o, o.items[0], window_days=30)
    assert result.eligible is eligible
    assert reason in result.reason


def test_refund_creation_is_idempotent_per_key(store: Store) -> None:
    order = store.order_for("C001", "1042")
    kwargs = {
        "order": order,
        "item": order.items[0],
        "reason": "r",
        "status": "pending_approval",
        "thread_id": "t",
        "request_key": "k1",
    }
    first = store.create_refund(**kwargs)  # type: ignore[arg-type]
    second = store.create_refund(**kwargs)  # type: ignore[arg-type]
    assert first.id == second.id
    assert len(store.refunds(customer_id="C001")) == 1


def test_decide_refund_only_changes_pending(store: Store) -> None:
    order = store.order_for("C001", "1042")
    r = store.create_refund(
        order=order, item=order.items[0], reason="r", status="pending_approval", thread_id="t", request_key="k"
    )
    assert store.decide_refund(r.id, approved=False, reviewer="ops", note="worn").status == "rejected"
    # A second decision does not flip it.
    assert store.decide_refund(r.id, approved=True, reviewer="ops").status == "rejected"


def test_daily_llm_budget(store: Store) -> None:
    assert store.consume_llm_call(2)
    assert store.consume_llm_call(2)
    assert not store.consume_llm_call(2)
    assert store.llm_calls_today() == 2


def test_seed_is_run_once(store: Store) -> None:
    store.seed_demo_data()
    assert len(store.customers()) == 4


def test_euros_formatting() -> None:
    assert euros(8999) == "€89.99"
    assert euros(149900) == "€1,499.00"
