"""`rubric.grade` (Sellable 7b): host file loading, the verdict, budget and the work table."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cardea_rubric_ops import Grader, descriptors
from cardea_rubric_ops.config import load

from cardea.service.database import Fault
from cardea.service.operations import OperationContext, OperationRejected
from cardea.service.records import load_spec
from cardea.service.rubric import parse_rubric

BLOCK = {
    "applies_to": "dev-team.dev",
    "threshold": 0.8,
    "max_retries": 1,
    "budget": 1.0,
    "checks": ["tests", {"name": "scope", "weight": 3}],
}


def context() -> OperationContext:
    return OperationContext(
        task_id="t",
        namespace="dev",
        receipt_id="r",
        deadline=datetime.now(UTC) + timedelta(seconds=60),
        effect_key="e",
    )


def grade(**changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "record_id": "rec-1",
        "rubric": "dev-team.dev",
        "scores": {"tests": 1, "scope": 0.2},
        "reasons": {"scope": "touches unrelated files"},
        "attempt": 1,
        "run_cost": 0.1,
        **changes,
    }
    return asyncio.run(Grader((parse_rubric(BLOCK),)).grade(arguments, context()))


def test_a_failing_item_gets_revise_with_reasons() -> None:
    out = grade()
    assert out["outcome"] == "revise"
    assert out["rubric_result"]["reasons"] == ["scope: touches unrelated files"]
    assert out["rubric_result"]["spend"] == 0.1


def test_a_passing_item_passes_and_the_retry_cap_exhausts() -> None:
    assert grade(scores={"tests": 1, "scope": 1})["outcome"] == "pass"
    assert grade(attempt=2)["outcome"] == "exhausted"


def test_grader_budget_stops_runs() -> None:
    with pytest.raises(OperationRejected) as spent:
        grade(spent_before=1.0)
    assert spent.value.code == "rubric_budget_spent"
    assert grade(spent_before=0.95)["outcome"] == "budget"


def test_unknown_rubric_and_bad_arguments_are_refused() -> None:
    with pytest.raises(OperationRejected):
        grade(rubric="nobody")
    with pytest.raises(OperationRejected):
        grade(scores={"tests": True})
    with pytest.raises(OperationRejected):
        grade(run_cost=-1)


def test_host_file_loads_privately_and_refuses_the_unclear(tmp_path: Path) -> None:
    path = tmp_path / "rubrics.json"
    path.write_text(json.dumps({"rubrics": [BLOCK]}))
    path.chmod(0o600)
    assert load(path)[0].applies_to == "dev-team.dev"
    path.write_text(json.dumps({"rubrics": [BLOCK, BLOCK]}))
    with pytest.raises(Fault):
        load(path)
    path.write_text(json.dumps({"rubrics": [{**BLOCK, "threshold": 2}]}))
    with pytest.raises(Fault):
        load(path)


def test_descriptor_and_work_table_fit_together() -> None:
    (descriptor,) = descriptors()
    assert descriptor.tool["name"] == "rubric.grade"
    root = Path(__file__).parents[4] / "examples/teams/dev-team/collection.work.json"
    spec = load_spec(json.dumps(json.loads(root.read_text())["spec"]))
    step = spec.transition("return_failed")
    assert step is not None and step.requires_receipt is not None
    assert step.requires_receipt.operation == "rubric.grade"
    assert step.to == "in_progress"
