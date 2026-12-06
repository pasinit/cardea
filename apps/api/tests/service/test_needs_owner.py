"""What waits on the owner, and the owner's decision, as the supervisor sees and records it."""

import json
from typing import Any

from fastapi.testclient import TestClient
from test_team_status import setup, team

from cardea.service.app import create_app
from cardea.service.kernel import Kernel

__all__ = ["setup", "team"]

MOCK = "rec-" + "a" * 32
ASK = "rec-" + "b" * 32
LATER = "rec-" + "c" * 32


def plant(kernel: Kernel, record_id: str, data: dict[str, Any], state: str = "open") -> None:
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO records(namespace,collection,record_id,data_json,state,version,"
            "created_by,created_at,updated_at) VALUES ('eng','work',?,?,?,1,'eng-team.lead.0',"
            "'2026-12-01T09:00:00+00:00','2026-12-01T09:00:00+00:00')",
            (record_id, json.dumps(data), state),
        )


def http(kernel: Kernel, method: str, path: str, who: str = "sup-eng", **body: Any) -> Any:
    client = TestClient(create_app(kernel))
    headers = {"Authorization": f"Bearer {who}", "X-Cardea-Auth": "spiffe"}
    return client.request(
        method, f"/v0.2/groups/eng-team/needs-owner{path}",
        params={"namespace": "eng"}, headers=headers, json=body or None,
    )  # fmt: skip


def planted(kernel: Kernel) -> None:
    plant(kernel, ASK, {"title": "Which colour?", "waiting_on": "owner",
                        "waiting_since": "2026-12-02T09:00:00+00:00"})  # fmt: skip
    plant(kernel, MOCK, {"title": "member page", "mock_version": 2,
                         "mock_url": "https://example.com/m.html", "waiting_on": "owner",
                         "waiting_since": "2026-12-01T09:00:00+00:00"})  # fmt: skip
    plant(kernel, LATER, {"title": "other", "waiting_on": "tl",
                          "waiting_since": "2026-12-01T09:00:00+00:00"})  # fmt: skip


def test_the_view_lists_only_what_waits_on_the_owner_longest_first(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    planted(kernel)
    found = http(kernel, "GET", "")
    assert found.status_code == 200
    items = found.json()["items"]
    assert [i["record_id"] for i in items] == [MOCK, ASK]
    assert items[0]["kind"] == "mock" and items[0]["needed"] == "Approve mock v2: member page"
    assert items[0]["mock_url"] == "https://example.com/m.html"
    assert items[1]["kind"] == "question" and items[1]["mock_url"] is None


def test_only_the_groups_supervisor_may_read_or_decide(team: tuple[Kernel, str, str]) -> None:
    kernel = team[0]
    planted(kernel)
    assert http(kernel, "GET", "", who="sup-desk").status_code == 404
    refused = http(kernel, "POST", f"/{MOCK}/decision", who="sup-desk", decision="approve")
    assert refused.status_code == 404


def test_approving_a_mock_records_the_decision_and_hands_the_turn_on(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    planted(kernel)
    done = http(kernel, "POST", f"/{MOCK}/decision", decision="approve")
    assert done.status_code == 200, done.text
    assert done.json()["recorded_as"] == f"Mock approved: {MOCK} v2"
    with kernel.database.read() as conn:
        titles = [
            json.loads(d)["title"]
            for (d,) in conn.exec_driver_sql(
                "SELECT data_json FROM records WHERE collection='decisions'"
            )
        ]
        work = json.loads(
            conn.exec_driver_sql("SELECT data_json FROM records WHERE record_id=?", (MOCK,))
            .scalar_one()
        )
    assert titles == [f"Mock approved: {MOCK} v2"]
    assert work["waiting_on"] == "tl" and work["owner_decision"]["decision"] == "approve"
    assert [i["record_id"] for i in http(kernel, "GET", "").json()["items"]] == [ASK]
    again = http(kernel, "POST", f"/{MOCK}/decision", decision="approve")
    assert (again.status_code, again.json()["code"]) == (409, "not_waiting_on_owner")


def test_changes_and_answers_need_a_comment_and_fit_the_item(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    planted(kernel)
    bare = http(kernel, "POST", f"/{MOCK}/decision", decision="request_changes", comment=" ")
    assert (bare.status_code, bare.json()["code"]) == (400, "comment_required")
    wrong = http(kernel, "POST", f"/{ASK}/decision", decision="approve")
    assert (wrong.status_code, wrong.json()["code"]) == (400, "decision_invalid")
    path = f"/{MOCK}/decision"
    changed = http(kernel, "POST", path, decision="request_changes", comment="Bigger")
    assert changed.json()["recorded_as"] == f"Mock changes requested: {MOCK} v2"
    answered = http(kernel, "POST", f"/{ASK}/decision", decision="answer", comment="Blue")
    assert answered.json()["recorded_as"] == f"Owner answer: {ASK}"
    assert http(kernel, "GET", "").json()["items"] == []
    missing = http(kernel, "POST", f"/rec-{'d' * 32}/decision", decision="answer", comment="x")
    assert missing.status_code == 404
