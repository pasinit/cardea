"""What waits on the owner, and the owner's decision (ADR-034 amendment, 2026-12-06).

`GET /v0.2/groups/{name}/needs-owner` lists the group's work items whose turn is the owner's
(`waiting_on` = `owner`), longest wait first, each saying what is needed: a mock to approve
(`kind` `mock`, its `mock_version` and, when the item names one, `mock_url`) or a question.
`POST /v0.2/groups/{name}/needs-owner/{record_id}/decision` records the owner's answer in
the `decisions` collection in the same transaction, as the UX designer records it today
(`Mock approved: <record_id> v<N>`), and hands the item's turn to the team lead.

The rights are the supervisor's, as for the overview; a write also refuses a disabled
supervisor. A decision on an item that no longer waits on the owner is refused
(`not_waiting_on_owner`), so a repeated submit records nothing twice.
"""

import json
import re
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field

from cardea.service import records, waiting
from cardea.service.database import Fault
from cardea.service.models import now
from cardea.service.policy import Policy

if TYPE_CHECKING:
    from cardea.service.auth import Proof
    from cardea.service.kernel import Kernel

MAX_ITEMS = 50
MAX_TITLE = 200
MAX_COMMENT = 4000
MAX_URL = 500
MOCK_TITLE = re.compile(r"\bmock v(\d+)\b", re.IGNORECASE)
URL = re.compile(r"^(https://|/)[^\s<>\"']+$")
DECISIONS = "decisions"


class DeadMailAction(BaseModel):
    """`POST /v0.2/groups/{name}/needs-owner/dead-mail/{delivery_id}`: retry or discard."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["retry", "discard"]


class OwnerDecision(BaseModel):
    """`POST /v0.2/groups/{name}/needs-owner/{record_id}/decision`: what the owner decides."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "request_changes", "answer"]
    comment: str = Field(default="", max_length=MAX_COMMENT)


def _mock_version(data: dict[str, Any]) -> int | None:
    found = data.get("mock_version")
    if isinstance(found, int) and not isinstance(found, bool) and found > 0:
        return found
    title = data.get("title")
    match = MOCK_TITLE.search(title) if isinstance(title, str) else None
    return int(match.group(1)) if match else None


def _view(row: sa.RowMapping) -> dict[str, Any]:
    data = json.loads(row["data_json"])
    title = str(data.get("title") or row["record_id"])[:MAX_TITLE]
    version = _mock_version(data)
    url = data.get("mock_url")
    since = data.get("waiting_since")
    return {
        "record_id": row["record_id"],
        "kind": "mock" if version is not None else "question",
        "needed": (
            f"Approve mock v{version}: {title}" if version else f"Answer a question: {title}"
        ),
        "title": title,
        "mock_version": version,
        "mock_url": url if version and isinstance(url, str) and URL.match(url) else None,
        "waiting_since": since if isinstance(since, str) else None,
        "state": row["state"],
    }


def _items(conn: sa.Connection, namespace: str) -> list[sa.RowMapping]:
    return list(
        conn.exec_driver_sql(
            "SELECT record_id,state,data_json FROM records WHERE namespace=? AND "
            "collection='work' AND json_extract(data_json,'$.waiting_on')='owner' "
            "AND state NOT IN ('done','cancelled') "
            "ORDER BY json_extract(data_json,'$.waiting_since') IS NULL,"
            "json_extract(data_json,'$.waiting_since'),seq LIMIT ?",
            (namespace, MAX_ITEMS + 1),
        ).mappings()
    )


def _preview(parts_json: str) -> str:
    try:
        parts = json.loads(parts_json)
    except ValueError:
        return ""
    for part in parts if isinstance(parts, list) else []:
        text = part.get("text") if isinstance(part, dict) else None
        if isinstance(text, str) and text.strip():
            return text.strip()[:MAX_TITLE]
    return ""


def _mail(conn: sa.Connection, namespace: str, owner: str) -> tuple[list[dict[str, Any]], ...]:
    """The owner's mail: unanswered questions (they wait on the owner) and the updates feed.

    A question is answered once the owner sent its sender a later message. Messages the
    owner sent, and kernel notices, are neither.
    """
    base = (
        "SELECT m.message_id,m.sender_id,m.owner_kind,m.parts_json,m.created_at "
        "FROM mailbox_messages m WHERE m.namespace=? AND m.kind='message' AND "
        "m.to_kind='instance' AND m.to_address=? AND m.sender_id<>? AND "
    )
    unanswered = (
        "m.owner_kind='question' AND NOT EXISTS(SELECT 1 FROM mailbox_messages a "
        "WHERE a.namespace=m.namespace AND a.sender_id=? AND a.to_kind='instance' AND "
        "a.to_address=m.sender_id AND a.created_at>m.created_at) "
    )
    others = "m.owner_kind<>'question' "
    order = "ORDER BY m.created_at DESC,m.message_id LIMIT ?"

    def fetch(sql: str, args: tuple[Any, ...]) -> list[sa.RowMapping]:
        # Separate queries, each with its own limit, so a burst of updates or of answered
        # questions never pushes an unanswered question out of the window.
        return list(conn.exec_driver_sql(base + sql + order, args).mappings())

    def entry(row: sa.RowMapping) -> dict[str, Any]:
        return {
            "message_id": row["message_id"],
            "sender": row["sender_id"],
            "title": _preview(row["parts_json"]) or "(no text)",
            "created_at": row["created_at"],
        }

    found = fetch(unanswered, (namespace, owner, owner, owner, MAX_ITEMS))
    rest = fetch(others, (namespace, owner, owner, MAX_ITEMS))
    return [entry(r) for r in found], [entry(r) for r in rest]


DEAD_MAIL = (
    "SELECT d.delivery_id,d.message_id,COALESCE(d.recipient_id,d.pool) AS recipient,"
    "d.deliveries,d.updated_at,m.parts_json FROM mailbox_deliveries d "
    "JOIN mailbox_messages m USING(message_id) WHERE d.namespace=? AND d.state='dead' "
    "AND m.kind='message' AND m.supervisor_id=? AND NOT EXISTS(SELECT 1 FROM "
    "mailbox_dead_actions a WHERE a.delivery_id=d.delivery_id) "
    "ORDER BY d.updated_at,d.delivery_id LIMIT ?"
)


def _dead_mail(conn: sa.Connection, namespace: str, owner: str) -> list[dict[str, Any]]:
    """Undeliverable mail the owner may retry or discard, oldest first."""
    rows = conn.exec_driver_sql(DEAD_MAIL, (namespace, owner, MAX_ITEMS)).mappings()
    return [
        {
            "delivery_id": r["delivery_id"],
            "message_id": r["message_id"],
            "recipient": r["recipient"],
            "attempts": r["deliveries"],
            "title": _preview(r["parts_json"]) or "(no text)",
            "failed_at": r["updated_at"],
        }
        for r in rows
    ]


def view(kernel: "Kernel", proof: "Proof", namespace: str, name: str) -> dict[str, Any]:
    from cardea.service.team_status import _check, _envelope

    with kernel.database.read() as conn:
        owner, _ = _check(conn, proof, namespace, name)
        rows = _items(conn, namespace)
        questions, updates = _mail(conn, namespace, owner)
        dead = _dead_mail(conn, namespace, owner)
        shown = rows[:MAX_ITEMS]
        return {
            **_envelope(name, namespace, now()),
            "items": [_view(r) for r in shown],
            "questions": questions,
            "updates": updates,
            "waiting_count": len(shown) + len(questions),
            "dead_mail": dead,
            "truncated": max(0, len(rows) - MAX_ITEMS),
        }


def _title(item: dict[str, Any], decision: str) -> str:
    version = item["mock_version"]
    if item["kind"] == "mock":
        if decision == "approve":
            return f"Mock approved: {item['record_id']} v{version}"
        return f"Mock changes requested: {item['record_id']} v{version}"
    return f"Owner answer: {item['record_id']}"


def decide(
    kernel: "Kernel",
    proof: "Proof",
    namespace: str,
    name: str,
    record_id: str,
    body: OwnerDecision,
) -> dict[str, Any]:
    from cardea.service.groups import _owned

    comment = body.comment.strip()
    with kernel.database.engine.begin() as conn:
        principal = proof.resolve(conn)
        _owned(conn, principal, namespace, name)
        policy = Policy(conn)
        policy.principal(principal)
        policy.require(principal, namespace, "groups.manage")
        spec_json = conn.exec_driver_sql(
            "SELECT spec_json FROM agent_groups WHERE namespace=? AND name=?", (namespace, name)
        ).scalar_one()
        if DECISIONS not in json.loads(spec_json).get("collections", []):
            raise Fault("collection_not_found", "No accessible collection", 404)
        row = (
            conn.exec_driver_sql(
                "SELECT * FROM records WHERE namespace=? AND collection='work' AND record_id=?",
                (namespace, record_id),
            )
            .mappings()
            .first()
        )
        if row is None:
            raise Fault("record_not_found", "No such record", 404)
        data = json.loads(row["data_json"])
        if data.get("waiting_on") != "owner" or row["state"] in ("done", "cancelled"):
            raise Fault("not_waiting_on_owner", "The item does not wait on the owner", 409)
        item = _view(row)
        if (item["kind"] == "mock") == (body.decision == "answer"):
            raise Fault("decision_invalid", "That decision does not fit this item", 400)
        if body.decision != "approve" and not comment:
            raise Fault("comment_required", "A comment is needed with this decision", 400)
        at = now()
        title = _title(item, body.decision)
        text = comment or "Approved by the owner."
        collection = records._row(conn, namespace, DECISIONS)
        if collection is None:
            raise Fault("collection_not_found", "No accessible collection", 404)
        cspec = records.CollectionSpec.model_validate_json(collection["spec_json"])
        stamp = at.isoformat()
        created: dict[str, Any] = {
            "collection": DECISIONS,
            "record_id": "rec-" + uuid4().hex,
            "data": {"title": title, "decision": f"{text}\n(Owner, from the dashboard.)"},
            "labels": [],
            "links": [],
            "state": cspec.initial,
            "holder": None,
            "claim_epoch": 0,
            "lease_expires_at": None,
            "version": 1,
            "created_by": principal,
            "created_at": stamp,
            "updated_at": stamp,
        }
        conn.exec_driver_sql(
            "INSERT INTO records(namespace,collection,record_id,data_json,labels_json,"
            "links_json,state,version,created_by,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,1,?,?,?)",
            (
                namespace,
                DECISIONS,
                created["record_id"],
                json.dumps(created["data"]),
                "[]",
                "[]",
                created["state"],
                principal,
                stamp,
                stamp,
            ),
        )
        records.append_history(conn, namespace, "created", principal, None, None, None, created)
        records.journal(conn, namespace, "created", created, principal, None, at, {})
        old = records.record_view(row)
        new_data = waiting.apply(data, "tl", at)
        new_data["owner_decision"] = {"decision": body.decision, "at": stamp}
        conn.exec_driver_sql(
            "UPDATE records SET data_json=?,version=version+1,updated_at=? WHERE seq=?",
            (json.dumps(new_data), stamp, row["seq"]),
        )
        updated = {**old, "data": new_data, "version": int(row["version"]) + 1, "updated_at": stamp}
        detail = {"decision": body.decision, "decision_record": created["record_id"]}
        records.append_history(
            conn, namespace, "updated", principal, None, None, old, updated, detail
        )
        records.journal(conn, namespace, "updated", updated, principal, None, at, {})
    return {
        "schema_version": "0.2",
        "record_id": record_id,
        "decision": body.decision,
        "recorded_as": title,
        "decision_record_id": created["record_id"],
        "recorded_at": stamp,
    }


def act_on_dead_mail(
    kernel: "Kernel",
    proof: "Proof",
    namespace: str,
    name: str,
    delivery_id: int,
    body: DeadMailAction,
) -> dict[str, Any]:
    """Retry (queue a fresh delivery of the message) or discard one undeliverable delivery.

    Each choice is one receipt row, written in the same transaction as its effect; a
    delivery already settled by a choice is refused (`dead_mail_settled`), so a repeated
    submit does nothing twice. A discarded delivery no longer counts as undeliverable.
    """
    from cardea.service import mailbox
    from cardea.service.groups import _owned

    with kernel.database.engine.begin() as conn:
        principal = proof.resolve(conn)
        _owned(conn, principal, namespace, name)
        policy = Policy(conn)
        policy.principal(principal)
        policy.require(principal, namespace, "groups.manage")
        row = (
            conn.exec_driver_sql(
                "SELECT d.*,m.supervisor_id FROM mailbox_deliveries d JOIN mailbox_messages m "
                "USING(message_id) WHERE d.namespace=? AND d.delivery_id=? AND d.state='dead' "
                "AND m.supervisor_id=?",
                (namespace, delivery_id, principal),
            )
            .mappings()
            .first()
        )
        if row is None:
            raise Fault("dead_mail_not_found", "No such undeliverable mail", 404)
        if conn.exec_driver_sql(
            "SELECT 1 FROM mailbox_dead_actions WHERE delivery_id=?", (delivery_id,)
        ).first():
            raise Fault("dead_mail_settled", "That mail was already retried or discarded", 409)
        at = now()
        retry_id: int | None = None
        if body.action == "retry":
            # A pool delivery is unbound again, so any active member can take it.
            retry_id = int(
                conn.exec_driver_sql(
                    "INSERT INTO mailbox_deliveries(message_id,namespace,recipient_id,pool,"
                    "state,deliveries,updated_at) VALUES (?,?,?,?,'pending',0,?) "
                    "RETURNING delivery_id",
                    (
                        row["message_id"],
                        namespace,
                        None if row["pool"] else row["recipient_id"],
                        row["pool"],
                        at.isoformat(),
                    ),
                ).scalar_one()
            )
            mailbox._history(conn, retry_id, "created", at)
        receipt = "receipt-" + uuid4().hex
        try:
            # The unique key on delivery_id settles a race between two choices: the
            # loser raises here and its fresh delivery rolls back with the transaction.
            conn.exec_driver_sql(
                "INSERT INTO mailbox_dead_actions(receipt_id,delivery_id,action,actor,"
                "retry_delivery_id,at) VALUES (?,?,?,?,?,?)",
                (receipt, delivery_id, body.action, principal, retry_id, at.isoformat()),
            )
        except sa.exc.IntegrityError as exc:
            raise Fault(
                "dead_mail_settled", "That mail was already retried or discarded", 409
            ) from exc
    return {
        "schema_version": "0.2",
        "delivery_id": delivery_id,
        "action": body.action,
        "retry_delivery_id": retry_id,
        "receipt_id": receipt,
        "recorded_at": at.isoformat(),
    }
