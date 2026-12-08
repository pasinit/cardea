"""Command records in the kernel store (ADR-042): storing, flagging and reading them.

A workspace session reports every tool call it makes (`cardea.runtime.commands`). The
attempt's tool endpoint hands each batch here. The records are stored in one transaction
under the attempt's lease, so a batch from an attempt whose lease ended is refused, and the
kernel, not the session, assigns each record's `seq` and receive time. An attempt keeps at
most `MAX_RECORDS_PER_ATTEMPT` records; later ones are dropped and counted.

Host-owner rules (`ServiceConfig.command_rules`) are evaluated here, when a record is
received, and the names of the rules that match become the record's flags. A flag is an
observation: nothing is refused or changed because of it. The rules see the whole input
the worker sent (up to 16 KiB); the kernel stores the first 2 KiB of it. An input the
worker had to cut gets the built-in flag `input_oversized`, so that padding past what the
rules saw shows. Rules run before the write transaction opens: they work on text the agent
controls, and must never hold the store's write lock.
"""

import re
from typing import Any, NamedTuple

import sqlalchemy as sa
from pydantic import ValidationError

from cardea.runtime.commands import (
    MAX_RECORDS_PER_ATTEMPT,
    OVERSIZED_FLAG,
    STORED_INPUT_BYTES,
    CommandBatch,
    CommandRecord,
    capped,
)
from cardea.service.database import Database, borrow
from cardea.service.models import CommandRule, now


class Rule(NamedTuple):
    """A configured rule with its pattern compiled."""

    name: str
    tool: str | None
    pattern: re.Pattern[str]


def compile_rules(rules: list[CommandRule]) -> tuple[Rule, ...]:
    """The rules ready to evaluate; the configuration already checked every pattern."""
    return tuple(Rule(rule.name, rule.tool, re.compile(rule.pattern)) for rule in rules)


def flags_for(rules: tuple[Rule, ...], record: CommandRecord) -> list[str]:
    """Names of the rules that match a record, in configuration order, then `input_oversized`
    if the worker cut the input."""
    flags = [
        rule.name
        for rule in rules
        if (rule.tool is None or rule.tool == record.tool) and rule.pattern.search(record.input)
    ]
    return [*flags, OVERSIZED_FLAG] if record.input_truncated else flags


def store(
    database: Database,
    rules: tuple[Rule, ...],
    task_id: str,
    lease_id: str,
    attempt: int,
    body: bytes,
) -> dict[str, Any]:
    """Store one batch of an attempt's records under its lease.

    Raises `ValueError` for a body that is not a valid batch (its text never repeats the
    body) and the kernel's `StoreError` when the lease is not the task's live one.
    A record whose `call_id` is already stored for the attempt is a repeat and is skipped.
    """
    try:
        batch = CommandBatch.model_validate_json(body)
    except ValidationError:
        raise ValueError("invalid_command_batch") from None
    # Flags from the whole input, text and cut computed before the write lock is taken.
    prepared = []
    for record in batch.records:
        text, cut = capped(record.input, STORED_INPUT_BYTES)
        prepared.append(
            (record, text, cut or record.input_truncated, ",".join(flags_for(rules, record)))
        )
    stored = repeated = dropped = 0
    at = now()
    with database.engine.begin() as conn, borrow(conn) as tx:
        tx.require_lease(task_id, lease_id, at)
        held = int(
            conn.exec_driver_sql(
                "SELECT COUNT(*) FROM run_commands WHERE task_id=? AND attempt=?",
                (task_id, attempt),
            ).scalar_one()
        )
        seq = int(
            conn.exec_driver_sql(
                "SELECT COALESCE(MAX(seq),0) FROM run_commands WHERE task_id=?", (task_id,)
            ).scalar_one()
        )
        for record, text, cut, flags in prepared:
            if held >= MAX_RECORDS_PER_ATTEMPT:
                dropped += 1
                continue
            seq += 1
            added = conn.exec_driver_sql(
                "INSERT INTO run_commands(task_id,attempt,seq,received_at,call_id,tool,input,"
                "input_truncated,failed,exit_code,duration_ms,output_bytes,output_sha256,mcp,"
                "flags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (
                    task_id,
                    attempt,
                    seq,
                    at.isoformat(),
                    record.call_id,
                    record.tool,
                    text,
                    int(cut),
                    int(record.failed),
                    record.exit_code,
                    record.duration_ms,
                    record.output_bytes,
                    record.output_sha256,
                    int(record.mcp),
                    flags,
                ),
            ).rowcount
            if added:
                held += 1
                stored += 1
            else:
                seq -= 1
                repeated += 1
        if dropped:
            conn.exec_driver_sql(
                "INSERT INTO run_command_drops(task_id,attempt,dropped) VALUES (?,?,?) "
                "ON CONFLICT(task_id,attempt) DO UPDATE SET dropped=dropped+excluded.dropped",
                (task_id, attempt, dropped),
            )
    return {"stored": stored, "repeated": repeated, "dropped": dropped}


# Reading, for the run view


def summary(conn: sa.Connection, task_id: str) -> dict[str, int]:
    """How many records a run holds, how many carry flags, and how many were dropped."""
    row = conn.exec_driver_sql(
        "SELECT COUNT(*), COALESCE(SUM(flags <> ''),0) FROM run_commands WHERE task_id=?",
        (task_id,),
    ).one()
    dropped = conn.exec_driver_sql(
        "SELECT COALESCE(SUM(dropped),0) FROM run_command_drops WHERE task_id=?", (task_id,)
    ).scalar_one()
    return {
        "commands_total": int(row[0]),
        "commands_flagged": int(row[1]),
        "commands_dropped": int(dropped),
    }


def listing(conn: sa.Connection, task_id: str, after: int, limit: int) -> list[dict[str, Any]]:
    """Up to `limit` records after sequence `after`, oldest first."""
    rows = conn.exec_driver_sql(
        "SELECT seq,attempt,received_at,call_id,tool,input,input_truncated,failed,exit_code,"
        "duration_ms,output_bytes,output_sha256,mcp,flags FROM run_commands "
        "WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
        (task_id, after, limit),
    ).mappings()
    return [
        {
            "seq": row["seq"],
            "attempt": row["attempt"],
            "received_at": row["received_at"],
            "call_id": row["call_id"],
            "tool": row["tool"],
            "input": row["input"],
            "input_truncated": bool(row["input_truncated"]),
            "failed": bool(row["failed"]),
            "exit_code": row["exit_code"],
            "duration_ms": row["duration_ms"],
            "output_bytes": row["output_bytes"],
            "output_sha256": row["output_sha256"],
            "mcp": bool(row["mcp"]),
            "flags": row["flags"].split(",") if row["flags"] else [],
        }
        for row in rows
    ]
