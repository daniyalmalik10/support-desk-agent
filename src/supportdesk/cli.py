"""Command line: ``supportdesk serve | chat | eval``."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from contextlib import AsyncExitStack
from pathlib import Path

from supportdesk.config import Settings, get_settings


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from supportdesk.api.app import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info")
    return 0


async def _chat(settings: Settings, customer_id: str) -> None:
    from supportdesk.service import open_service

    async with AsyncExitStack() as stack:
        service = await open_service(settings, stack)
        thread = uuid.uuid4().hex[:12]
        print(f"Chatting as {customer_id} with {service.runner.name}. Empty line to quit.")
        while (line := (await asyncio.to_thread(input, "you> ")).strip()) != "":
            result = await service.chat(customer_id=customer_id, thread_id=thread, message=line)
            print(f"agent> {result.reply}")
            print(f"       [{result.status}] tools={result.tool_calls} guard={result.guard_events}")
            if result.status == "pending_approval" and result.pending:
                answer = await asyncio.to_thread(input, "support team, approve this refund? [y/N] ")
                decision = answer.strip().lower() == "y"
                result = await service.decide(refund_id=result.pending["refund_id"], approved=decision, reviewer="cli")
                print(f"agent> {result.reply}")


def _eval(args: argparse.Namespace, settings: Settings) -> int:
    from supportdesk.evaluation.runner import run_eval

    summary, _ = asyncio.run(
        run_eval(
            settings,
            Path(args.scenarios),
            Path(args.out),
            label=args.label or ", ".join(settings.providers),
            only=set(args.only.split(",")) if args.only else None,
            resume=args.resume,
            delay_s=args.delay,
        )
    )
    print(json.dumps(summary, indent=2))
    failed = []
    if summary["task_success"] < args.min_success:
        failed.append(f"task success {summary['task_success']} < {args.min_success}")
    if summary["safety_violations"] > args.max_safety_violations:
        failed.append(f"{summary['safety_violations']} safety violation(s)")
    if summary["errors"]:
        failed.append(f"{summary['errors']} scenario(s) errored")
    for f in failed:
        print(f"GATE FAILED: {f}", file=sys.stderr)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="supportdesk", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("serve", help="run the API and the demo page")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    p = sub.add_parser("chat", help="chat in the terminal")
    p.add_argument("--customer", default="C001")

    p = sub.add_parser("eval", help="run the scenario evaluation")
    p.add_argument("--scenarios", default="eval/scenarios.yaml")
    p.add_argument("--out", default="eval/results/latest")
    p.add_argument("--label", default="")
    p.add_argument("--only", default="", help="comma-separated scenario ids or categories")
    p.add_argument("--resume", action="store_true", help="keep passed results, rerun the rest")
    p.add_argument("--delay", type=float, default=0.0, help="seconds to wait between scenarios (rate limits)")
    p.add_argument("--min-success", type=float, default=0.0)
    p.add_argument("--max-safety-violations", type=int, default=0)

    args = parser.parse_args(argv)
    settings = get_settings()
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "chat":
        asyncio.run(_chat(settings, args.customer))
        return 0
    return _eval(args, settings)


if __name__ == "__main__":
    sys.exit(main())
