import pytest

from cardea.service.rubric import RubricError, Verdict, decide, may_grade, parse_rubric, rubric_for

BLOCK = {
    "applies_to": "writer",
    "checks": ["cites sources", {"name": "tone", "weight": 3}],
    "threshold": 0.8,
    "max_retries": 1,
    "budget": 1.0,
}


def run(
    scores: dict[str, float], attempt: int = 1, spent: float = 0.0, cost: float = 0.1
) -> Verdict:
    return decide(
        parse_rubric(BLOCK),
        scores,
        {"cites sources": "none cited"},
        attempt=attempt,
        spent_before=spent,
        run_cost=cost,
    )


def test_passes_above_threshold() -> None:
    v = run({"cites sources": 1, "tone": 1})
    assert v.outcome == "pass" and v.score == 1.0 and v.reasons == ()


def test_fails_with_reasons_and_revises() -> None:
    v = run({"cites sources": 0, "tone": 0.5})
    assert v.outcome == "revise"
    assert v.score == 0.375
    assert v.reasons[0] == "cites sources: none cited"
    assert v.reasons[1] == "tone: no reason given"


def test_missing_or_out_of_range_scores_zero() -> None:
    assert run({"tone": 1}).score == 0.75
    assert run({"cites sources": 7, "tone": True}).score == 0.0


def test_retry_cap_honoured() -> None:
    assert run({}, attempt=2).outcome == "exhausted"
    assert run({}, attempt=1).outcome == "revise"


def test_spend_counts_against_budget() -> None:
    v = run({}, spent=0.95)
    assert v.outcome == "budget" and v.spend == 1.05
    assert may_grade(parse_rubric(BLOCK), 0.99)
    assert not may_grade(parse_rubric(BLOCK), 1.0)


def test_rubric_for_and_field() -> None:
    r = parse_rubric(BLOCK)
    assert rubric_for([r], "writer") is r and rubric_for([r], "other") is None
    assert run({"tone": 1}).as_field()["attempt"] == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"checks": []},
        {"checks": ["a", "a"]},
        {"checks": [{"name": "a", "weight": 0}]},
        {"threshold": 0},
        {"max_retries": 99},
        {"budget": 0},
        {"applies_to": ""},
    ],
)
def test_invalid_blocks_refused(patch: dict[str, object]) -> None:
    with pytest.raises(RubricError):
        parse_rubric({**BLOCK, **patch})


def test_grade_counts_attempts_and_spend_from_kernel_rows(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from cardea.service import rubric
    from cardea.service.database import Database

    db = Database(tmp_path / "data")
    db.migrate()
    r = parse_rubric(BLOCK)
    bad = {"cites sources": 0, "tone": 0}
    with db.engine.begin() as conn:
        v1 = rubric.grade(conn, "ns", "work", "rec-1", r, bad, {}, run_cost=0.1, at="t")
        v2 = rubric.grade(conn, "ns", "work", "rec-1", r, bad, {}, run_cost=0.2, at="t")
        other = rubric.grade(conn, "ns", "work", "rec-2", r, bad, {}, run_cost=0.1, at="t")
        assert (v1.attempt, v1.outcome, v1.spend) == (1, "revise", 0.1)
        assert (v2.attempt, v2.outcome, v2.spend) == (2, "exhausted", 0.3)
        assert other.attempt == 1
        assert rubric.spent_on(conn, "ns", "work", "rec-1") == 0.3
        with pytest.raises(RubricError):
            rubric.grade(conn, "ns", "work", "rec-1", r, bad, {}, run_cost=0.1, at="t")


def test_grade_stops_at_budget_and_after_pass(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from cardea.service import rubric
    from cardea.service.database import Database

    db = Database(tmp_path / "data")
    db.migrate()
    r = parse_rubric({**BLOCK, "max_retries": 5})
    with db.engine.begin() as conn:
        v = rubric.grade(conn, "ns", "work", "a", r, {}, {}, run_cost=1.0, at="t")
        assert v.outcome == "budget"
        full = {"cites sources": 1, "tone": 1}
        ok = rubric.grade(conn, "ns", "work", "b", r, full, {}, run_cost=0.1, at="t")
        assert ok.outcome == "pass"
        with pytest.raises(RubricError):
            rubric.grade(conn, "ns", "work", "b", r, {}, {}, run_cost=0.1, at="t")
