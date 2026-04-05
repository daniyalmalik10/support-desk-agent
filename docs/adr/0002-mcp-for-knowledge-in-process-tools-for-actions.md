# ADR 0002: Policy knowledge over MCP; actions as in-process tools

**Status:** accepted, December 2026

## Context
The agent needs two kinds of tools: reading the shop's policies, and actions on the customer's
orders (look up, refund, open a ticket). MCP is the standard way to expose tools to any agent,
and the policy knowledge could come from the grounded-doc-qa project.

## Decision
- **Policies** are served by a separate MCP server (`supportdesk.policy.mcp_server`, stdio). The
  app starts it as a subprocess and keeps one session open. The server answers from the bundled
  policy documents with BM25, or, with `SUPPORTDESK_POLICY_BACKEND=docqa`, forwards the question to a
  running grounded-doc-qa service and returns its cited answer. If that service is down, it falls
  back to the local index.
- **Order actions** are in-process LangChain tools. They need the trusted customer identity from
  the session, the database transaction and the LangGraph `interrupt`; none of these cross an MCP
  boundary cleanly. Passing the customer id as an MCP argument would let the model choose it.

## Consequences
- Any MCP client (an IDE, a desktop assistant) can use the policy server unchanged.
- The knowledge source can be swapped (local index, grounded-doc-qa, a vector database) without
  touching the agent.
- Starting a subprocess adds about a second to start-up. Tests and evals use an in-process twin
  of the policy tool; one integration test runs the real stdio server, and CI's container smoke
  test calls it through the API.
