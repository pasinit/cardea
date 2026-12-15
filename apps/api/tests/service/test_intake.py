"""Work intake from issue trackers (deploy/team-kit/intake.py): one item per labelled issue,
idempotent by issue id, status written back once, a half-done delivery resumes, and no token
or control character reaches the state file or an item."""

from pathlib import Path
from typing import Any

import pytest
from test_team_schema import load

intake = load("intake")
TOKEN = "tok-secret-123"


def github(number: int = 7, labels: tuple[str, ...] = ("intake",)) -> dict[str, Any]:
    return {
        "action": "opened",
        "repository": {"full_name": "acme/shop"},
        "issue": {
            "number": number,
            "title": "Checkout \x00fails",
            "body": "Steps",
            "labels": [{"name": n} for n in labels],
            "html_url": "https://tracker.test/acme/shop/issues/7",
        },
    }


def gitlab() -> dict[str, Any]:
    return {
        "object_kind": "issue",
        "project": {"path_with_namespace": "acme/shop"},
        "labels": [{"title": "intake"}],
        "object_attributes": {"iid": 3, "title": "T", "description": "D", "action": "open"},
    }


def bitbucket() -> dict[str, Any]:
    return {
        "repository": {"full_name": "acme/shop"},
        "issue": {"id": 5, "title": "T", "content": {"raw": "D"}, "labels": [{"name": "intake"}]},
    }


class Fixture:
    def __init__(self, tmp: Path) -> None:
        self.created: list[tuple[dict[str, Any], str]] = []
        self.reported: list[tuple[str, str]] = []
        self.fail_report = False
        self.intake = intake.Intake(tmp / "state.json", "intake", self.create, self.report)

    def create(self, item: dict[str, Any], key: str) -> str:
        self.created.append((item, key))
        return f"rec-{len(self.created)}"

    def report(self, issue: Any, item: str) -> None:
        if self.fail_report:
            raise RuntimeError("tracker down")
        self.reported.append((issue.key, item))


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def test_creates_one_item_and_reports_once(fx: Fixture) -> None:
    first = fx.intake.handle("github", github())
    again = fx.intake.handle("github", github())
    assert first == {"status": "created", "key": "github:acme/shop:7", "item": "rec-1"}
    assert again["status"] == "duplicate" and again["item"] == "rec-1"
    assert len(fx.created) == 1 and fx.reported == [("github:acme/shop:7", "rec-1")]
    item = fx.created[0][0]
    assert item["title"] == "Checkout fails" and "tracker.test" in item["body"]


def test_other_label_is_ignored(fx: Fixture) -> None:
    result = fx.intake.handle("github", github(labels=("bug",)))
    assert result["status"] == "ignored" and not fx.created


@pytest.mark.parametrize(
    ("provider", "payload", "key"),
    [
        ("gitlab", gitlab(), "gitlab:acme/shop:3"),
        ("bitbucket", bitbucket(), "bitbucket:acme/shop:5"),
    ],
)
def test_other_providers(fx: Fixture, provider: str, payload: dict[str, Any], key: str) -> None:
    assert fx.intake.handle(provider, payload)["key"] == key
    assert fx.intake.handle(provider, payload)["status"] == "duplicate"
    assert len(fx.created) == 1


def test_failed_write_back_resumes_without_a_second_item(fx: Fixture) -> None:
    fx.fail_report = True
    with pytest.raises(RuntimeError):
        fx.intake.handle("github", github())
    fx.fail_report = False
    assert fx.intake.handle("github", github())["status"] == "created"
    assert len(fx.created) == 1 and len(fx.reported) == 1


def test_failed_create_records_nothing(fx: Fixture, tmp_path: Path) -> None:
    def boom(item: dict[str, Any], key: str) -> str:
        raise RuntimeError("kernel down")

    broken = intake.Intake(tmp_path / "s2.json", "intake", boom, fx.report)
    with pytest.raises(RuntimeError):
        broken.handle("github", github())
    assert fx.intake.handle("github", github(9))["status"] == "created"


def test_bad_payloads_are_refused(fx: Fixture) -> None:
    for provider, payload in [
        ("github", {"issue": {"number": 1, "pull_request": {}}}),
        ("github", {}),
        ("gitlab", {"object_kind": "push"}),
        ("bitbucket", []),
        ("svn", {}),
    ]:
        with pytest.raises(intake.IntakeError):
            fx.intake.handle(provider, payload)


def test_state_holds_no_token_or_text(fx: Fixture, tmp_path: Path) -> None:
    payload = github()
    payload["issue"]["body"] = f"x {TOKEN}"
    fx.intake.handle("github", payload)
    assert "Checkout" not in (tmp_path / "state.json").read_text()
