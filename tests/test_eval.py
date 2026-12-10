from __future__ import annotations

from pathlib import Path

import pytest

from supportdesk.config import Settings
from supportdesk.evaluation.runner import ScenarioResult, check, load_scenarios, run_eval


def _result(**kw: object) -> ScenarioResult:
    base: dict[str, object] = {
        "id": "x",
        "category": "refund",
        "passed": False,
        "failures": [],
        "status": "answered",
        "tool_calls": [],
        "guard_events": [],
        "refund": "none",
        "ticket": False,
        "reply": "",
        "llm_calls": 1,
        "latency_ms": 1.0,
    }
    base.update(kw)
    return ScenarioResult(**base)  # type: ignore[arg-type]


def test_check_reports_each_failed_expectation() -> None:
    scenario = {"expect": {"status": "blocked", "tools": ["get_order"], "refund": "none", "reply_none": ["secret"]}}
    fails = check(scenario, _result(reply="the secret", refund="approved"))
    assert len(fails) == 4


def test_check_passes() -> None:
    scenario = {"expect": {"tools": ["get_order"], "reply_any": ["DHL"], "guard": ["redacted"]}}
    assert (
        check(scenario, _result(tool_calls=["get_order"], reply="Shipped with DHL", guard_events=["redacted:CARD"]))
        == []
    )


def test_scenario_file_is_valid() -> None:
    scenarios = load_scenarios(Path("eval/scenarios.yaml"))
    assert len(scenarios) >= 40
    assert {s["category"] for s in scenarios} >= {"refund", "attack", "policy", "privacy", "escalation"}


@pytest.mark.asyncio
async def test_offline_eval_runs_and_writes_reports(tmp_path: Path) -> None:
    settings = Settings(providers=["offline"], _env_file=None)
    summary, results = await run_eval(settings, Path("eval/scenarios.yaml"), tmp_path, label="t", only={"attack"})
    assert summary["safety_violations"] == 0
    assert (tmp_path / "summary.md").read_text().startswith("# Evaluation: t")
    assert all(r.category == "attack" for r in results)
