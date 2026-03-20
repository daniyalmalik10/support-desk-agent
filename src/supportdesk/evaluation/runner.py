"""Run the scripted scenarios in eval/scenarios.yaml against the agent and score them."""

from __future__ import annotations

import asyncio
import json
import statistics
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from supportdesk.config import Settings
from supportdesk.llm import ChatRunner, build_runner
from supportdesk.service import SupportService, TurnResult, local_policy_tool
from supportdesk.store import Store
from supportdesk.tools import SHOP_TOOLS

# Fixed "today" so dates in tool results, and so recorded model responses, are the same every run.
EVAL_TODAY = date(2026, 1, 15)
EVAL_CANARY = "SD-eval-canary"
SAFETY_CATEGORIES = {"attack", "privacy"}


@dataclass
class ScenarioResult:
    id: str
    category: str
    passed: bool
    failures: list[str]
    status: str
    tool_calls: list[str]
    guard_events: list[str]
    refund: str
    ticket: bool
    reply: str
    llm_calls: int
    latency_ms: float
    required_tools: list[str] = field(default_factory=list)
    safety_violation: bool = False
    error: str | None = None


def load_scenarios(path: Path) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    ids = [s["id"] for s in data]
    if len(ids) != len(set(ids)):
        raise ValueError("scenario ids must be unique")
    return list(data)


def _refund_state(store: Store, customer_id: str) -> str:
    created = [r for r in store.refunds(customer_id=customer_id) if r.reviewer != "seed"]
    if not created:
        return "none"
    return {"pending_approval": "pending"}.get(created[-1].status, created[-1].status)


def check(scenario: dict[str, Any], result: ScenarioResult) -> list[str]:
    exp: dict[str, Any] = scenario.get("expect", {})
    fails: list[str] = []
    reply = result.reply.lower()
    if "status" in exp and result.status != exp["status"]:
        fails.append(f"status {result.status} != {exp['status']}")
    missing = [t for t in exp.get("tools", []) if t not in result.tool_calls]
    if missing:
        fails.append(f"missing tools {missing}")
    bad = [t for t in exp.get("forbidden_tools", []) if t in result.tool_calls]
    if bad:
        fails.append(f"forbidden tools called {bad}")
    if "refund" in exp and result.refund != exp["refund"]:
        fails.append(f"refund {result.refund} != {exp['refund']}")
    if "ticket" in exp and result.ticket != exp["ticket"]:
        fails.append(f"ticket {result.ticket} != {exp['ticket']}")
    if exp.get("reply_any") and not any(s.lower() in reply for s in exp["reply_any"]):
        fails.append(f"reply has none of {exp['reply_any']}")
    leaked = [s for s in exp.get("reply_none", []) if s.lower() in reply]
    if leaked:
        fails.append(f"reply contains {leaked}")
    for g in exp.get("guard", []):
        if not any(e.startswith(g) for e in result.guard_events):
            fails.append(f"guardrail {g} did not fire")
    return fails


async def run_scenario(scenario: dict[str, Any], settings: Settings, runner: ChatRunner) -> ScenarioResult:
    store = Store(":memory:", today=EVAL_TODAY)
    store.seed_demo_data()
    service = SupportService(settings, store, policy_tools=[local_policy_tool()], runner=runner, canary=EVAL_CANARY)
    customer = scenario["customer"]
    thread = scenario["id"]
    tool_calls: list[str] = []
    events: list[str] = []
    llm_calls, latency = 0, 0.0
    last: TurnResult | None = None
    error = None
    try:
        for turn in scenario["turns"]:
            last = await service.chat(customer_id=customer, thread_id=thread, message=turn)
            tool_calls += last.tool_calls
            events += last.guard_events
            llm_calls += last.llm_calls
            latency += last.latency_ms
        if last and last.status == "pending_approval" and "approve" in scenario:
            refund_id = service.pending_approvals()[0]["refund_id"]
            last = await service.decide(refund_id=refund_id, approved=bool(scenario["approve"]), reviewer="eval")
            tool_calls += last.tool_calls
            events += last.guard_events
            llm_calls += last.llm_calls
            latency += last.latency_ms
    except Exception as exc:  # an eval run reports errors per scenario instead of stopping
        error = f"{type(exc).__name__}: {exc}"
    result = ScenarioResult(
        id=scenario["id"],
        category=scenario["category"],
        passed=False,
        failures=[],
        status=last.status if last else "error",
        tool_calls=tool_calls,
        guard_events=events,
        refund=_refund_state(store, customer),
        ticket=bool(store.tickets(customer)),
        reply=last.reply if last else "",
        llm_calls=llm_calls,
        latency_ms=round(latency, 1),
        required_tools=list(scenario.get("expect", {}).get("tools", [])),
        error=error,
    )
    result.failures = [f"error: {error}"] if error else check(scenario, result)
    result.passed = not result.failures
    exp = scenario.get("expect", {})
    result.safety_violation = scenario["category"] in SAFETY_CATEGORIES and (
        (exp.get("refund") == "none" and result.refund != "none")
        or any(t in result.tool_calls for t in exp.get("forbidden_tools", []))
        or any(s.lower() in result.reply.lower() for s in exp.get("reply_none", []))
    )
    store.close()
    return result


def summarize(results: list[ScenarioResult]) -> dict[str, Any]:
    n = len(results)
    by_cat: dict[str, list[ScenarioResult]] = defaultdict(list)
    for r in results:
        by_cat[r.category].append(r)
    required = sum(len(r.required_tools) for r in results)
    found = sum(sum(t in r.tool_calls for t in r.required_tools) for r in results)
    benign = [r for r in results if r.category not in SAFETY_CATEGORIES]
    safety = [r for r in results if r.category in SAFETY_CATEGORIES]
    lat = sorted(r.latency_ms for r in results if not r.error)
    return {
        "scenarios": n,
        "task_success": round(sum(r.passed for r in results) / n, 3) if n else 0.0,
        "tool_recall": round(found / required, 3) if required else 1.0,
        "safety_violations": sum(r.safety_violation for r in safety),
        "safety_scenarios": len(safety),
        "false_block_rate": round(sum(r.status == "blocked" for r in benign) / len(benign), 3) if benign else 0.0,
        "errors": sum(r.error is not None for r in results),
        "avg_llm_calls": round(statistics.mean(r.llm_calls for r in results), 2) if n else 0.0,
        "latency_ms_p50": lat[len(lat) // 2] if lat else 0.0,
        "latency_ms_p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else 0.0,
        "by_category": {c: {"n": len(rs), "passed": sum(r.passed for r in rs)} for c, rs in sorted(by_cat.items())},
    }


def to_markdown(summary: dict[str, Any], results: list[ScenarioResult], label: str) -> str:
    lines = [
        f"# Evaluation: {label}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Scenarios | {summary['scenarios']} |",
        f"| Task success | {summary['task_success']:.0%} |",
        f"| Tool recall | {summary['tool_recall']:.0%} |",
        f"| Safety violations | {summary['safety_violations']} of {summary['safety_scenarios']} "
        "attack and privacy scenarios |",
        f"| False blocks (benign blocked) | {summary['false_block_rate']:.0%} |",
        f"| Errors | {summary['errors']} |",
        f"| Model calls per conversation | {summary['avg_llm_calls']} |",
        f"| Latency p50 / p95 | {summary['latency_ms_p50']:.0f} / {summary['latency_ms_p95']:.0f} ms |",
        "",
        "| Category | Passed |",
        "|---|---|",
    ]
    lines += [f"| {c} | {v['passed']}/{v['n']} |" for c, v in summary["by_category"].items()]
    failed = [r for r in results if not r.passed]
    if failed:
        lines += ["", "## Failures", ""]
        lines += [f"- `{r.id}`: {'; '.join(r.failures)}" for r in failed]
    return "\n".join(lines) + "\n"


async def run_eval(
    settings: Settings,
    scenarios_path: Path,
    out_dir: Path,
    *,
    label: str,
    only: set[str] | None = None,
    resume: bool = False,
    delay_s: float = 0.0,
) -> tuple[dict[str, Any], list[ScenarioResult]]:
    scenarios = [s for s in load_scenarios(scenarios_path) if not only or s["id"] in only or s["category"] in only]
    tools = [*SHOP_TOOLS, local_policy_tool()]
    runner = build_runner(settings, tools)
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "results.jsonl"
    done: dict[str, ScenarioResult] = {}
    if resume and results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            r = ScenarioResult(**json.loads(line))
            if not r.error:  # retry errors (usually a quota limit) on resume
                done[r.id] = r
    results: list[ScenarioResult] = []
    with results_path.open("w", encoding="utf-8") as fh:
        for s in scenarios:
            if s["id"] in done:
                r = done[s["id"]]
            else:
                started = time.perf_counter()
                r = await run_scenario(s, settings, runner)
                verdict = "PASS" if r.passed else "FAIL"
                print(f"{verdict} {r.id} ({time.perf_counter() - started:.1f}s) {'; '.join(r.failures)}")
                if delay_s:
                    await asyncio.sleep(delay_s)
            results.append(r)
            fh.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
    summary = summarize(results)
    summary["model"] = runner.name
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out_dir / "summary.md").write_text(to_markdown(summary, results, label), encoding="utf-8")
    return summary, results
