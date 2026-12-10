# ADR 0004: SQLite on one Cloud Run instance for the demo

**Status:** accepted, December 2026

## Context
The demo must cost nothing to run. Cloud SQL has no free tier, and a managed Postgres elsewhere
adds another account and another failure point.

## Decision
- Orders, refunds, tickets, the daily model-call counter and the LangGraph checkpoints live in
  SQLite files under `SUPPORTDESK_DATA_DIR`.
- Cloud Run runs at most one instance, so there is one writer. Writes go through one connection
  behind a lock.
- Cloud Run's filesystem lives in memory and is lost when the instance stops. For a demo that is a
  feature: the shop resets to its seed data after each cold start.

## Consequences
- A refund waiting for approval is lost if the instance stops before the decision. Acceptable for
  the demo; noted in the README.
- Moving to Postgres means swapping `Store` for a SQLAlchemy or psycopg implementation and
  `AsyncSqliteSaver` for `AsyncPostgresSaver`; the graph and tools do not change.
