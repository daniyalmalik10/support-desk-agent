"""MCP server that answers questions about the shop's policies.

Run on its own with ``python -m supportdesk.policy.mcp_server`` (stdio transport). The agent starts
it as a subprocess and talks to it over MCP, the same way any MCP client (an IDE, Claude Desktop)
could. Two backends:

- ``local`` (default): BM25 over the bundled policy documents; no network, no model calls.
- ``docqa``: forwards the question to a running grounded-doc-qa service (``POST /api/ask``), which
  returns an answer with verified citations. Falls back to ``local`` when that service is down.
"""

from __future__ import annotations

import logging
import os

import httpx
from mcp.server.fastmcp import FastMCP

from supportdesk.policy.search import PolicyIndex, format_hits

log = logging.getLogger(__name__)

mcp = FastMCP("shop-policies")
_index = PolicyIndex.default()


def _ask_docqa(question: str, base_url: str) -> str | None:
    try:
        r = httpx.post(f"{base_url.rstrip('/')}/api/ask", json={"question": question}, timeout=30)
        r.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("grounded-doc-qa unavailable (%s); using the local policy index", exc)
        return None
    body = r.json()
    if not body.get("answerable"):
        return None
    cites = "\n".join(f'[{c["marker"]}] {c["filename"]} ({c["location"]}): "{c["quote"]}"' for c in body["citations"])
    return f"{body['answer']}\n\nSources:\n{cites}"


@mcp.tool()
def search_policy(question: str) -> str:
    """Look up the shop's policies on returns, refunds, shipping, warranty and privacy.

    Returns the most relevant policy passages, each with its source. Use the passages to answer;
    do not answer policy questions from memory.
    """
    if os.environ.get("SUPPORTDESK_POLICY_BACKEND") == "docqa":
        answer = _ask_docqa(question, os.environ.get("SUPPORTDESK_DOCQA_URL", "http://localhost:8000"))
        if answer:
            return answer
    return format_hits(_index.search(question, k=3))


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
