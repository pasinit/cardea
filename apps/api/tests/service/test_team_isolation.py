"""Two teams on one install stay apart: records, mail, receipts and spend (sellable 1c).

What the kernel enforces between namespaces today, with no users involved. Per-team user
access is a separate item that waits for the login work (1a).
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from test_worked_examples import (
    DESK_POOLS,
    ENG_POOLS,
    act,
    configure,
    example_collections,
    example_group,
    setup,
    tool,
)

from cardea.service.app import create_app
from cardea.service.kernel import Kernel

pytestmark = pytest.mark.loopback

__all__ = ["setup"]


def eng(kernel: Kernel, session: Any, member: str, ops: list[str], script: Any) -> Any:
    state, result = act(
        kernel,
        session,
        namespace="eng",
        supervisor="sup-eng",
        member=member,
        grants=ENG_POOLS[member.split(".")[1]][1],
        operations=ops,
        script=script,
    )
    assert state == "succeeded", (member, result)
    return result


def desk(kernel: Kernel, session: Any, member: str, ops: list[str], script: Any) -> Any:
    state, result = act(
        kernel,
        session,
        namespace="desk",
        supervisor="sup-desk",
        member=member,
        grants=DESK_POOLS[member.split(".")[1]][1],
        operations=ops,
        script=script,
    )
    assert state == "succeeded", (member, result)
    return result


def create(collection: str, key: str, data: dict[str, Any]) -> Any:
    async def script(client: ClientSession) -> Any:
        return await tool(
            client, "records-create", collection=collection, client_key=key, data=data
        )

    return script


ORDER = {
    "instrument": "XYZ",
    "side": "buy",
    "qty": 1,
    "limit_price": 10.5,
    "rationale": "Mean reversion",
}


@pytest.fixture
def both(setup: tuple[Kernel, Any, Any]) -> tuple[Kernel, Any, str, str]:
    kernel, session, _ = setup
    configure(
        kernel,
        "eng",
        "sup-eng",
        example_collections("software-team"),
        example_group("software-team"),
    )
    configure(
        kernel,
        "desk",
        "sup-desk",
        example_collections("trading-desk"),
        example_group("trading-desk"),
    )
    item = eng(
        kernel,
        session,
        "eng-team.product.0",
        ["records.create"],
        create("work", "a", {"title": "a"}),
    )["record"]["record_id"]
    order = desk(
        kernel,
        session,
        "desk.analyst.0",
        ["records.create", "risk.check"],
        create("orders", "o", ORDER),
    )["record"]["record_id"]
    return kernel, session, item, order


def test_an_agent_reads_and_writes_only_its_own_teams_records(
    both: tuple[Kernel, Any, str, str],
) -> None:
    kernel, session, item, order = both

    async def probe(client: ClientSession) -> Any:
        return {
            "own": await tool(client, "records-get", collection="work", record_id=item),
            "foreign": await tool(client, "records-get", collection="work", record_id=order),
            "orders": await tool(client, "records-query", collection="orders"),
            "listing": await tool(client, "records-query", collection="work"),
            "write": await tool(
                client, "records-create", collection="orders", client_key="x", data=ORDER
            ),
        }

    seen = eng(kernel, session, "eng-team.product.0", ["records.get", "records.query"], probe)
    assert seen["own"]["record"]["record_id"] == item
    assert "error" in seen["foreign"]
    assert "error" in seen["orders"]
    assert [r["record_id"] for r in seen["listing"]["records"]] == [item]
    assert "error" in seen["write"]


def test_a_team_cannot_address_or_read_the_other_teams_mail(
    both: tuple[Kernel, Any, str, str],
) -> None:
    kernel, session, _, _ = both

    async def send(client: ClientSession) -> Any:
        return await tool(
            client,
            "mailbox-send",
            client_key="leak",
            to={"pool": "desk.risk"},
            parts=[{"text": "secret"}],
        )

    eng(kernel, session, "eng-team.lead.0", ["mailbox.send"], send)
    with kernel.database.read() as conn:
        rows = conn.exec_driver_sql(
            "SELECT d.namespace, d.recipient_id FROM mailbox_deliveries d"
        ).all()
    assert all(row[0] != "desk" for row in rows)
    assert not [r for r in rows if str(r[1]).startswith("desk.")]


def test_receipts_and_tasks_carry_their_own_namespace(
    both: tuple[Kernel, Any, str, str],
) -> None:
    kernel, _, _, _ = both
    with kernel.database.read() as conn:
        rows = conn.exec_driver_sql(
            "SELECT namespace, record_id FROM records ORDER BY namespace"
        ).all()
        bound = conn.exec_driver_sql("SELECT namespace, agent_id FROM task_bindings").all()
    assert {r[0] for r in rows} == {"eng", "desk"}
    for namespace, agent in bound:
        assert str(agent).startswith("eng-team." if namespace == "eng" else "desk.")


def test_a_supervisor_reads_only_its_own_teams_overview_and_groups(
    both: tuple[Kernel, Any, str, str],
) -> None:
    kernel, _, _, _ = both
    client = TestClient(create_app(kernel))

    def get(path: str, who: str, **params: str) -> Any:
        return client.get(
            f"/v0.2{path}",
            params=params,
            headers={"Authorization": f"Bearer {who}", "X-Cardea-Auth": "spiffe"},
        )

    assert get("/groups/desk/overview", "sup-eng", namespace="desk").status_code == 404
    assert get("/groups/eng-team/overview", "sup-desk", namespace="eng").status_code == 404
    assert get("/groups/desk/overview", "sup-desk", namespace="desk").status_code == 200
