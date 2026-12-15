"""Tamper-evident audit export and cost per work item.

`export` writes a JSON-lines log of what the kernel recorded: its journal events (receipt
changes among them) and every record change (decisions and transitions), each chained to the
one before by SHA-256, then the cost of each work item and a seal that names the head digest
and the entry count. `verify` re-reads the file and reports the position of the first edit,
gap or reordering.

The export carries identities, times and digests of the payloads, never the payloads, so no
credential or call content can reach it. An optional key adds an HMAC-SHA256 of the seal; a
reader who holds the key (or the head digest from elsewhere) also detects a cut-off tail.

Cost: a run is attributed to the first work item (lowest record event) it acted on; a run
that acted on none is `unattributed`. Each run counts once, so the items and `unattributed`
sum to the total reported spend. A run with an unknown attempt cost counts as unknown.
"""

import hashlib
import hmac
import json
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlalchemy as sa

VERSION = 1
GENESIS = "0" * 64
UNATTRIBUTED = "unattributed"


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _sha(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def link(previous: str, fields: dict[str, Any]) -> str:
    """The digest of an entry: the previous digest and the entry's own fields."""
    return hashlib.sha256(previous.encode() + b"\n" + _canonical(fields)).hexdigest()


def _sources(conn: sa.Connection) -> Iterator[dict[str, Any]]:
    for row in conn.exec_driver_sql(
        "SELECT cursor,event_id,namespace,event_type,producer_id,task_id,correlation_id,"
        "occurred_at,payload FROM events ORDER BY cursor"
    ).mappings():
        yield {
            "source": "journal",
            "id": int(row["cursor"]),
            "event_id": row["event_id"],
            "namespace": row["namespace"],
            "type": row["event_type"],
            "producer": row["producer_id"],
            "task_id": row["task_id"],
            "correlation_id": row["correlation_id"],
            "at": row["occurred_at"],
            "payload_sha256": _sha(row["payload"]),
        }
    for row in conn.exec_driver_sql(
        "SELECT event_id,namespace,collection,record_id,version,kind,actor,task_id,receipt_id,"
        "old_json,new_json,at FROM record_events ORDER BY event_id"
    ).mappings():
        yield {
            "source": "record",
            "id": int(row["event_id"]),
            "namespace": row["namespace"],
            "collection": row["collection"],
            "record_id": row["record_id"],
            "version": int(row["version"]),
            "kind": row["kind"],
            "actor": row["actor"],
            "task_id": row["task_id"],
            "receipt_id": row["receipt_id"],
            "at": row["at"],
            "old_sha256": _sha(row["old_json"]),
            "new_sha256": _sha(row["new_json"]),
        }


def costs(conn: sa.Connection) -> dict[str, Any]:
    """Reported spend per work item, `unattributed` and in total (USD)."""
    owner: dict[str, str] = {}
    for task_id, record_id in conn.exec_driver_sql(
        "SELECT task_id,record_id FROM record_events WHERE task_id IS NOT NULL "
        "AND collection='work' ORDER BY event_id"
    ):
        owner.setdefault(str(task_id), str(record_id))
    runs: dict[str, list[float | None]] = {}
    for task_id, cost in conn.exec_driver_sql(
        "SELECT task_id,cost_usd FROM run_attempt_costs ORDER BY task_id,attempt"
    ):
        runs.setdefault(str(task_id), []).append(None if cost is None else float(cost))
    items: dict[str, dict[str, Any]] = {}
    for task_id, attempts in runs.items():
        entry = items.setdefault(
            owner.get(task_id, UNATTRIBUTED), {"cost_usd": 0.0, "runs": 0, "unknown_runs": 0}
        )
        entry["runs"] += 1
        if any(a is None for a in attempts):
            entry["unknown_runs"] += 1
        entry["cost_usd"] += sum(a for a in attempts if a is not None)
    for entry in items.values():
        entry["cost_usd"] = round(entry["cost_usd"], 6)
    total = round(sum(e["cost_usd"] for e in items.values()), 6)
    return {"items": dict(sorted(items.items())), "total_usd": total}


def seal_mac(key: bytes, head: str, count: int) -> str:
    return hmac.new(key, f"{VERSION}:{count}:{head}".encode(), "sha256").hexdigest()


def export(conn: sa.Connection, *, key: bytes | None = None) -> list[str]:
    """The audit log as JSON lines: entries, a costs entry, then the seal."""
    lines: list[str] = []
    previous = GENESIS
    count = 0

    def add(fields: dict[str, Any]) -> None:
        nonlocal previous, count
        fields = {"seq": count, **fields}
        previous = link(previous, fields)
        lines.append(json.dumps({**fields, "digest": previous}, sort_keys=True))
        count += 1

    for fields in _sources(conn):
        add(fields)
    add({"source": "costs", **costs(conn)})
    seal: dict[str, Any] = {"seal": True, "version": VERSION, "count": count, "head": previous}
    if key is not None:
        seal["hmac"] = seal_mac(key, previous, count)
    lines.append(json.dumps(seal, sort_keys=True))
    return lines


@dataclass(frozen=True)
class Verdict:
    ok: bool
    position: int | None = None
    reason: str = ""
    entries: int = 0
    head: str = GENESIS


def verify(lines: Iterable[str], *, key: bytes | None = None, head: str | None = None) -> Verdict:
    """Check the chain; on failure, `position` is the sequence number where it breaks."""
    previous, count = GENESIS, 0
    seal: dict[str, Any] | None = None
    for text in lines:
        if not text.strip():
            continue
        try:
            row = json.loads(text)
        except ValueError:
            return Verdict(False, count, "unreadable_entry", count, previous)
        if not isinstance(row, dict):
            return Verdict(False, count, "unreadable_entry", count, previous)
        if seal is not None:
            return Verdict(False, count, "entry_after_seal", count, previous)
        if row.get("seal") is True:
            seal = row
            continue
        digest = row.pop("digest", None)
        if row.get("seq") != count:
            return Verdict(False, count, "gap_or_reorder", count, previous)
        if digest != link(previous, row):
            return Verdict(False, count, "digest_mismatch", count, previous)
        previous, count = digest, count + 1
    if seal is None:
        return Verdict(False, count, "missing_seal", count, previous)
    if seal.get("count") != count or seal.get("head") != previous:
        return Verdict(False, count, "seal_mismatch", count, previous)
    if key is not None and not hmac.compare_digest(
        str(seal.get("hmac", "")), seal_mac(key, previous, count)
    ):
        return Verdict(False, count, "bad_signature", count, previous)
    if head is not None and head != previous:
        return Verdict(False, count, "head_mismatch", count, previous)
    return Verdict(True, None, "", count, previous)


def write(data_dir: Path, path: Path, key_file: Path | None = None) -> int:
    """Export the store under `data_dir` to a new private file; returns the entry count."""
    from cardea.service.database import Database, private_file

    key = private_file(key_file) if key_file is not None else None
    database = Database(data_dir)
    try:
        with database.read() as conn:
            lines = export(conn, key=key)
    finally:
        database.close()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write("\n".join(lines) + "\n")
    return len(lines) - 1
