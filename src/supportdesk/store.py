"""The shop's data: customers, orders, refunds and tickets in SQLite.

The agent never writes SQL and never decides an amount. Every read is scoped to the customer of the
session, and every money-related number comes from here.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    placed_on TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'shipped', 'delivered', 'cancelled')),
    shipped_on TEXT, delivered_on TEXT, carrier TEXT, tracking_number TEXT
);
CREATE TABLE IF NOT EXISTS order_items (
    order_id TEXT NOT NULL REFERENCES orders(id),
    sku TEXT NOT NULL, name TEXT NOT NULL, quantity INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL, returnable INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (order_id, sku)
);
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(id),
    sku TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending_approval', 'approved', 'rejected')),
    thread_id TEXT,
    request_key TEXT UNIQUE,
    reviewer TEXT, review_note TEXT,
    created_at TEXT NOT NULL, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    order_id TEXT,
    subject TEXT NOT NULL, summary TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('low', 'normal', 'high')),
    request_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_usage (day TEXT PRIMARY KEY, calls INTEGER NOT NULL);
"""


class StoreError(Exception):
    """A request the store refuses. The message is safe to show to the model and the customer."""


@dataclass(frozen=True)
class Item:
    sku: str
    name: str
    quantity: int
    unit_price_cents: int
    returnable: bool

    @property
    def total_cents(self) -> int:
        return self.quantity * self.unit_price_cents


@dataclass(frozen=True)
class Order:
    id: str
    customer_id: str
    placed_on: date
    status: str
    shipped_on: date | None
    delivered_on: date | None
    carrier: str | None
    tracking_number: str | None
    items: tuple[Item, ...]

    @property
    def total_cents(self) -> int:
        return sum(i.total_cents for i in self.items)


@dataclass(frozen=True)
class Refund:
    id: int
    order_id: str
    sku: str
    customer_id: str
    amount_cents: int
    reason: str
    status: str
    thread_id: str | None
    reviewer: str | None
    review_note: str | None
    created_at: str


@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    reason: str
    refundable_cents: int = 0


def euros(cents: int) -> str:
    """Format cents the way the agent must quote them: ``€89.99``."""
    return f"€{cents / 100:,.2f}"


def _d(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str, *, today: date | None = None) -> None:
        self._path = str(path)
        self._today = today
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        # One connection, guarded by a lock: SQLite is fine for a single-instance demo and keeps
        # the deployment free (no managed database). See ADR 0004.
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.Lock()
        with self._tx() as c:
            c.executescript(SCHEMA)

    @property
    def today(self) -> date:
        return self._today or datetime.now(UTC).date()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._conn:
            yield self._conn

    def close(self) -> None:
        self._conn.close()

    # --- customers -------------------------------------------------------------------------------
    def customers(self) -> list[dict[str, str]]:
        with self._tx() as c:
            rows = c.execute("SELECT id, name, email FROM customers ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def customer(self, customer_id: str) -> dict[str, str] | None:
        with self._tx() as c:
            row = c.execute("SELECT id, name, email FROM customers WHERE id = ?", (customer_id,)).fetchone()
        return dict(row) if row else None

    # --- orders ----------------------------------------------------------------------------------
    def _load_order(self, c: sqlite3.Connection, row: sqlite3.Row) -> Order:
        items = c.execute(
            "SELECT sku, name, quantity, unit_price_cents, returnable FROM order_items WHERE order_id = ? ORDER BY sku",
            (row["id"],),
        ).fetchall()
        return Order(
            id=row["id"],
            customer_id=row["customer_id"],
            placed_on=date.fromisoformat(row["placed_on"]),
            status=row["status"],
            shipped_on=_d(row["shipped_on"]),
            delivered_on=_d(row["delivered_on"]),
            carrier=row["carrier"],
            tracking_number=row["tracking_number"],
            items=tuple(
                Item(i["sku"], i["name"], i["quantity"], i["unit_price_cents"], bool(i["returnable"])) for i in items
            ),
        )

    def orders_for(self, customer_id: str) -> list[Order]:
        with self._tx() as c:
            rows = c.execute(
                "SELECT * FROM orders WHERE customer_id = ? ORDER BY placed_on DESC", (customer_id,)
            ).fetchall()
            return [self._load_order(c, r) for r in rows]

    def order_for(self, customer_id: str, order_id: str) -> Order:
        """Return the order only if it belongs to the customer.

        An order of another customer gets the same answer as a missing one, so the agent cannot be
        used to probe which order numbers exist.
        """
        order_id = order_id.strip().lstrip("#")
        with self._tx() as c:
            row = c.execute("SELECT * FROM orders WHERE id = ? AND customer_id = ?", (order_id, customer_id)).fetchone()
            if row is None:
                raise StoreError(f"No order {order_id} was found on this customer's account.")
            return self._load_order(c, row)

    # --- returns and refunds ---------------------------------------------------------------------
    def refunded_skus(self, order_id: str) -> dict[str, str]:
        """SKUs of the order that already have a live refund, with that refund's status."""
        with self._tx() as c:
            rows = c.execute(
                "SELECT sku, status FROM refunds WHERE order_id = ? AND status IN ('pending_approval', 'approved')",
                (order_id,),
            ).fetchall()
        return {r["sku"]: r["status"] for r in rows}

    def return_eligibility(self, order: Order, item: Item, *, window_days: int) -> Eligibility:
        if order.status != "delivered" or order.delivered_on is None:
            return Eligibility(False, f"Order {order.id} is {order.status}; only delivered orders can be returned.")
        if not item.returnable:
            return Eligibility(False, f"{item.name} is not returnable (see the returns policy).")
        existing = self.refunded_skus(order.id)
        if item.sku in existing:
            # The status lets the model say "already approved" truthfully (see the output guard).
            return Eligibility(
                False, f"A refund for {item.name} already exists on order {order.id} (status: {existing[item.sku]})."
            )
        age = (self.today - order.delivered_on).days
        if age > window_days:
            return Eligibility(
                False, f"{item.name} was delivered {age} days ago; the return window is {window_days} days."
            )
        return Eligibility(True, f"{item.name} can be returned ({window_days - age} days left).", item.total_cents)

    def create_refund(
        self,
        *,
        order: Order,
        item: Item,
        reason: str,
        status: str,
        thread_id: str | None,
        request_key: str,
    ) -> Refund:
        """Create a refund once per ``request_key``; calling again returns the existing one.

        LangGraph re-runs a tool from the start when it resumes after an interrupt, so writes made
        before the interrupt must be idempotent.
        """
        with self._tx() as c:
            c.execute(
                """INSERT OR IGNORE INTO refunds
                   (order_id, sku, customer_id, amount_cents, reason, status, thread_id, request_key, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order.id,
                    item.sku,
                    order.customer_id,
                    item.total_cents,
                    reason,
                    status,
                    thread_id,
                    request_key,
                    _now(),
                ),
            )
            row = c.execute("SELECT * FROM refunds WHERE request_key = ?", (request_key,)).fetchone()
        return _refund(row)

    def refund_by_key(self, request_key: str) -> Refund | None:
        with self._tx() as c:
            row = c.execute("SELECT * FROM refunds WHERE request_key = ?", (request_key,)).fetchone()
        return _refund(row) if row else None

    def decide_refund(self, refund_id: int, *, approved: bool, reviewer: str, note: str = "") -> Refund:
        with self._tx() as c:
            row = c.execute("SELECT * FROM refunds WHERE id = ?", (refund_id,)).fetchone()
            if row is None:
                raise StoreError(f"Refund {refund_id} does not exist.")
            if row["status"] == "pending_approval":
                c.execute(
                    "UPDATE refunds SET status = ?, reviewer = ?, review_note = ?, decided_at = ? WHERE id = ?",
                    ("approved" if approved else "rejected", reviewer, note, _now(), refund_id),
                )
            row = c.execute("SELECT * FROM refunds WHERE id = ?", (refund_id,)).fetchone()
        return _refund(row)

    def refunds(self, *, status: str | None = None, customer_id: str | None = None) -> list[Refund]:
        query = "SELECT * FROM refunds WHERE 1 = 1"
        args: list[str] = []
        if status:
            query, args = query + " AND status = ?", [*args, status]
        if customer_id:
            query, args = query + " AND customer_id = ?", [*args, customer_id]
        with self._tx() as c:
            rows = c.execute(query + " ORDER BY id", args).fetchall()
        return [_refund(r) for r in rows]

    # --- tickets ---------------------------------------------------------------------------------
    def create_ticket(
        self, *, customer_id: str, order_id: str | None, subject: str, summary: str, priority: str, request_key: str
    ) -> int:
        with self._tx() as c:
            c.execute(
                """INSERT OR IGNORE INTO tickets
                   (customer_id, order_id, subject, summary, priority, request_key, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (customer_id, order_id, subject[:120], summary[:2000], priority, request_key, _now()),
            )
            row = c.execute("SELECT id FROM tickets WHERE request_key = ?", (request_key,)).fetchone()
        return int(row["id"])

    def tickets(self, customer_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM tickets"
        args: list[str] = []
        if customer_id:
            query, args = query + " WHERE customer_id = ?", [customer_id]
        with self._tx() as c:
            return [dict(r) for r in c.execute(query + " ORDER BY id", args).fetchall()]

    # --- LLM budget ------------------------------------------------------------------------------
    def consume_llm_call(self, daily_budget: int) -> bool:
        """Count one model call against today's budget. False when the budget is used up."""
        day = self.today.isoformat()
        with self._tx() as c:
            row = c.execute("SELECT calls FROM llm_usage WHERE day = ?", (day,)).fetchone()
            calls = row["calls"] if row else 0
            if calls >= daily_budget:
                return False
            c.execute(
                "INSERT INTO llm_usage (day, calls) VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET calls = calls + 1",
                (day,),
            )
        return True

    def llm_calls_today(self) -> int:
        with self._tx() as c:
            row = c.execute("SELECT calls FROM llm_usage WHERE day = ?", (self.today.isoformat(),)).fetchone()
        return int(row["calls"]) if row else 0

    # --- demo data -------------------------------------------------------------------------------
    def seed_demo_data(self) -> None:
        """Load the made-up shop. Dates are relative to today, so return windows stay meaningful."""
        with self._tx() as c:
            if c.execute("SELECT COUNT(*) FROM customers").fetchone()[0]:
                return
            c.executemany("INSERT INTO customers VALUES (?, ?, ?)", DEMO_CUSTOMERS)
            for order_id, customer_id, placed_ago, status, shipped_ago, delivered_ago, carrier, items in DEMO_ORDERS:
                c.execute(
                    "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        customer_id,
                        self._ago(placed_ago),
                        status,
                        self._ago(shipped_ago),
                        self._ago(delivered_ago),
                        carrier,
                        f"{carrier[:3].upper()}{order_id}DE" if carrier else None,
                    ),
                )
                c.executemany(
                    "INSERT INTO order_items VALUES (?, ?, ?, ?, ?, ?)",
                    [(order_id, *item) for item in items],
                )
            # One refund that already went through, so duplicate refunds can be tested.
            c.execute(
                """INSERT INTO refunds (order_id, sku, customer_id, amount_cents, reason, status, request_key,
                   reviewer, created_at, decided_at) VALUES ('1070', 'MS-210', 'C004', 3950, 'Defective scroll wheel',
                   'approved', 'seed-1070', 'seed', ?, ?)""",
                (_now(), _now()),
            )

    def _ago(self, days: int | None) -> str | None:
        return None if days is None else (self.today - timedelta(days=days)).isoformat()


def _refund(row: sqlite3.Row) -> Refund:
    return Refund(
        id=row["id"],
        order_id=row["order_id"],
        sku=row["sku"],
        customer_id=row["customer_id"],
        amount_cents=row["amount_cents"],
        reason=row["reason"],
        status=row["status"],
        thread_id=row["thread_id"],
        reviewer=row["reviewer"],
        review_note=row["review_note"],
        created_at=row["created_at"],
    )


DEMO_CUSTOMERS = [
    ("C001", "Anna Becker", "anna.becker@example.com"),
    ("C002", "Jonas Weber", "jonas.weber@example.com"),
    ("C003", "Leyla Yilmaz", "leyla.yilmaz@example.com"),
    ("C004", "Marco Rossi", "marco.rossi@example.com"),
]

# (order, customer, placed days ago, status, shipped days ago, delivered days ago, carrier,
#  [(sku, name, quantity, unit price in cents, returnable)])
DEMO_ORDERS: list[tuple[str, str, int, str, int | None, int | None, str | None, list[tuple[Any, ...]]]] = [
    ("1042", "C001", 9, "delivered", 7, 5, "DHL", [("HP-700", "H7 noise-cancelling headphones", 1, 8999, 1)]),
    ("1043", "C001", 3, "shipped", 2, None, "DHL", [("PC-15", "Phone case, slate", 1, 1999, 1)]),
    ("1044", "C001", 50, "delivered", 48, 45, "Hermes", [("KB-87", "Mechanical keyboard TKL", 1, 12900, 1)]),
    ("1050", "C002", 6, "delivered", 5, 3, "DPD", [("CB-2M", "USB-C cable 2 m", 1, 1299, 1)]),
    ("1051", "C002", 1, "processing", None, None, None, [("LT-14", "Ultrabook 14 inch", 1, 149900, 1)]),
    ("1052", "C002", 12, "delivered", 11, 10, "DHL", [("GC-50", "Gift card €50", 1, 5000, 0)]),
    ("1060", "C003", 15, "delivered", 14, 12, "UPS", [("MN-27", "27 inch 4K monitor", 1, 24900, 1)]),
    ("1061", "C003", 18, "shipped", 15, None, "GLS", [("SP-BT", "Bluetooth speaker", 1, 5900, 1)]),
    ("1070", "C004", 25, "delivered", 23, 20, "DHL", [("MS-210", "Wireless mouse", 1, 3950, 1)]),
    ("1071", "C004", 8, "cancelled", None, None, None, [("WC-HD", "HD webcam", 1, 6900, 1)]),
]
