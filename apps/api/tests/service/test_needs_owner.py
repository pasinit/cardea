"""What waits on the owner, and the owner's decision, as the supervisor sees and records it."""

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from team_kit_turn import TEAM_KIT_TURN, set_turn
from test_team_status import setup, team

from cardea.service import needs_owner
from cardea.service.app import create_app
from cardea.service.kernel import Kernel
from cardea.service.records import CollectionDocument, apply_collection
from cardea.service.turn_spec import TurnSpec

__all__ = ["setup", "team"]

MOCK = "rec-" + "a" * 32
ASK = "rec-" + "b" * 32
LATER = "rec-" + "c" * 32


@pytest.fixture(autouse=True)
def kit_turn(team: tuple[Kernel, str, str]) -> Iterator[None]:
    """The software team's `work` collection carries the team kit's turn block."""
    with team[0].database.engine.begin() as conn:
        set_turn(conn, "eng", "work", TEAM_KIT_TURN)
    yield


def plant(
    kernel: Kernel,
    record_id: str,
    data: dict[str, Any],
    state: str = "open",
    collection: str = "work",
    namespace: str = "eng",
) -> None:
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO records(namespace,collection,record_id,data_json,state,version,"
            "created_by,created_at,updated_at) VALUES (?,?,?,?,?,1,'eng-team.lead.0',"
            "'2026-12-01T09:00:00+00:00','2026-12-01T09:00:00+00:00')",
            (namespace, collection, record_id, json.dumps(data), state),
        )


def http(kernel: Kernel, method: str, path: str, who: str = "sup-eng", **body: Any) -> Any:
    client = TestClient(create_app(kernel))
    headers = {"Authorization": f"Bearer {who}", "X-Cardea-Auth": "spiffe"}
    return client.request(
        method,
        f"/v0.2/groups/eng-team/needs-owner{path}",
        params={"namespace": "eng"},
        headers=headers,
        json=body or None,
    )


def planted(kernel: Kernel) -> None:
    since = "2026-12-01T09:00:00+00:00"
    later = "2026-12-02T09:00:00+00:00"
    plant(kernel, ASK, {"title": "Which colour?", "waiting_on": "owner", "waiting_since": later})
    mock = {
        "title": "member page",
        "mock_version": 2,
        "mock_url": "https://example.com/m.html",
        "waiting_on": "owner",
        "waiting_since": since,
    }
    plant(kernel, MOCK, mock)
    plant(kernel, LATER, {"title": "other", "waiting_on": "tl", "waiting_since": since})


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
        stored = conn.exec_driver_sql(
            "SELECT data_json FROM records WHERE record_id=?", (MOCK,)
        ).scalar_one()
        work = json.loads(stored)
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


def mail(kernel: Kernel, sender: str, to: str, text: str, kind: str, at: str, key: str) -> None:
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO mailbox_messages(message_id,namespace,kind,sender_id,supervisor_id,"
            "client_key,request_sha256,to_kind,to_address,parts_json,body_bytes,"
            "max_deliveries,created_at,owner_kind) VALUES "
            "(?,'eng','message',?,'sup-eng',?,'x','instance',?,?,10,3,?,?)",
            (key, sender, key, to, json.dumps([{"text": text}]), at, kind),
        )


def test_questions_wait_on_the_owner_and_updates_go_to_a_feed(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    lead, dev = "eng-team.lead.0", "eng-team.dev.0"
    mail(kernel, lead, "sup-eng", "Budget?", "question", "2026-12-03T09:00:00+00:00", "q1")
    mail(kernel, dev, "sup-eng", "Which port?", "question", "2026-12-03T10:00:00+00:00", "q2")
    mail(kernel, lead, "sup-eng", "Merged 3 PRs", "update", "2026-12-03T11:00:00+00:00", "u1")
    mail(kernel, "sup-eng", dev, "Port 80", "update", "2026-12-03T12:00:00+00:00", "a1")
    body = http(kernel, "GET", "").json()
    assert [q["title"] for q in body["questions"]] == ["Budget?"]
    assert [u["title"] for u in body["updates"]] == ["Merged 3 PRs"]
    assert body["waiting_count"] == 1


def dead(kernel: Kernel, key: str) -> int:
    mail(kernel, "sup-eng", "eng-team.dev.0", "Do it", "update", "2026-12-03T09:00:00+00:00", key)
    with kernel.database.engine.begin() as conn:
        return int(
            conn.exec_driver_sql(
                "INSERT INTO mailbox_deliveries(message_id,namespace,recipient_id,state,"
                "deliveries,updated_at) VALUES (?,'eng','eng-team.dev.0','dead',3,"
                "'2026-12-03T10:00:00+00:00') RETURNING delivery_id",
                (key,),
            ).scalar_one()
        )


def test_dead_mail_is_listed_and_retry_or_discard_settles_it_once(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    first, second = dead(kernel, "d1"), dead(kernel, "d2")
    listed = http(kernel, "GET", "").json()
    assert [d["delivery_id"] for d in listed["dead_mail"]] == [first, second]
    assert listed["dead_mail"][0]["attempts"] == 3
    assert listed["waiting_count"] == 0
    path = "/dead-mail/"
    discarded = http(kernel, "POST", f"{path}{first}", action="discard")
    assert discarded.status_code == 200, discarded.text
    assert discarded.json()["retry_delivery_id"] is None
    retried = http(kernel, "POST", f"{path}{second}", action="retry")
    assert retried.status_code == 200, retried.text
    fresh = retried.json()["retry_delivery_id"]
    assert fresh and fresh not in (first, second)
    for again in (first, second):
        repeat = http(kernel, "POST", f"{path}{again}", action="retry")
        assert repeat.status_code == 409
        assert repeat.json()["code"] == "dead_mail_settled"
    assert http(kernel, "GET", "").json()["dead_mail"] == []
    with kernel.database.engine.begin() as conn:
        state = conn.exec_driver_sql(
            "SELECT state,deliveries FROM mailbox_deliveries WHERE delivery_id=?", (fresh,)
        ).one()
        receipts = conn.exec_driver_sql("SELECT COUNT(*) FROM mailbox_dead_actions").scalar()
    assert tuple(state) == ("pending", 0)
    assert receipts == 2
    assert http(kernel, "POST", f"{path}999", action="retry").status_code == 404
    assert http(kernel, "POST", f"{path}{fresh}", action="retry").status_code == 404


# A team organised differently: another owner value, label, decisions collection and hand-off.
DESIGN_TURN: dict[str, Any] = {
    "values": ["maker", "lead", "boss"],
    "live_states": ["in_review"],
    "owner": {
        "value": "boss",
        "hand_to": "lead",
        "decisions_collection": "rulings",
        "approval": {
            "label": "design",
            "version_field": "design_version",
            "url_field": "design_url",
            "title_pattern": "\\bdesign r(\\d+)\\b",
        },
    },
}
DESIGN = "rec-" + "d" * 32
RENAMED = "rec-" + "e" * 32
WONDER = "rec-" + "f" * 32
OTHER = "rec-" + "1" * 32
FINISHED = "rec-" + "2" * 32


SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}}}
FLOW = {"states": ["open", "in_review", "done"], "initial": "open", "terminal": ["done"]}


def add_collection(
    kernel: Kernel,
    name: str,
    extra: dict[str, Any] | None = None,
    turn: dict[str, Any] | None = None,
    *,
    grouped: bool = True,
    namespace: str = "eng",
    supervisor: str = "sup-eng",
) -> None:
    """Apply a collection (with `turn`, as the stored spec holds it) and, for the software
    team's namespace, list it among the group's collections unless `grouped` is false."""
    spec = {"supervisor": supervisor, "schema": SCHEMA, **(extra or {})}
    document = CollectionDocument.model_validate(
        {"metadata": {"name": name, "namespace": namespace}, "spec": spec}
    )
    with kernel.database.engine.begin() as conn:
        apply_collection(conn, supervisor, document, dry_run=False)
        if turn is not None:
            set_turn(conn, namespace, name, turn)
        if grouped and namespace == "eng":
            group = json.loads(
                conn.exec_driver_sql(
                    "SELECT spec_json FROM agent_groups WHERE name='eng-team'"
                ).scalar_one()
            )
            group["collections"] += [name]
            conn.exec_driver_sql(
                "UPDATE agent_groups SET spec_json=? WHERE name='eng-team'", (json.dumps(group),)
            )


def add_design_team(kernel: Kernel) -> None:
    """Two more collections in the group: `reviews` (the turn block above) and `rulings`."""
    add_collection(kernel, "reviews", FLOW, DESIGN_TURN)
    add_collection(kernel, "rulings")


def titles(kernel: Kernel, collection: str) -> list[str]:
    with kernel.database.read() as conn:
        return [
            json.loads(d)["title"]
            for (d,) in conn.exec_driver_sql(
                "SELECT data_json FROM records WHERE collection=? ORDER BY seq", (collection,)
            )
        ]


def turn_on(kernel: Kernel, record_id: str) -> Any:
    with kernel.database.read() as conn:
        return json.loads(
            conn.exec_driver_sql(
                "SELECT data_json FROM records WHERE record_id=?", (record_id,)
            ).scalar_one()
        )


def plant_design_items(kernel: Kernel) -> None:
    since = "2026-12-01T09:00:00+00:00"
    boss = {"waiting_on": "boss", "waiting_since": since}
    plant(
        kernel,
        DESIGN,
        {"title": "Landing page", "design_version": 3, "design_url": "/d.html", **boss},
        "in_review",
        "reviews",
    )
    plant(kernel, RENAMED, {"title": "Menu design r4", **boss}, "in_review", "reviews")
    plant(kernel, WONDER, {"title": "Which font?", **boss}, "in_review", "reviews")
    # Not the owner's turn here: `owner` is another collection's value.
    plant(
        kernel,
        OTHER,
        {"title": "x", "waiting_on": "owner", "waiting_since": since},
        "open",
        "reviews",
    )
    # Finished items never wait.
    plant(kernel, FINISHED, {"title": "y design r1", **boss}, "done", "reviews")


def test_another_owner_configuration_lists_and_titles_by_its_own_names(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    add_design_team(kernel)
    plant_design_items(kernel)
    plant(
        kernel,
        MOCK,
        {
            "title": "kit mock v2",
            "waiting_on": "owner",
            "waiting_since": "2026-12-02T09:00:00+00:00",
        },
    )
    items = http(kernel, "GET", "").json()["items"]
    assert [i["record_id"] for i in items] == [DESIGN, RENAMED, WONDER, MOCK]
    design, renamed, question, kit = items
    assert (design["kind"], design["needed"]) == ("design", "Approve design v3: Landing page")
    assert (design["mock_version"], design["mock_url"]) == (3, "/d.html")
    assert (renamed["kind"], renamed["mock_version"]) == ("design", 4)
    assert renamed["needed"] == "Approve design v4: Menu design r4"
    assert (question["kind"], question["mock_version"]) == ("question", None)
    # The team kit's collection keeps its own configuration beside it.
    assert (kit["kind"], kit["needed"]) == ("mock", "Approve mock v2: kit mock v2")

    path = f"/{DESIGN}/decision"
    approved = http(kernel, "POST", path, decision="approve").json()
    assert approved["recorded_as"] == f"Design approved: {DESIGN} v3"
    changes = http(kernel, "POST", f"/{RENAMED}/decision", decision="request_changes", comment="No")
    assert changes.json()["recorded_as"] == f"Design changes requested: {RENAMED} v4"
    answer = http(kernel, "POST", f"/{WONDER}/decision", decision="answer", comment="Serif")
    assert answer.json()["recorded_as"] == f"Owner answer: {WONDER}"
    assert titles(kernel, "rulings") == [
        f"Design approved: {DESIGN} v3",
        f"Design changes requested: {RENAMED} v4",
        f"Owner answer: {WONDER}",
    ]
    assert titles(kernel, "decisions") == []
    for record_id in (DESIGN, RENAMED, WONDER):
        assert turn_on(kernel, record_id)["waiting_on"] == "lead"
    assert turn_on(kernel, DESIGN)["owner_decision"]["decision"] == "approve"
    assert [i["record_id"] for i in http(kernel, "GET", "").json()["items"]] == [MOCK]
    # The item that waits on another collection's owner value is not this block's to decide.
    refused = http(kernel, "POST", f"/{OTHER}/decision", decision="answer", comment="x")
    assert (refused.status_code, refused.json()["code"]) == (409, "not_waiting_on_owner")
    done = http(kernel, "POST", f"/{FINISHED}/decision", decision="approve")
    assert (done.status_code, done.json()["code"]) == (409, "not_waiting_on_owner")
    # The kit's decision still goes to its own collection and hands the turn to its own value.
    assert http(kernel, "POST", f"/{MOCK}/decision", decision="approve").status_code == 200
    assert titles(kernel, "decisions") == [f"Mock approved: {MOCK} v2"]
    assert turn_on(kernel, MOCK)["waiting_on"] == "tl"


def test_the_longest_wait_is_first_across_collections(team: tuple[Kernel, str, str]) -> None:
    kernel = team[0]
    add_design_team(kernel)
    plant_design_items(kernel)
    waiting = {"waiting_on": "owner"}
    plant(kernel, MOCK, {"title": "a", **waiting, "waiting_since": "2026-12-01T10:00:00+00:00"})
    plant(kernel, ASK, {"title": "b", **waiting})
    order = [i["record_id"] for i in http(kernel, "GET", "").json()["items"]]
    assert order == [DESIGN, RENAMED, WONDER, MOCK, ASK]


def test_a_collection_without_an_owner_block_is_never_listed_or_decided(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    planted(kernel)
    assert len(http(kernel, "GET", "").json()["items"]) == 2
    without_owner = {k: v for k, v in TEAM_KIT_TURN.items() if k != "owner"}
    for turn in (without_owner, None):
        with kernel.database.engine.begin() as conn:
            set_turn(conn, "eng", "work", turn)
        found = http(kernel, "GET", "")
        assert found.status_code == 200 and found.json()["items"] == []
        refused = http(kernel, "POST", f"/{MOCK}/decision", decision="approve")
        assert (refused.status_code, refused.json()["code"]) == (404, "record_not_found")
    assert titles(kernel, "decisions") == []


def test_an_owner_block_needs_a_decisions_collection_of_the_group(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    planted(kernel)
    owner = TEAM_KIT_TURN["owner"]
    for decisions in ("elsewhere", None):
        turn = {**TEAM_KIT_TURN, "owner": {**owner, "decisions_collection": decisions}}
        with kernel.database.engine.begin() as conn:
            set_turn(conn, "eng", "work", turn)
        refused = http(kernel, "POST", f"/{MOCK}/decision", decision="approve")
        assert (refused.status_code, refused.json()["code"]) == (404, "collection_not_found")
        assert turn_on(kernel, MOCK)["waiting_on"] == "owner"
        # The queue itself still lists what waits.
        assert len(http(kernel, "GET", "").json()["items"]) == 2


def test_an_approval_needs_a_version_and_an_owner_without_one_only_asks(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    since = "2026-12-01T09:00:00+00:00"
    wait = {"waiting_on": "owner", "waiting_since": since}
    plant(kernel, MOCK, {"title": "mock v0", **wait})
    plant(kernel, ASK, {"title": "t", "mock_version": True, "mock_url": "javascript:x", **wait})
    plant(kernel, LATER, {"title": "mock v7", "mock_url": "javascript:x", **wait})
    kinds = {i["record_id"]: i for i in http(kernel, "GET", "").json()["items"]}
    # A title that says `v0` stays an approval whose text asks a question, as it always was.
    assert (kinds[MOCK]["kind"], kinds[MOCK]["mock_version"]) == ("mock", 0)
    assert kinds[MOCK]["needed"] == "Answer a question: mock v0"
    assert kinds[ASK]["kind"] == "question"
    assert (kinds[LATER]["kind"], kinds[LATER]["mock_url"]) == ("mock", None)
    plain = {
        **TEAM_KIT_TURN,
        "owner": {k: v for k, v in TEAM_KIT_TURN["owner"].items() if k != "approval"},
    }
    with kernel.database.engine.begin() as conn:
        set_turn(conn, "eng", "work", plain)
    items = http(kernel, "GET", "").json()["items"]
    assert {i["kind"] for i in items} == {"question"}
    assert {i["mock_version"] for i in items} == {None}
    approve = http(kernel, "POST", f"/{LATER}/decision", decision="approve")
    assert (approve.status_code, approve.json()["code"]) == (400, "decision_invalid")


def test_turn_of_reads_the_collections_block(team: tuple[Kernel, str, str]) -> None:
    kernel = team[0]
    with kernel.database.read() as conn:
        assert needs_owner.turn_of(conn, "eng", "work") == TurnSpec.model_validate(TEAM_KIT_TURN)
        assert needs_owner.turn_of(conn, "eng", "decisions") is None
        assert needs_owner.turn_of(conn, "eng", "nothing") is None
    assert TurnSpec.model_validate(DESIGN_TURN).owner is not None


def test_the_version_is_found_in_the_whole_title(team: tuple[Kernel, str, str]) -> None:
    kernel = team[0]
    wait = {"waiting_on": "owner", "waiting_since": "2026-12-01T09:00:00+00:00"}
    straddle = "x" * 192 + " mock v12 please"
    beyond = "y" * 250 + " mock v3"
    plant(kernel, MOCK, {"title": straddle, **wait})
    plant(kernel, ASK, {"title": beyond, **wait})
    plant(kernel, LATER, {"title": "arabic mock v\u0663", **wait})
    items = {i["record_id"]: i for i in http(kernel, "GET", "").json()["items"]}
    assert (items[MOCK]["kind"], items[MOCK]["mock_version"]) == ("mock", 12)
    assert (items[ASK]["kind"], items[ASK]["mock_version"]) == ("mock", 3)
    assert items[ASK]["needed"] == f"Approve mock v3: {beyond[:200]}"
    assert items[LATER]["mock_version"] == 3
    done = http(kernel, "POST", f"/{ASK}/decision", decision="approve")
    assert done.status_code == 200, done.text
    assert done.json()["recorded_as"] == f"Mock approved: {ASK} v3"


def test_a_collection_outside_the_group_is_neither_listed_nor_decided(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    add_collection(kernel, "elsewhere", FLOW, DESIGN_TURN, grouped=False)
    add_collection(kernel, "rulings")
    plant(kernel, DESIGN, {"title": "x", "waiting_on": "boss"}, "in_review", "elsewhere")
    assert http(kernel, "GET", "").json()["items"] == []
    refused = http(kernel, "POST", f"/{DESIGN}/decision", decision="answer", comment="x")
    assert (refused.status_code, refused.json()["code"]) == (404, "record_not_found")
    assert turn_on(kernel, DESIGN)["waiting_on"] == "boss"


def test_another_namespaces_queue_is_neither_listed_nor_decided(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    add_collection(kernel, "work", namespace="desk", supervisor="sup-desk", turn=TEAM_KIT_TURN)
    add_collection(kernel, "decisions", namespace="desk", supervisor="sup-desk")
    data = {"title": "mock v1", "waiting_on": "owner", "waiting_since": "2026-12-01T09:00:00+00:00"}
    plant(kernel, MOCK, data, namespace="desk")
    assert http(kernel, "GET", "").json()["items"] == []
    refused = http(kernel, "POST", f"/{MOCK}/decision", decision="approve")
    assert (refused.status_code, refused.json()["code"]) == (404, "record_not_found")
    assert turn_on(kernel, MOCK)["waiting_on"] == "owner"


def test_at_most_fifty_items_are_listed_across_collections_and_one_more_is_flagged(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    add_design_team(kernel)

    def wait(n: int, on: str) -> dict[str, Any]:
        return {
            "title": f"t{n}",
            "waiting_on": on,
            "waiting_since": f"2026-12-01T09:{n:02d}:00+00:00",
        }

    def plant_many(first: int, last: int) -> None:
        for n in range(first, last):
            record_id = f"rec-{n:032x}"
            if n % 2:
                plant(kernel, record_id, wait(n, "boss"), "in_review", "reviews")
            else:
                plant(kernel, record_id, wait(n, "owner"))

    plant_many(0, 50)
    body = http(kernel, "GET", "").json()
    assert (len(body["items"]), body["truncated"], body["waiting_count"]) == (50, 0, 50)
    plant_many(50, 60)
    body = http(kernel, "GET", "").json()
    assert (len(body["items"]), body["truncated"]) == (50, 1)
    shown = [i["waiting_since"] for i in body["items"]]
    assert shown == sorted(shown) and shown[0].startswith("2026-12-01T09:00")


def test_a_turn_block_that_does_not_parse_is_skipped_and_reported_once(
    team: tuple[Kernel, str, str], logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(needs_owner, "_reported", set())
    kernel = team[0]
    planted(kernel)
    # An owner value outside the block's values, and a spec that is not JSON at all.
    invalid = {**DESIGN_TURN, "owner": {**DESIGN_TURN["owner"], "value": "nobody"}}
    add_collection(kernel, "broken", FLOW, invalid)
    add_collection(kernel, "garbled", FLOW)
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE collections SET spec_json='{' WHERE name='garbled'")
    plant(kernel, DESIGN, {"title": "x", "waiting_on": "nobody"}, "in_review", "broken")
    for _ in range(2):
        found = http(kernel, "GET", "")
        assert [i["record_id"] for i in found.json()["items"]] == [MOCK, ASK]
    warned = [
        r
        for r in logs.records
        if r.levelno == logging.WARNING and r.name == "cardea.service.needs_owner"
    ]
    assert [r.getMessage() for r in warned] == [
        "collection eng/broken has a turn block that does not parse"
    ]
    with kernel.database.read() as conn:
        assert needs_owner.turn_of(conn, "eng", "broken") is None
        assert needs_owner.turn_of(conn, "eng", "garbled") is None
        assert needs_owner.turn_of(conn, "eng", "work") is not None
    refused = http(kernel, "POST", f"/{DESIGN}/decision", decision="answer", comment="x")
    assert refused.status_code == 404
    assert http(kernel, "POST", f"/{MOCK}/decision", decision="approve").status_code == 200


def test_a_group_that_cannot_record_decisions_is_refused_before_any_lookup(
    team: tuple[Kernel, str, str],
) -> None:
    kernel = team[0]
    owner = {**TEAM_KIT_TURN["owner"], "decisions_collection": "elsewhere"}
    with kernel.database.engine.begin() as conn:
        set_turn(conn, "eng", "work", {**TEAM_KIT_TURN, "owner": owner})
    missing = http(kernel, "POST", f"/rec-{'d' * 32}/decision", decision="answer", comment="x")
    assert (missing.status_code, missing.json()["code"]) == (404, "collection_not_found")
