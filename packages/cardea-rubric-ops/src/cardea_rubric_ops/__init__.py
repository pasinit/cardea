"""`rubric.grade`: a grader's scores in, the kernel's verdict out (Sellable 7b).

The host file (`config.py`) attaches rubrics to roles or work types. The grader (an agent run
with a model) only scores each check and says why; `cardea.service.rubric.decide` turns the
scores into pass, revise, exhausted or budget by arithmetic. The receipt carries the
verdict as `rubric_result`, which the work collection's `return_failed` transition copies
onto the item (`requires_receipt.sets`), guarded by `result.outcome == 'revise'`, so a
failing item returns to its holder with the reasons. Grader spend is counted in the result
and refused at the rubric's budget (`rubric_budget_spent`).

`attempt` and `spent_before` come from the item's previous `rubric_result`; the grader's
call is the only thing that can misreport them, and misreporting can only hold back its own
verdict.
"""

from importlib.resources import files

from pydantic import JsonValue

from cardea.service.database import Fault
from cardea.service.operations import (
    Handler,
    OperationContext,
    OperationDescriptor,
    OperationRejected,
)
from cardea.service.rubric import Rubric, decide, may_grade, rubric_for
from cardea_rubric_ops.config import load

__all__ = ["Grader", "descriptors", "grade", "handlers"]


def descriptors() -> tuple[OperationDescriptor, ...]:
    folder = files(__package__) / "descriptors"
    return tuple(
        OperationDescriptor.model_validate_json(entry.read_text())
        for entry in sorted(folder.iterdir(), key=lambda e: e.name)
        if entry.name.endswith(".json")
    )


def _numbers(value: JsonValue, what: str) -> dict[str, float]:
    if not isinstance(value, dict):
        raise OperationRejected(f"{what} is an object", "argument_invalid")
    out: dict[str, float] = {}
    for key, item in value.items():
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise OperationRejected(f"{what} holds numbers", "argument_invalid")
        out[key] = float(item)
    return out


class Grader:
    def __init__(self, rubrics: tuple[Rubric, ...]):
        self.rubrics = rubrics

    async def grade(
        self, arguments: dict[str, JsonValue], ctx: OperationContext
    ) -> dict[str, JsonValue]:
        rubric = rubric_for(self.rubrics, str(arguments["rubric"]))
        if rubric is None:
            raise OperationRejected("No rubric applies to that name", "rubric_not_found")
        scores = _numbers(arguments["scores"], "scores")
        raw = arguments.get("reasons") or {}
        if not isinstance(raw, dict) or any(not isinstance(v, str) for v in raw.values()):
            raise OperationRejected("reasons holds strings", "argument_invalid")
        reasons = {k: str(v) for k, v in raw.items()}
        attempt = arguments["attempt"]
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise OperationRejected("attempt counts from 1", "argument_invalid")
        before = _numbers({"s": arguments.get("spent_before", 0)}, "spent_before")["s"]
        cost = _numbers({"c": arguments["run_cost"]}, "run_cost")["c"]
        if before < 0 or cost < 0:
            raise OperationRejected("spend is not negative", "argument_invalid")
        if not may_grade(rubric, before):
            raise OperationRejected("The grader budget is spent", "rubric_budget_spent")
        verdict = decide(
            rubric, scores, reasons, attempt=attempt, spent_before=before, run_cost=cost
        )
        return {"rubric_result": verdict.as_field(), "outcome": verdict.outcome}


def handlers(grader: Grader) -> dict[str, Handler]:
    return {"rubric.grade": grader.grade}


_DEFAULT: Grader | None = None


async def grade(arguments: dict[str, JsonValue], ctx: OperationContext) -> dict[str, JsonValue]:
    global _DEFAULT
    if _DEFAULT is None:
        try:
            _DEFAULT = Grader(load())
        except (Fault, OSError):
            raise OperationRejected(
                "The rubric configuration is unreadable", "rubric_config_invalid"
            ) from None
    return await _DEFAULT.grade(arguments, ctx)
