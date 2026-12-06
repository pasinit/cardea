"""The owner's view of the team message board, and the owner's posts (board 5).

Read and written as the group's supervisor, through the same kernel as the agents' board
tools: the same channels, the same size and daily limits and the same content gate. Nothing
here lets another identity write: every call resolves the caller's proof to the group's
supervisor. The author of an owner's post is always `owner`, set here, never named by the
caller. The owner's read marker (`board_owner_marker`) is separate from the members'.

Without a `board_settings` row for the namespace every call is refused with
`board_disabled`: the endpoints exist only while the board is on.
"""

import json
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field

from cardea.service import board, content_gate
from cardea.service.database import Fault
from cardea.service.models import now
from cardea.service.policy import Policy

if TYPE_CHECKING:
    from cardea.service.auth import Proof
    from cardea.service.kernel import Kernel

OWNER = "owner"
PAGE = 30
MAX_QUERY = 200
KEY = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"


class OwnerPost(BaseModel):
    """`POST /v0.2/groups/{name}/board/posts`: a new post by the owner."""

    model_config = ConfigDict(extra="forbid")

    channel: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    title: str = Field(min_length=1, max_length=board.MAX_TITLE)
    body: str = Field(min_length=1, max_length=65536)
    client_key: str = Field(pattern=KEY, description="A repeated key stores one post.")


class OwnerReply(BaseModel):
    """`POST /v0.2/groups/{name}/board/posts/{post_id}/replies`: a reply by the owner."""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=65536)
    client_key: str = Field(pattern=KEY)


class OwnerPin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pinned: bool


def _allow(conn: sa.Connection, proof: "Proof", namespace: str, name: str, *, write: bool) -> None:
    from cardea.service.groups import _owned

    principal = proof.resolve(conn, allow_disabled=not write)
    _owned(conn, principal, namespace, name)
    policy = Policy(conn)
    if write:
        policy.principal(principal)
        policy.require(principal, namespace, "groups.manage")
    else:
        policy.require_paused_read(principal, namespace, "groups.manage")


def _settings(conn: sa.Connection, namespace: str) -> sa.RowMapping:
    row = (
        conn.exec_driver_sql("SELECT * FROM board_settings WHERE namespace=?", (namespace,))
        .mappings()
        .first()
    )
    if row is None:
        raise Fault("board_disabled", "This namespace has no message board", 404)
    return row


def _marker(conn: sa.Connection, namespace: str) -> int:
    found = conn.exec_driver_sql(
        "SELECT last_post_id FROM board_owner_marker WHERE namespace=?", (namespace,)
    ).scalar()
    return int(found or 0)


def _post(row: sa.RowMapping, marker: int, replies: int = 0) -> dict[str, Any]:
    return {
        **board._view(row),
        "new": int(row["post_id"]) > marker and row["author_id"] != OWNER,
        "replies": replies,
    }


def _envelope(name: str, namespace: str) -> dict[str, Any]:
    return {
        "schema_version": "0.2",
        "group": name,
        "namespace": namespace,
        "as_of": now().isoformat(),
    }


def overview(kernel: "Kernel", proof: "Proof", namespace: str, name: str) -> dict[str, Any]:
    """The channels, each with the posts the owner has not read, and the total."""
    with kernel.database.read() as conn:
        _allow(conn, proof, namespace, name, write=False)
        settings = _settings(conn, namespace)
        marker = _marker(conn, namespace)
        counts = {
            str(c): int(n)
            for c, n in conn.exec_driver_sql(
                "SELECT channel,count(*) FROM board_posts WHERE namespace=? AND post_id>? "
                "AND author_id<>? AND archived_at IS NULL GROUP BY channel",
                (namespace, marker, OWNER),
            )
        }
        channels = [
            {"name": c, "new": counts.get(c, 0)} for c in json.loads(settings["channels_json"])
        ]
        return {
            **_envelope(name, namespace),
            "channels": channels,
            "new": sum(c["new"] for c in channels),
            "max_post_bytes": int(settings["max_post_bytes"]),
        }


def posts(
    kernel: "Kernel",
    proof: "Proof",
    namespace: str,
    name: str,
    channel: str,
    before: int | None,
) -> dict[str, Any]:
    """A channel's top-level posts, newest first (pinned ones are flagged), with reply
    counts and whether each is new to the owner."""
    with kernel.database.read() as conn:
        _allow(conn, proof, namespace, name, write=False)
        settings = _settings(conn, namespace)
        if channel not in json.loads(settings["channels_json"]):
            raise Fault("channel_not_found", "No such channel on this board", 404)
        marker = _marker(conn, namespace)
        rows = list(
            conn.exec_driver_sql(
                "SELECT p.*,(SELECT count(*) FROM board_posts r WHERE r.parent_id=p.post_id "
                "AND r.archived_at IS NULL) AS replies FROM board_posts p "
                "WHERE p.namespace=? AND p.channel=? AND p.parent_id IS NULL "
                "AND p.archived_at IS NULL AND p.post_id<? ORDER BY p.post_id DESC LIMIT ?",
                (namespace, channel, before or 2**62, PAGE + 1),
            )
            .mappings()
            .all()
        )
        shown = [_post(r, marker, int(r["replies"])) for r in rows[:PAGE]]
        return {
            **_envelope(name, namespace),
            "channel": channel,
            "posts": shown,
            "next": shown[-1]["post_id"] if len(rows) > PAGE else None,
        }


def thread(
    kernel: "Kernel", proof: "Proof", namespace: str, name: str, post_id: int
) -> dict[str, Any]:
    with kernel.database.read() as conn:
        _allow(conn, proof, namespace, name, write=False)
        _settings(conn, namespace)
        marker = _marker(conn, namespace)
        rows = list(
            conn.exec_driver_sql(
                "SELECT * FROM board_posts WHERE namespace=? AND (post_id=? OR parent_id=?) "
                "ORDER BY post_id LIMIT 200",
                (namespace, post_id, post_id),
            )
            .mappings()
            .all()
        )
        root = next((r for r in rows if r["post_id"] == post_id), None)
        if root is None:
            raise Fault("post_not_found", "No such post", 404)
        replies = [_post(r, marker) for r in rows if r["post_id"] != post_id]
        return {
            **_envelope(name, namespace),
            "post": _post(root, marker, len(replies)),
            "replies": replies,
        }


def search(
    kernel: "Kernel", proof: "Proof", namespace: str, name: str, query: str
) -> dict[str, Any]:
    try:
        match = board._query(query[:MAX_QUERY])
    except Exception:
        raise Fault("invalid_query", "The search has no words", 400) from None
    with kernel.database.read() as conn:
        _allow(conn, proof, namespace, name, write=False)
        _settings(conn, namespace)
        marker = _marker(conn, namespace)
        rows = list(
            conn.exec_driver_sql(
                "SELECT p.* FROM board_fts f JOIN board_posts p ON p.post_id=f.rowid "
                "WHERE p.namespace=? AND board_fts MATCH ? ORDER BY p.post_id DESC LIMIT ?",
                (namespace, match, PAGE),
            )
            .mappings()
            .all()
        )
        return {**_envelope(name, namespace), "posts": [_post(r, marker) for r in rows]}


def _gate(kernel: "Kernel", texts: dict[str, str]) -> None:
    """The host owner's content gate, as for every other post; fails closed."""
    try:
        if kernel.content_gate is None:
            raise Fault("content_gate_unavailable", "The content gate is not configured", 503)
        found = content_gate.Gate.load(kernel.content_gate).check(None, texts)
    except Fault:
        raise
    if found:
        shown = "; ".join(f.describe() for f in found[: content_gate.MAX_FINDINGS_SHOWN])
        raise Fault("content_refused", f"Refused by the content gate: {shown}", 422)


def _write(
    kernel: "Kernel",
    proof: "Proof",
    namespace: str,
    name: str,
    *,
    channel: str | None,
    parent: int | None,
    title: str | None,
    body: str,
    client_key: str,
) -> dict[str, Any]:
    effect = f"owner:{client_key}"
    with kernel.database.read() as conn:
        _allow(conn, proof, namespace, name, write=True)
        settings = _settings(conn, namespace)
        if parent is not None:
            found = conn.exec_driver_sql(
                "SELECT channel,parent_id FROM board_posts WHERE namespace=? AND post_id=?",
                (namespace, parent),
            ).first()
            if found is None or found[1] is not None:
                raise Fault("post_not_found", "No such post", 404)
            channel = str(found[0])
        if channel not in json.loads(settings["channels_json"]):
            raise Fault("channel_not_found", "No such channel on this board", 404)
        limit = int(settings["max_post_bytes"])
    if len(body.encode()) > limit:
        raise Fault("post_too_large", f"A post may be at most {limit} bytes", 422)
    if not body.strip() or (title is not None and not title.strip()):
        raise Fault("invalid_post", "A post needs text", 422)
    texts = {"body": body} | ({"title": title} if title is not None else {})
    _gate(kernel, texts)
    at = now()
    receipt = "owner-" + uuid4().hex
    with kernel.database.engine.begin() as conn:
        _allow(conn, proof, namespace, name, write=True)
        settings = _settings(conn, namespace)
        again = (
            conn.exec_driver_sql(
                "SELECT * FROM board_posts WHERE namespace=? AND effect_key=?",
                (namespace, effect),
            )
            .mappings()
            .first()
        )
        if again is not None:
            return {
                **_envelope(name, namespace),
                "post": _post(again, _marker(conn, namespace)),
                "receipt_id": again["receipt_id"],
            }
        used = conn.exec_driver_sql(
            "SELECT count(*) FROM board_posts WHERE namespace=? AND author_id=? AND created_at>?",
            (namespace, OWNER, (at - board.DAY).isoformat()),
        ).scalar_one()
        if used >= int(settings["max_posts_per_member_per_day"]):
            raise Fault("rate_limited", "The daily post limit of the board is reached", 429)
        post_id = conn.exec_driver_sql(
            "INSERT INTO board_posts(namespace,channel,author_id,body,created_at,title,"
            "parent_id,mentions_json,effect_key,receipt_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (namespace, channel, OWNER, body, at.isoformat(), title, parent, "[]", effect, receipt),
        ).lastrowid
        row = (
            conn.exec_driver_sql("SELECT * FROM board_posts WHERE post_id=?", (post_id,))
            .mappings()
            .one()
        )
        return {
            **_envelope(name, namespace),
            "post": _post(row, _marker(conn, namespace)),
            "receipt_id": receipt,
        }


def create(
    kernel: "Kernel", proof: "Proof", namespace: str, name: str, body: OwnerPost
) -> dict[str, Any]:
    return _write(
        kernel,
        proof,
        namespace,
        name,
        channel=body.channel,
        parent=None,
        title=body.title,
        body=body.body,
        client_key=body.client_key,
    )


def reply(
    kernel: "Kernel", proof: "Proof", namespace: str, name: str, post_id: int, body: OwnerReply
) -> dict[str, Any]:
    return _write(
        kernel,
        proof,
        namespace,
        name,
        channel=None,
        parent=post_id,
        title=None,
        body=body.body,
        client_key=body.client_key,
    )


def pin(
    kernel: "Kernel", proof: "Proof", namespace: str, name: str, post_id: int, body: OwnerPin
) -> dict[str, Any]:
    with kernel.database.engine.begin() as conn:
        _allow(conn, proof, namespace, name, write=True)
        _settings(conn, namespace)
        row = (
            conn.exec_driver_sql(
                "SELECT * FROM board_posts WHERE namespace=? AND post_id=?", (namespace, post_id)
            )
            .mappings()
            .first()
        )
        if row is None:
            raise Fault("post_not_found", "No such post", 404)
        if body.pinned and row["pinned_by"] is None:
            conn.exec_driver_sql(
                "UPDATE board_posts SET pinned_by=?,pinned_at=? WHERE post_id=?",
                (OWNER, now().isoformat(), post_id),
            )
        elif not body.pinned and row["pinned_by"] is not None:
            conn.exec_driver_sql(
                "UPDATE board_posts SET pinned_by=NULL,pinned_at=NULL WHERE post_id=?",
                (post_id,),
            )
        row = (
            conn.exec_driver_sql("SELECT * FROM board_posts WHERE post_id=?", (post_id,))
            .mappings()
            .one()
        )
        return {**_envelope(name, namespace), "post": _post(row, _marker(conn, namespace))}


def mark_read(kernel: "Kernel", proof: "Proof", namespace: str, name: str) -> dict[str, Any]:
    """Everything posted so far counts as read by the owner."""
    with kernel.database.engine.begin() as conn:
        _allow(conn, proof, namespace, name, write=True)
        _settings(conn, namespace)
        last = conn.exec_driver_sql(
            "SELECT coalesce(max(post_id),0) FROM board_posts WHERE namespace=?", (namespace,)
        ).scalar_one()
        conn.exec_driver_sql(
            "INSERT INTO board_owner_marker(namespace,last_post_id,updated_at) VALUES (?,?,?) "
            "ON CONFLICT(namespace) DO UPDATE SET last_post_id=max(last_post_id,"
            "excluded.last_post_id),updated_at=excluded.updated_at",
            (namespace, last, now().isoformat()),
        )
    return {**_envelope(name, namespace), "last_read_post_id": int(last)}
