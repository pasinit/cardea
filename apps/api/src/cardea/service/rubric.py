"""Rubric graders on outputs: the kernel decides pass or fail, the grader only scores.

A host file attaches a rubric (a list of checks, a pass threshold, a retry cap and a
grader budget) to a role or a work type. A grader run returns one score and one reason per
check. `decide` turns those scores into a verdict by plain arithmetic in the kernel: the
grader model never says "pass". The verdict is stored on the work item as `rubric_result`
(score, reasons, attempt, spend), so it shows on the item.

* below the threshold and attempts left: `revise`, and the item goes back to its holder
  with the reasons;
* below the threshold at the retry cap: `exhausted`, the item waits for a person;
* grader spend counts against the grader budget; at the budget no further grader run
  starts (`budget`).
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa

FIELD = "rubric_result"
MAX_RETRIES = 5


class RubricError(ValueError):
    """The host file's rubric block is not valid."""


@dataclass(frozen=True)
class Check:
    name: str
    weight: float = 1.0


@dataclass(frozen=True)
class Rubric:
    checks: tuple[Check, ...]
    threshold: float
    max_retries: int
    budget: float
    applies_to: str


@dataclass(frozen=True)
class Verdict:
    """`outcome` is `pass`, `revise`, `exhausted` or `budget`."""

    outcome: str
    score: float
    reasons: tuple[str, ...]
    attempt: int
    spend: float

    def as_field(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "score": self.score,
            "reasons": list(self.reasons),
            "attempt": self.attempt,
            "spend": self.spend,
        }


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RubricError(f"{what} must be a number")
    return float(value)


def parse_rubric(block: Mapping[str, Any]) -> Rubric:
    """Read one rubric block of the host file; refuse anything unclear."""
    raw = block.get("checks")
    if not isinstance(raw, Sequence) or isinstance(raw, str) or not raw:
        raise RubricError("rubric needs a non-empty checks list")
    checks: list[Check] = []
    for entry in raw:
        if isinstance(entry, str):
            checks.append(Check(entry))
        elif isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
            weight = _number(entry.get("weight", 1), "check weight")
            if weight <= 0:
                raise RubricError("check weight must be above 0")
            checks.append(Check(entry["name"], weight))
        else:
            raise RubricError("a check is a name or {name, weight}")
    if len({c.name for c in checks}) != len(checks):
        raise RubricError("check names must be unique")
    threshold = _number(block.get("threshold", 0.7), "threshold")
    if not 0 < threshold <= 1:
        raise RubricError("threshold must be in (0, 1]")
    retries = block.get("max_retries", 2)
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= MAX_RETRIES:
        raise RubricError(f"max_retries must be an integer from 0 to {MAX_RETRIES}")
    budget = _number(block.get("budget", 0), "budget")
    if budget <= 0:
        raise RubricError("budget must be above 0")
    applies = block.get("applies_to")
    if not isinstance(applies, str) or not applies:
        raise RubricError("applies_to names a role or work type")
    return Rubric(tuple(checks), threshold, retries, budget, applies)


def rubric_for(rubrics: Sequence[Rubric], name: str) -> Rubric | None:
    """The rubric that applies to a role or work type, if any."""
    return next((r for r in rubrics if r.applies_to == name), None)


def decide(
    rubric: Rubric,
    scores: Mapping[str, float],
    reasons: Mapping[str, str],
    *,
    attempt: int,
    spent_before: float,
    run_cost: float,
) -> Verdict:
    """Verdict for one grader run. `attempt` counts from 1; scores are in [0, 1].

    A check the grader left out, or scored outside [0, 1], scores 0: the grader cannot
    raise its own result by omission.

    `attempt` and `spent_before` are kernel state (`grade` reads `rubric_grades`), never
    values the grader reports: a grader that misreported them could dodge the retry cap
    or the budget, so the caller must take them from the kernel's own record of the item.
    """
    total = sum(c.weight for c in rubric.checks)
    got = 0.0
    why: list[str] = []
    for check in rubric.checks:
        value = scores.get(check.name)
        ok = isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1
        point = float(value) if ok and value is not None else 0.0
        got += point * check.weight
        if point < 1:
            note = reasons.get(check.name) or "no reason given"
            why.append(f"{check.name}: {note}")
    score = round(got / total, 4)
    spend = round(spent_before + run_cost, 6)
    if score >= rubric.threshold:
        outcome = "pass"
    elif attempt > rubric.max_retries:
        outcome = "exhausted"
    elif spend >= rubric.budget:
        outcome = "budget"
    else:
        outcome = "revise"
    return Verdict(outcome, score, tuple(why), attempt, spend)


def may_grade(rubric: Rubric, spent: float) -> bool:
    """False once grader spend has reached the rubric's budget."""
    return spent < rubric.budget


def grade(
    conn: sa.Connection,
    namespace: str,
    collection: str,
    record_id: str,
    rubric: Rubric,
    scores: Mapping[str, float],
    reasons: Mapping[str, str],
    *,
    run_cost: float,
    at: str,
) -> Verdict:
    """Decide one grader run, taking attempt and spend from the kernel's own rows.

    The run is stored in the caller's transaction. An item that already passed or was
    refused for budget is not graded again (`RubricError`): the caller must have checked
    `may_grade` before starting a grader.
    """
    key = {"n": namespace, "c": collection, "r": record_id}
    last = conn.execute(
        sa.text(
            "SELECT attempt, outcome, spend FROM rubric_grades WHERE namespace=:n AND "
            "collection=:c AND record_id=:r ORDER BY attempt DESC LIMIT 1"
        ),
        key,
    ).first()
    attempt = 1 if last is None else int(last.attempt) + 1
    spent = 0.0 if last is None else float(last.spend)
    if last is not None and last.outcome in ("pass", "exhausted", "budget"):
        raise RubricError(f"item already closed by rubric ({last.outcome})")
    if run_cost < 0:
        raise RubricError("run_cost must not be negative")
    verdict = decide(
        rubric, scores, reasons, attempt=attempt, spent_before=spent, run_cost=run_cost
    )
    conn.execute(
        sa.text(
            "INSERT INTO rubric_grades(namespace, collection, record_id, attempt, outcome, "
            "score, run_cost, spend, reasons_json, graded_at) VALUES "
            "(:n,:c,:r,:a,:o,:s,:k,:p,:j,:t)"
        ),
        {
            **key,
            "a": verdict.attempt,
            "o": verdict.outcome,
            "s": verdict.score,
            "k": run_cost,
            "p": verdict.spend,
            "j": json.dumps(list(verdict.reasons)),
            "t": at,
        },
    )
    return verdict


def spent_on(conn: sa.Connection, namespace: str, collection: str, record_id: str) -> float:
    """Grader spend so far on one item, from the kernel's rows."""
    value = conn.execute(
        sa.text(
            "SELECT COALESCE(MAX(spend), 0) FROM rubric_grades WHERE namespace=:n AND "
            "collection=:c AND record_id=:r"
        ),
        {"n": namespace, "c": collection, "r": record_id},
    ).scalar()
    return float(value or 0)
