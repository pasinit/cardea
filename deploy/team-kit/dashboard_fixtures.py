"""Synthetic team-dashboard fixtures: realistic, demanding team states with no real data.

    python3 -I deploy/team-kit/dashboard_fixtures.py [--seed N] [--out DIR] [--check]

Writes one `dashboard.fixture.gen-<scenario>.json` per scenario next to this file (`make
dashboard-fixtures`). Each file is a group overview exactly as `GET /v0.2/groups/{name}/
overview` returns it, plus one `fixture` key with what the dashboard reads through other
routes, in the shapes those routes return: the pause record, the mail view's messages
(`status/mail/text` items), the member pages (grants, memory, runs) and each run's tool calls,
and the replies the supervisor received. `dashboard.FixtureBackend` serves both parts.

Every name, title, message and number here is made up: the repository is public. The same seed
writes the same bytes. All times are relative to one fixed `NOW`, the overview's `as_of`; the
fixture server moves them so that `as_of` is the present, so ages read as they were written.

Scenarios:

* `busy`: seven members (pm, tl, three devs, pe, ux), four running; ~45 work items in every
  state, long, clipped, unbroken and non-Latin titles and one without a title; turns waiting on
  every role including the owner, items held without progress for hours and days; failed and
  cancelled last runs; approvals pending; dead-lettered mail; a dozen unanswered messages to
  the supervisor with long previews; spend near the group's daily limit and over a pool's; a
  long journal; a collection that cannot be read.
* `stalled`: nothing runs, claims held for days, questions to the owner waiting, mail pending.
* `quiet`: a team created minutes ago: no run yet, two open items, nothing waiting.
* `paused`: the owner paused the team; members disabled, runs cancelled, claims still held.
* `blocked`: the team lead and the principal engineer repeat the same refused-approval and
  refused-read failure every couple of hours for most of a day; two items wait on them, a
  collection without states, one question to the owner.
* `halted`: the `blocked` team after the owner paused it with `teamkit pause`: the supervisor is
  disabled (a pause record), runs cancelled, yet members are enabled and the group is active, so
  nothing in the overview says paused. The kernel still serves its owner list (a question, an
  approval and undeliverable mail wait on the owner) and refuses the owner's actions on it.
* `desk`: a trading desk (research, trader, risk, ops pools) for the multi-team tabs.
"""

# ruff: noqa: E501  (the scenario tables below keep one made-up item or message per line)

import argparse
import json
import random
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
SEED = 20261201
PATTERN = "dashboard.fixture.gen-{}.json"
SUPERVISOR = "owner"
PREVIEW_CHARS = 240  # group_overview.PREVIEW_CHARS
TITLE_CHARS = 200  # a record's title as the overview clips it
MAX_CLAIMS = 8  # group_overview.MAX_CLAIMS_PER_MEMBER
MAX_CLAIMED = 20  # group_overview.MAX_CLAIMED_PER_COLLECTION
MAX_SUPERVISOR_MAIL = 10
EVENTS = 20  # the overview's default journal page
LIMIT_BYTES = 1048576

Json = dict[str, Any]


def stamp(minutes_ago: float) -> str:
    """NOW minus `minutes_ago`, as the kernel writes a time (UTC, whole seconds)."""
    return (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


class Team:
    """One synthetic team: members, work, mail and runs, drawn from one seeded generator."""

    def __init__(self, scenario: str, seed: int, group: str, namespace: str) -> None:
        self.rng = random.Random(f"{seed}:{scenario}")
        self.group, self.namespace = group, namespace
        self.pools: list[tuple[str, int]] = []
        self.members: list[Json] = []  # spec: id, pool, ordinal, running, last, disabled
        self.items: list[Json] = []
        self.mail: list[Json] = []
        self.runs: dict[str, list[Json]] = {}
        self.calls: dict[str, list[Json]] = {}
        self.call_runs = 2

    # Identifiers in the kernel's shapes.

    def uuid(self) -> str:
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

    def record_id(self) -> str:
        return f"rec-{self.rng.getrandbits(128):032x}"

    def member(self, key: str) -> str:
        """`dev.1` as a principal id, `web-team.dev.1`."""
        return f"{self.group}.{key}"

    # Members and their runs.

    def add_pool(self, pool: str, specs: list[Json]) -> None:
        self.pools.append((pool, len(specs)))
        for ordinal, spec in enumerate(specs):
            self.members.append({"pool": pool, "ordinal": ordinal, **spec})

    def make_runs(self, spec: Json, count: int, tools: list[str]) -> list[Json]:
        """Newest first: the active run (if any), then finished runs back in time. The newest
        finished run has the outcome the member's spec names."""
        principal = self.member(f"{spec['pool']}.{spec['ordinal']}")
        runs: list[Json] = []
        cursor = float(spec.get("idle_minutes", self.rng.randint(5, 60)))
        if spec.get("running"):
            started = float(spec.get("running_minutes", self.rng.randint(2, 35)))
            runs.append(self.run(principal, spec["pool"], started, 0, None, None, reserved=True))
            cursor = started + self.rng.randint(2, 20)
        for index in range(count):
            outcome, code = ("succeeded", None)
            if index == 0 and spec.get("last"):
                outcome, code = spec["last"]
            elif self.rng.random() < 0.12:
                outcome, code = self.rng.choice(
                    [
                        ("failed", "attempt_timeout"),
                        ("failed", "check_failed"),
                        ("cancelled", None),
                    ]
                )
            length = self.rng.randint(3, 42)
            runs.append(self.run(principal, spec["pool"], cursor + length, cursor, outcome, code))
            cursor += length + self.rng.randint(4, 95)
        for run in runs[: self.call_runs]:  # calls for the newest runs: the page opens on those
            self.calls[run["task_id"]] = self.make_calls(run, tools)
        self.runs[principal] = runs
        return runs

    def run(
        self,
        member: str,
        pool: str,
        started: float,
        finished: float,
        outcome: str | None,
        code: str | None,
        reserved: bool = False,
    ) -> Json:
        unknown = outcome == "failed" and self.rng.random() < 0.3
        cost = None if reserved or unknown else round(self.rng.uniform(0.04, 2.9), 2)
        state = "running" if outcome is None else outcome
        return {
            "task_id": self.uuid(),
            "member": member,
            "pool": pool,
            "state": state,
            "outcome": outcome,
            "failure_code": code,
            "created_at": stamp(started),
            "updated_at": stamp(finished),
            "cost_usd": cost,
            "reserved_usd": round(self.rng.uniform(0.5, 3.0), 2) if reserved or unknown else None,
            "reservation": "reserved" if reserved else "unknown" if unknown else "settled",
        }

    def make_calls(self, run: Json, tools: list[str]) -> list[Json]:
        """A run's receipted tool calls, newest first; a failed run ends on a failed call."""
        start = (NOW - datetime.fromisoformat(run["created_at"])).total_seconds() / 60
        end = (NOW - datetime.fromisoformat(run["updated_at"])).total_seconds() / 60
        count = self.rng.randint(3, 16) if run["outcome"] else self.rng.randint(24, 40)
        step = max(0.05, (start - end) / (count + 1))
        calls: list[Json] = []
        for index in range(count):
            at = start - step * (index + 1)
            tool = self.rng.choice(tools)
            failed = (index == count - 1 and run["outcome"] == "failed") or (
                self.rng.random() < 0.06
            )
            last = index == count - 1 and run["outcome"] is None
            calls.append(self.call(tool, at, failed, live=last))
        return calls[::-1]

    def call(self, tool: str, at: float, failed: bool, live: bool = False) -> Json:
        argument, result = CALL_TEXT.get(tool, ('{"query": "status"}', "ok"))
        code, message = (None, None)
        if failed:
            code, message = FAILURES.get(tool, ("operation_failed", "the operation failed"))
        return {
            "operation_id": self.uuid(),
            "tool": tool,
            "state": "running" if live else "failed" if failed else "succeeded",
            "created_at": stamp(at),
            "updated_at": None if live else stamp(max(0.0, at - 0.03)),
            "arguments": argument,
            "result": None if live or failed else result,
            "failure_code": code,
            "failure_message": message,
        }

    # Work items.

    def add_item(
        self,
        title: str | None,
        state: str,
        holder: str | None = None,
        waiting: str | None = None,
        waiting_minutes: float | None = None,
        updated_minutes: float | None = None,
        claimed_minutes: float | None = None,
        collection: str = "work",
    ) -> None:
        claimed = claimed_minutes if claimed_minutes is not None else self.rng.randint(20, 900)
        updated = (
            updated_minutes
            if updated_minutes is not None
            else min(claimed, self.rng.randint(2, 50))
        )
        self.items.append(
            {
                "collection": collection,
                "record_id": self.record_id(),
                "title": None if title is None else title[:TITLE_CHARS],
                "state": state,
                "holder": self.member(holder) if holder else None,
                "waiting_on": waiting,
                "waiting_since": None if waiting_minutes is None else stamp(waiting_minutes),
                "claimed_minutes": claimed,
                "updated_minutes": updated,
            }
        )

    def collection(self, name: str) -> Json:
        mine = [i for i in self.items if i["collection"] == name]
        by_state: dict[str, int] = {}
        for item in mine:
            by_state[item["state"]] = by_state.get(item["state"], 0) + 1
        held = [i for i in mine if i["holder"]]
        claimed = []
        for item in held[:MAX_CLAIMED]:
            claimed_at = item["claimed_minutes"]
            shown = item["state"] in ("in_progress", "in_review")
            claimed.append(
                {
                    "record_id": item["record_id"],
                    "title": item["title"],
                    "state": item["state"],
                    "holder": item["holder"],
                    "claim_epoch": 1 + int(claimed_at) % 4,
                    "claimed_at": stamp(claimed_at),
                    "age_seconds": int(claimed_at * 60),
                    "lease_expires_at": stamp(-self.rng.randint(20, 120)),
                    "updated_at": stamp(item["updated_minutes"]),
                    "waiting_on": item["waiting_on"] if shown else None,
                    "waiting_since": item["waiting_since"] if shown else None,
                }
            )
        return {
            "name": name,
            "status": "ok",
            "by_state": by_state,
            "total": len(mine),
            "claimed": claimed,
            "truncated": len(held) - len(claimed),
        }

    def claims_of(self, principal: str) -> list[str]:
        return [
            f"{i['collection']}/{i['record_id']}" for i in self.items if i["holder"] == principal
        ]

    # Mail.

    def role(self, address: str) -> str | None:
        if address == SUPERVISOR:
            return "supervisor"
        for spec in self.members:
            if address == self.member(f"{spec['pool']}.{spec['ordinal']}"):
                return str(spec["pool"])
        prefix = f"{self.group}."
        return address[len(prefix) :] if address.startswith(prefix) else None

    def send(
        self,
        sender: str,
        to: str,
        text: str,
        minutes: float,
        item: Json | None = None,
        delivery: str = "consumed",
        kind: str = "message",
        data: Json | None = None,
    ) -> Json:
        """One message as the mail view shows it. `sender`/`to` are member keys (`dev.0`),
        a pool (`dev`), or `owner`."""

        def address(who: str) -> tuple[str, str]:
            if who == SUPERVISOR:
                return SUPERVISOR, "instance"
            if who == "kernel":
                return "cardea", "instance"
            full = self.member(who)
            return full, ("instance" if "." in who else "pool")

        source, _ = address(sender)
        target, to_kind = address(to)
        parts: list[Json] = [{"text": text}]
        if data is not None:
            parts.append({"data": data})
        message = {
            "message_id": self.uuid(),
            "kind": kind,
            "from": {"address": source, "role": self.role(source)},
            "to": {"address": target, "role": self.role(target), "kind": to_kind},
            "item": None
            if item is None
            else {"collection": item["collection"], "record_id": item["record_id"]},
            "about_message_id": None,
            "sent_at": stamp(minutes),
            "parts": parts,
            "deliveries": {delivery: 1},
        }
        self.mail.append(message)
        return message

    # The overview and its extras.

    def overview(
        self,
        state: str,
        generation: int,
        cursor: int,
        collections: list[Json],
        addresses: list[Json],
        approvals: list[Json],
        accounts: list[Json],
        expectations: list[Json],
        events: list[Json],
        events_total: int,
        answered: set[str] | None = None,
        stall_cause: Json | None = None,
    ) -> Json:
        pools = []
        for pool, replicas in self.pools:
            listed = []
            for spec in [m for m in self.members if m["pool"] == pool]:
                principal = self.member(f"{pool}.{spec['ordinal']}")
                runs = self.runs.get(principal, [])
                active = next((r for r in runs if r["outcome"] is None), None)
                last = next((r for r in runs if r["outcome"] is not None), None)
                claims = self.claims_of(principal)
                listed.append(
                    {
                        "principal_id": principal,
                        "pool": pool,
                        "ordinal": spec["ordinal"],
                        "state": "active",
                        "disabled": bool(spec.get("disabled")),
                        "active_task_id": active["task_id"] if active else None,
                        "last_run": None
                        if last is None
                        else {
                            "task_id": last["task_id"],
                            "outcome": last["outcome"],
                            "failure_code": last["failure_code"],
                            "finished_at": last["updated_at"],
                        },
                        "claims": claims[:MAX_CLAIMS],
                        "claims_truncated": max(0, len(claims) - MAX_CLAIMS),
                    }
                )
            pools.append({"name": pool, "replicas": replicas, "members": listed})
        self.mail.sort(key=lambda m: (m["sent_at"], m["message_id"]), reverse=True)
        asked = [
            m
            for m in self.mail
            if m["to"]["address"] == SUPERVISOR
            and m["kind"] == "message"
            and m["message_id"] not in (answered or set())
        ][::-1]
        return {
            "schema_version": "0.2",
            "group": self.group,
            "namespace": self.namespace,
            "state": state,
            "generation": generation,
            "observed_generation": generation,
            "as_of": stamp(0),
            "cursor": cursor,
            "pools": pools,
            "collections": collections,
            "mailbox": {"addresses": addresses, "truncated": 0},
            "stall_cause": stall_cause,
            "supervisor_mail": {
                "unanswered": len(asked),
                "oldest_at": asked[0]["sent_at"] if asked else None,
                "items": [
                    {
                        "message_id": m["message_id"],
                        "from": m["from"]["address"],
                        "sent_at": m["sent_at"],
                        "preview": m["parts"][0]["text"][:PREVIEW_CHARS],
                    }
                    for m in asked[:MAX_SUPERVISOR_MAIL]
                ],
            },
            "approvals": {"items": approvals, "truncated": 0},
            "spend": {
                "accounts": accounts,
                "expectations": expectations,
                "expectations_truncated": 0,
            },
            "journal": {
                "events": events,
                "truncated": max(0, events_total - len(events)),
            },
        }

    def extras(self, grants: dict[str, list[tuple[str, str]]], pause: Json | None = None) -> Json:
        members = {}
        for spec in self.members:
            principal = self.member(f"{spec['pool']}.{spec['ordinal']}")
            granted = grants.get(spec["pool"], [])
            members[principal] = {
                "permissions": [
                    {
                        "operation": op,
                        "allowed": mode == "allow",
                        "reason": None if mode == "allow" else "not_granted",
                    }
                    for op, mode in granted
                ],
                "permissions_truncated": 0,
                "memory": self.memory(spec),
                "runs": self.runs.get(principal, []),
            }
        replies = [self.reply(m) for m in self.mail if m["to"]["address"] == SUPERVISOR]
        found: Json = {}
        if pause is not None:
            found["pause"] = pause
        found |= {
            "mail": self.mail,
            "members": members,
            "calls": self.calls,
            "replies": replies[:20],
        }
        return found

    def memory(self, spec: Json) -> Json:
        if not self.runs.get(self.member(f"{spec['pool']}.{spec['ordinal']}")):
            return {
                "version": None,
                "archive_bytes": 0,
                "limit_bytes": LIMIT_BYTES,
                "files": [],
            }
        notes = NOTES.get(spec["pool"], NOTES["dev"])
        files: list[Json] = []
        for index, (name, text) in enumerate(notes):
            files.append(
                {
                    "name": name,
                    "bytes": len(text.encode()),
                    "changed_at": stamp(self.rng.randint(30, 4000) + index),
                    "text": text,
                    "truncated": False,
                }
            )
        size = int(spec.get("memory_bytes", self.rng.randint(4000, 220000)))
        if size > 900000:  # nearly full: the newest file is long and clipped
            files[0] |= {"text": files[0]["text"] * 6, "truncated": True}
            files[0]["bytes"] = 64000
        return {
            "version": self.rng.randint(3, 60),
            "archive_bytes": size,
            "limit_bytes": LIMIT_BYTES,
            "files": files,
        }

    def reply(self, message: Json) -> Json:
        """The supervisor's view of a member's message to it (`GET /v0.2/mailbox`)."""
        body = json.dumps(message["parts"], ensure_ascii=False)
        return {
            "message_id": message["message_id"],
            "namespace": self.namespace,
            "kind": message["kind"],
            "sender_id": message["from"]["address"],
            "sender_task_id": None,
            "sender_receipt_id": None,
            "supervisor_id": SUPERVISOR,
            "client_key": None,
            "to": {"instance": SUPERVISOR},
            "record": message["item"],
            "parts": message["parts"],
            "body_bytes": len(body.encode()),
            "max_deliveries": 5,
            "about_message_id": None,
            "created_at": message["sent_at"],
            "deliveries": [],
        }

    def events(self, cursor: int, kinds: list[tuple[str, str]], span: float) -> list[Json]:
        """The newest `EVENTS` journal events, newest first, over the last `span` minutes."""
        members = [self.member(f"{m['pool']}.{m['ordinal']}") for m in self.members]
        items = [i for i in self.items if i["holder"]] or self.items
        found = []
        at = 0.4
        for index in range(EVENTS):
            kind, subject_kind = self.rng.choice(kinds)
            producer = self.rng.choice(members)
            if subject_kind == "record" and items:
                item = self.rng.choice(items)
                subject: str | None = f"{item['collection']}/{item['record_id']}"
            elif subject_kind == "address":
                subject = f"{self.group}.{self.rng.choice(self.pools)[0]}"
            else:
                subject = None
            task = self.runs.get(producer, [])
            found.append(
                {
                    "cursor": cursor - index,
                    "type": kind,
                    "producer_id": producer,
                    "task_id": task[0]["task_id"] if task else None,
                    "subject": subject,
                    "at": stamp(at),
                }
            )
            at += self.rng.uniform(0.2, span / EVENTS)
        return found


def address(group: str, name: str, pending: int, in_flight: int, dead: int, done: int) -> Json:
    return {
        "address": f"{group}.{name}",
        "pending": pending,
        "in_flight": in_flight,
        "dead": dead,
        "consumed": done,
    }


def account(
    name: str, usd: float | None, used: float, runs: int | None, used_runs: int | None
) -> Json:
    return {
        "account": name,
        "usd": usd,
        "window": "day",
        "window_ends_at": (NOW.replace(hour=0, minute=0) + timedelta(days=1)).isoformat(),
        "used_usd": used,
        "runs": runs,
        "used_runs": used_runs,
    }


def expectation(pool: str, days_ago: int, outcome: str, observed: int) -> Json:
    day = (NOW - timedelta(days=days_ago)).date()
    return {
        "pool": pool,
        "window_key": day.isoformat(),
        "outcome": outcome,
        "observed": observed,
        "reported_at": (
            datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
        ).isoformat(),
    }


def approval(
    team: Team,
    member: str,
    operation: str,
    resource: str,
    minutes: float,
    state: str = "pending",
) -> Json:
    runs = team.runs[team.member(member)]
    return {
        "request_id": team.uuid(),
        "task_id": runs[0]["task_id"],
        "operation": operation,
        "resource": resource,
        "state": state,
        "created_at": stamp(minutes),
        "expires_at": stamp(minutes - 24 * 60),
    }


# Text banks. Everything is invented; nothing names a real person, host or customer.

CALL_TEXT = {
    "records.claim": (
        '{"collection": "work", "record_id": "rec-…"}',
        "claimed, epoch 2",
    ),
    "records.transition": ('{"transition": "submit", "waiting_on": "pe"}', "in_review"),
    "vcs.read_file": ('{"path": "src/checkout/payment.py"}', "212 lines"),
    "vcs.write_file": ('{"path": "src/checkout/payment.py", "bytes": 8123}', "written"),
    "vcs.push_branch": ('{"branch": "fix/webhook-retry"}', "pushed 3 commits"),
    "vcs.open_change": (
        '{"title": "Retry the payment webhook", "base": "main"}',
        "change #418",
    ),
    "vcs.review": ('{"change": 412, "verdict": "REQUEST_CHANGES"}', "review posted"),
    "vcs.merge": ('{"change": 409}', "merged as 3f9c2e1"),
    "env.try": ('{"scenario": "check"}', "make check: 1,284 passed in 6 min 12 s"),
    "mailbox.send": ('{"to": {"pool": "web-team.pe"}, "parts": 1}', "sent"),
    "memory.save": ('{"files": ["notes.md"]}', "version 14"),
    "web.fetch": ('{"url": "https://example.com/changelog"}', "200, 18 KB"),
    "market.quote": ('{"symbol": "EXMPL", "venue": "SIM"}', "bid 101.20 / ask 101.24"),
    "orders.preview": (
        '{"symbol": "EXMPL", "side": "buy", "qty": 400}',
        "notional 40,496",
    ),
    "risk.var": ('{"book": "macro", "horizon_days": 1}', "VaR 95%: 18,400"),
}
FAILURES = {
    "env.try": ("check_failed", "make check: 3 failed, 1,281 passed (test_refunds.py)"),
    "vcs.merge": ("merge_behind_base", "the head is behind main by 4 commits"),
    "vcs.push_branch": ("push_rejected", "the remote refused a non-fast-forward push"),
    "records.transition": ("transition_refused", "in_review needs an open change"),
    "web.fetch": ("fetch_timeout", "no response within 30 s"),
    "orders.preview": ("limit_exceeded", "the order is over the desk's per-name limit"),
}
DEV_TOOLS = [
    "vcs.read_file",
    "vcs.read_file",
    "vcs.write_file",
    "vcs.write_file",
    "env.try",
    "records.transition",
    "vcs.push_branch",
    "vcs.open_change",
    "mailbox.send",
    "memory.save",
]
REVIEW_TOOLS = [
    "vcs.read_file",
    "vcs.review",
    "vcs.review",
    "mailbox.send",
    "records.transition",
]
LEAD_TOOLS = [
    "records.claim",
    "records.transition",
    "mailbox.send",
    "vcs.merge",
    "vcs.review",
]
DESK_TOOLS = ["market.quote", "web.fetch", "orders.preview", "risk.var", "mailbox.send"]
NOTES = {
    "dev": [
        (
            "notes.md",
            "# Lessons\n- Run `make check` before pushing; the PE rejects red changes.\n"
            "- The payments tests need the sandbox clock; use the fixture, not sleep().\n"
            "- Ask the UX pool before changing any visible copy.\n",
        ),
        ("open-questions.md", "- Is the refunds API v2 already live in staging?\n"),
    ],
    "pm": [
        (
            "roadmap.md",
            "# This cycle\n1. Checkout reliability (webhook retries, idempotency keys)\n"
            "2. Localisation: ja-JP, ar, de-DE\n3. Accessibility pass on the order summary\n",
        )
    ],
    "tl": [
        (
            "triage.md",
            "Triage rules: bugs with customer impact first; split anything over a day of work;"
            " never assign two devs to the same file in one cycle.\n",
        )
    ],
    "pe": [("review-checklist.md", "- Tests for every new branch\n- No new global state\n")],
    "ux": [
        (
            "style.md",
            "Buttons: sentence case. Errors: say what happened and what to do.\n",
        )
    ],
    "research": [("theses.md", "Each idea needs: thesis, catalyst, falsifier, size, stop.\n")],
    "trader": [
        (
            "execution.md",
            "Work orders over 5% of ADV in slices; never cross at the open.\n",
        )
    ],
    "risk": [("limits.md", "Desk VaR limit 25k; single-name limit 10% of book.\n")],
    "ops": [
        (
            "eod.md",
            "End of day: reconcile fills with the simulator, then post the P&L.\n",
        )
    ],
}
DEV_GRANTS = [
    ("repo:web", "allow"),
    ("records:work", "allow"),
    ("env.try", "allow"),
    ("mail:web-team.tl", "allow"),
    ("mail:web-team.pe", "allow"),
    ("mail:web-team.ux", "allow"),
    ("vcs.merge", "deny"),
    ("groups.manage", "deny"),
]


def grants_for(group: str, pools: list[str]) -> dict[str, list[tuple[str, str]]]:
    def swap(grants: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [
            (op.replace("web-team", group).replace("repo:web", "repo:app"), m) for op, m in grants
        ]

    found = {pool: swap(DEV_GRANTS) for pool in pools}
    if "tl" in found:
        found["tl"] = [(op, "allow" if op == "vcs.merge" else m) for op, m in found["tl"]]
        found["tl"] += [(f"mail:{group}.dev", "allow"), (f"mail:{group}.pm", "allow")]
    if "pm" in found:
        found["pm"] = [
            ("records:work", "allow"),
            (f"mail:{group}.tl", "allow"),
            ("web.fetch", "allow"),
        ]
    return found


TEAM_LINES = [
    "Changes requested: please add a test for the retry ceiling and drop the debug print.",
    "Approved. One nit inline, not blocking.",
    "Picking this up next; ETA end of day.",
    "I pushed the fix; env.try check is green (1,284 passed).",
    "Can you rebase on main? The importer moved.",
    "This needs a UX look before merge: the error copy changed.",
    "Blocked on the provider sandbox, which is down again.",
    "Done, closing.",
    "Holding: waiting for the owner's answer on scope.",
]
LONG_TITLE = (
    "Investigate why the nightly reconciliation job double-counts partially refunded orders "
    "when the refund and the chargeback arrive in the same settlement batch, and add a "
    "regression test that replays last week's batch end to end"
)


# The scenarios. Tables of made-up items and messages, one per line: not reformatted.
# fmt: off

H, D = 60, 24 * 60  # minutes in an hour, a day


def board_post(
    post_id: int,
    channel: str,
    author: str,
    title: str | None,
    body: str,
    minutes_ago: float,
    *,
    parent: int | None = None,
    pinned: bool = False,
    archived: bool = False,
) -> Json:
    """A board post as the kernel's board view gives it."""
    return {
        "post_id": post_id,
        "channel": channel,
        "author": author,
        "title": title,
        "body": body,
        "body_truncated": False,
        "parent_id": parent,
        "mentions": [],
        "created_at": stamp(minutes_ago),
        "pinned_by": author if pinned else None,
        "pinned_at": stamp(minutes_ago) if pinned else None,
        "archived": archived,
    }


def board(posts: list[Json], read: int) -> Json:
    """What the fixture's board holds: channels, posts and the owner's read marker."""
    return {
        "channels": ["general", "releases", "ideas"],
        "max_post_bytes": 2000,
        "read": read,
        "posts": posts,
    }


def busy(seed: int) -> Json:
    team = Team("busy", seed, "web-team", "web")
    team.call_runs = 3
    team.add_pool("pm", [{"last": ("succeeded", None), "idle_minutes": 25}])
    team.add_pool("tl", [{"running": True, "running_minutes": 4}])
    team.add_pool("dev", [
        {"running": True, "running_minutes": 38, "memory_bytes": 985000},
        {"running": True, "running_minutes": 12},
        {"last": ("failed", "budget_exceeded"), "idle_minutes": 47},
    ])
    team.add_pool("pe", [{"last": ("cancelled", "cancelled"), "idle_minutes": 140}])
    team.add_pool("ux", [{"running": True, "running_minutes": 21}])
    for spec in team.members:
        tools = {"dev": DEV_TOOLS, "pe": REVIEW_TOOLS, "ux": REVIEW_TOOLS}.get(spec["pool"], LEAD_TOOLS)
        team.make_runs(spec, team.rng.randint(14, 26), tools)

    add = team.add_item
    # Held: every turn, waits from minutes to days, some without progress for hours or days.
    # title, state, holder, waiting_on, waiting for, last change, claimed (minutes ago)
    add("Retry the payment webhook with exponential backoff and jitter", "in_progress", "dev.0", "dev", 50, 6, 95)
    add("Checkout: 「お支払いへ進む」 button wraps onto three lines on narrow phones", "in_review", "dev.0", "ux", 5 * H + 40, 5 * H + 40, 26 * H)
    add(LONG_TITLE, "in_review", "dev.0", "pe", 2 * D + 3 * H, 2 * D + 3 * H, 3 * D)
    add("Support right-to-left layout for the Arabic locale (العربية) in the order summary", "in_progress", "dev.0", "owner", 3 * D + 2 * H, 3 * D + 2 * H, 4 * D)
    add("Rename FeatureFlagEvaluationContextBuilderFactoryProviderRegistrationService to something a person can read", "in_progress", "dev.0", None, None, 15, 70)
    add("🔥 Hotfix: session cookie dropped after the two-factor step on mobile Safari", "in_review", "dev.0", "merger", 35, 35, 7 * H)
    add("Flaky test: tests/integration/payments/test_refunds_partial_capture_with_multiple_currencies_and_rounding.py::test_eur_jpy", "in_progress", "dev.1", "dev", 9 * H, 3, 9 * H)
    add("Übersetzungen für Datenschutzerklärung und Allgemeine Geschäftsbedingungen aktualisieren", "in_review", "dev.1", "pe", 22 * H, 22 * H, 30 * H)
    add("Avatar picker: family emoji 👩‍👩‍👧‍👦 renders as four separate faces", "in_review", "dev.1", "ux", 70, 70, 4 * H)
    add(None, "in_progress", "dev.1", "tl", 26 * H, 26 * H, 2 * D)
    add("Idempotency keys for the order API (spec v3, see the PE's comments on the second draft)", "in_review", "dev.1", "tl", 3 * H + 10, 3 * H + 10, 11 * H)
    add("Split the 2,400-line checkout controller into steps", "in_progress", "dev.1", "owner", 6 * D + 5 * H, 6 * D + 5 * H, 8 * D)
    add("Accessibility: focus order in the address form skips the postcode field", "in_review", "dev.1", "merger", 5 * H, 5 * H, 20 * H)
    add("Dark mode: order status badges fail contrast (2.9:1)", "in_progress", "dev.1", None, None, 25, 2 * H)
    add("Cache product images at the edge with a 7-day TTL", "in_review", "dev.1", "dev", 40 * H, 40 * H, 3 * D)
    add("Export orders as CSV for accounting (UTF-8 with BOM for spreadsheets)", "in_progress", "dev.2", "pe", 13 * H, 13 * H, 14 * H)
    add("Remove the legacy coupon engine once the new one has run a full week", "blocked", "dev.2", None, None, 5 * D, 5 * D)
    add("Upgrade the web framework to the next major version", "in_progress", "dev.2", "dev", 2 * H, 50, 2 * H)
    add("Rate-limit password reset emails per account and per IP", "in_review", "dev.2", "tl", 18 * H, 18 * H, 19 * H)
    add("Triage: 14 new bug reports from the beta channel", "in_progress", "tl.0", None, None, 4, 30)
    add("Design review: new empty states for search, cart and order history", "in_review", "ux.0", "owner", 28 * H, 28 * H, 2 * D)
    add("Threat model for the saved-cards feature", "blocked", "pe.0", None, None, 3 * D, 4 * D)
    # Not held: the rest of the board.
    for title in (
        "Show delivery estimates on the product page",
        "Gift messages on orders (max 300 characters, emoji allowed)",
        "Search: typo tolerance for product names",
        "Order history pagination on accounts with 1,000+ orders",
        "Wishlist sharing by link",
        "Replace the date picker with the native input on mobile",
        "Recommendation carousel A/B test",
        "Store locator map loads 3 MB of tiles on first paint",
    ):
        add(title, "open")
    for title in ("Apple Pay on the web checkout", "Address autocomplete for the UK and Ireland", "Audit log of admin price changes"):
        add(title, "ready")
    for title in (
        "Newsletter opt-in defaults to off", "Fix VAT rounding on bundles", "Order confirmation email in German",
        "Sticky add-to-basket bar on phones", "Lazy-load reviews below the fold", "Remove jQuery from the account pages",
        "Health check endpoint for the load balancer", "Upgrade the image pipeline to AVIF",
        "Merge duplicate customer accounts by email", "Make the 404 page useful", "Translate size guides (ja-JP)",
        "Postcode validation for Northern Ireland",
    ):
        add(title, "done")
    add("Loyalty points on gift cards", "cancelled")
    add("Migrate the blog to the main site", "cancelled")
    for title in ("Payment provider: webhook signature scheme v2", "Data retention for abandoned baskets", "Support for split shipments"):
        add(title, "open", collection="decisions")
    add("Decide the default currency for the EU storefront", "accepted", collection="decisions")

    item = {i["title"]: i for i in team.items}
    send = team.send
    # Questions to the owner; one early one was answered.
    send("dev.0", SUPERVISOR, "The Arabic layout needs a decision: do we mirror the progress bar and the card icons, or only the text? Mirroring everything is the platform convention but breaks the brand illustrations. I am holding the item until you pick one; I can do either in under a day once you answer. Option A is safer for launch.", 3 * D + 2 * H, item["Support right-to-left layout for the Arabic locale (العربية) in the order summary"])
    send("dev.1", SUPERVISOR, "Splitting the checkout controller touches every payment path. The PE wants it behind a flag for two weeks; product wants it in this release. Which do you prefer? I will not merge anything until you say.", 6 * D + 5 * H, item["Split the 2,400-line checkout controller into steps"])
    send("ux.0", SUPERVISOR, "Empty states are ready for your review: search, cart, order history. Three variants each. Variant B tested best with the support team. Can you pick by Thursday so the devs can start?", 28 * H, item["Design review: new empty states for search, cart and order history"])
    send("tl.0", SUPERVISOR, "Spend: the dev pool went over its daily limit at 11:40. dev.2's run stopped on budget_exceeded. Raise the pool limit to $35 for today, or should I hold dev work until midnight?", 2 * H + 50)
    send("pm.0", SUPERVISOR, "Weekly summary: 12 items done, 9 in review, 3 blocked. The blocker that matters is the saved-cards threat model (PE). Full list in the work board.", 9 * H)
    send("pe.0", SUPERVISOR, "Saved-cards threat model is blocked on a question only you can answer: may we store the last four digits and expiry, or only a token? This decides whether we are in PCI scope for that table.", 3 * D)
    send("dev.2", SUPERVISOR, "Removing the legacy coupon engine: the new one has only run 5 days, not 7. Wait, or remove now?", 5 * D)
    send("tl.0", SUPERVISOR, "Merge approval needed for the session cookie hotfix (Safari two-factor). It is approved by PE and UX; it waits for your approval in Approvals.", 40)
    send("dev.1", SUPERVISOR, "FYI: the flaky refunds test is a real rounding bug for JPY (no minor units). Fixing it properly, not retrying.", 8 * H)
    send("ux.0", SUPERVISOR, "Contrast of the order badges is 2.9:1 in dark mode; I propose the darker palette in the style notes. OK to go ahead?", 2 * H)
    send("pm.0", SUPERVISOR, "Can we drop 'Migrate the blog' from this quarter? Nobody has asked for it since the summer.", 4 * D)
    send("dev.0", SUPERVISOR, "Question on the webhook retries: give up after 6 attempts over 2 hours (provider's advice) or 24 hours (ours)?", 20)
    answered = send("pm.0", SUPERVISOR, "Kickoff notes are in the roadmap memory file.", 9 * D)
    send(SUPERVISOR, "pm", "Thanks, kickoff notes read. Go ahead with the cycle as planned.", 9 * D - 30)
    # Team traffic: pending, leased and consumed, some about an item, some long.
    held = [i for i in team.items if i["holder"]]
    for index in range(54):
        source = team.rng.choice(team.members)
        target = team.rng.choice([p for p, _ in team.pools if p != source["pool"]])
        about = team.rng.choice(held) if team.rng.random() < 0.7 else None
        text = team.rng.choice(TEAM_LINES)
        if index % 9 == 0:
            text += "\n\nDetails:\n" + "\n".join(f"- step {n}: ok" for n in range(1, 8))
        state = "pending" if index < 6 else "leased" if index < 8 else "consumed"
        send(f"{source['pool']}.{source['ordinal']}", target, text, team.rng.uniform(1, 5 * D), about, state)
    send(SUPERVISOR, "dev", "Please prioritise checkout reliability over new features this week.", 2 * D)
    dead = send("dev.2", "pe", "Review please: CSV export (UTF-8 BOM).", 13 * H, item["Export orders as CSV for accounting (UTF-8 with BOM for spreadsheets)"], "dead")
    send("kernel", "dev.2", "Undeliverable after 5 attempts: a message to web-team.pe.", 12 * H, kind="notice", data={"message_id": dead["message_id"], "reason": "max_deliveries"})
    send("tl.0", "pm", "Weekly numbers attached.", 9 * H + 5, data={"done": 12, "in_review": 9, "blocked": 3, "spend_usd": 57.42})

    approvals = [
        approval(team, "tl.0", "vcs.merge", "repo:app#418", 40, "approved"),
        approval(team, "dev.0", "env.deploy", "env:production", 3 * H),
        approval(team, "pe.0", "budget.raise", "pool:dev", 2 * H + 45),
        approval(team, "dev.1", "web.fetch", "https://sandbox.payments.example/v2/refunds", 26 * H),
    ]
    kinds = [
        ("cardea.record.transitioned", "record"), ("cardea.record.transitioned", "record"),
        ("cardea.record.updated", "record"), ("cardea.record.claimed", "record"),
        ("cardea.mailbox.sent", "address"), ("cardea.mailbox.sent", "address"),
        ("cardea.mailbox.delivered", "address"), ("cardea.mailbox.dead", "address"),
        ("cardea.approval.requested", "none"), ("cardea.record.claim_expired", "record"),
    ]
    unreadable = {"name": "incidents", "status": "unavailable", "by_state": {}, "total": 0, "claimed": [], "truncated": 0}
    view = team.overview(
        state="active", generation=17, cursor=48213,
        collections=[team.collection("work"), team.collection("decisions"), unreadable],
        addresses=[
            address("web-team", "dev", 6, 2, 1, 412), address("web-team", "dev.1", 1, 0, 0, 37),
            address("web-team", "pe", 3, 0, 1, 118), address("web-team", "pm", 0, 0, 2, 64),
            address("web-team", "tl", 2, 1, 0, 201), address("web-team", "ux", 1, 0, 0, 77),
        ],
        approvals=approvals,
        accounts=[
            account("group", 60.0, 57.42, 120, 113),  # near the daily limit
            account("pool:dev", 25.0, 27.9, 60, 61),  # over it
            account("pool:pe", 8.0, 2.25, None, None),
            account("pool:ux", None, 3.1, 10, 10),  # runs only, all used
        ],
        expectations=[
            expectation("pm", 1, "met", 3), expectation("tl", 1, "missed", 0), expectation("dev", 1, "met", 41),
            expectation("pm", 2, "met", 2), expectation("tl", 2, "met", 5),
        ],
        events=team.events(48213, kinds, 180), events_total=48213 - 120,
        answered={answered["message_id"]},
    )
    extras = team.extras(grants_for("web-team", ["pm", "tl", "dev", "pe", "ux"]))
    extras["board"] = board(
        [
            board_post(1, "general", "web-team.tl.0", "House rules for the board", "Be brief. Say what you need.", 2880, pinned=True),
            board_post(2, "general", "web-team.pm.0", "Who owns the nightly job?", "Nobody answered in standup.", 1440),
            board_post(3, "general", "web-team.pe.0", None, "I do. Moving it to the pe pool.", 1300, parent=2),
            board_post(4, "general", "web-team.dev.1", "Staging deploy is slow today", "Deploys take about 9 minutes instead of 3. Anyone seen this?", 12),
            board_post(5, "general", "web-team.pe.0", None, "Looks like the cache was cleared. Retrying.", 8, parent=4),
            board_post(6, "general", "web-team.dev.2", None, "Same here.", 5, parent=4),
            board_post(7, "releases", "web-team.tl.0", "Release 0.4 notes", "Settings page redesign shipped.", 90),
            board_post(8, "releases", "web-team.dev.0", "Old release notes", "Archived long ago.", 129600, archived=True),
        ],
        read=3,
    )
    extras["needs"] = [
        {
            "record_id": "rec-31bf0000000000000000000000000001",
            "kind": "mock",
            "needed": "Approve mock v1: member page redesign",
            "title": "member page redesign",
            "mock_version": 1,
            "mock_url": "https://example.com/mocks/member-page-v1.html",
            "waiting_since": stamp(50 * 60),
            "state": "open",
        },
        {
            "record_id": "rec-1a2b0000000000000000000000000002",
            "kind": "question",
            "needed": "Answer a question: which colour for paused items?",
            "title": "which colour for paused items?",
            "mock_version": None,
            "mock_url": None,
            "waiting_since": stamp(3 * 60),
            "state": "in_progress",
        },
    ]
    extras["needs_mail"] = {
        "questions": [
            {
                "message_id": "msg-q1",
                "sender": "web-team.dev.2",
                "title": "Can I spend $12 on one hour of device-lab time to reproduce the Android 12 crash?",
                "created_at": stamp(5 * 60),
            }
        ],
        "updates": [
            {
                "message_id": "msg-u1",
                "sender": "web-team.tl.0",
                "title": "Release 0.4 is merged; the settings page redesign shipped.",
                "created_at": stamp(90),
            },
            {
                "message_id": "msg-u2",
                "sender": "web-team.pe.0",
                "title": "Weekly review done: no open risks.",
                "created_at": stamp(26 * 60),
            },
        ],
        "dead_mail": [
            {
                "delivery_id": 7101,
                "message_id": "msg-d1",
                "recipient": "web-team.dev.1",
                "attempts": 3,
                "title": "Please pick up the push-notification copy item next.",
                "failed_at": stamp(4 * 60),
            }
        ],
    }
    return {**view, "fixture": extras}


def stalled(seed: int) -> Json:
    team = Team("stalled", seed, "api-team", "api")
    team.add_pool("pm", [{"last": ("succeeded", None), "idle_minutes": 7 * H}])
    team.add_pool("tl", [{"last": ("failed", "attempt_timeout"), "idle_minutes": 5 * H}])
    team.add_pool("dev", [{"last": ("failed", "check_failed"), "idle_minutes": 9 * H}, {"last": ("succeeded", None), "idle_minutes": 26 * H}])
    team.add_pool("pe", [{"last": ("cancelled", "cancelled"), "idle_minutes": 2 * D}])
    for spec in team.members:
        team.make_runs(spec, team.rng.randint(5, 12), DEV_TOOLS)
    add = team.add_item
    add("Pagination cursor leaks the internal row id", "in_progress", "dev.0", "owner", 2 * D + 4 * H, 2 * D + 4 * H, 3 * D)
    add("Version the public API under /v2 without breaking /v1 clients", "in_review", "dev.0", "pe", 30 * H, 30 * H, 2 * D)
    add("Bulk import endpoint times out over 10,000 rows", "in_progress", "dev.1", "dev", 26 * H, 26 * H, 27 * H)
    add("OpenAPI examples for every error code", "in_review", "dev.1", "tl", 11 * H, 11 * H, 20 * H)
    add("Deprecation policy wording", "in_progress", "pm.0", "owner", 4 * D, 4 * D, 5 * D)
    for title in ("Webhooks for order status", "Sandbox API keys", "Rate limit headers", "SDK for Go"):
        add(title, "open")
    for title in ("Health endpoint", "Request ids in every log line", "Structured errors"):
        add(title, "done")
    item = {i["title"]: i for i in team.items}
    send = team.send
    send("dev.0", SUPERVISOR, "The cursor fix changes every list response. Can existing clients get a new cursor format, or must we keep the old one readable for 90 days? Holding until you answer.", 2 * D + 4 * H, item["Pagination cursor leaks the internal row id"])
    send("pm.0", SUPERVISOR, "Deprecation policy: 6 or 12 months notice for breaking changes? Draft is in the item; I need your call before publishing.", 4 * D, item["Deprecation policy wording"])
    send("tl.0", SUPERVISOR, "My last run timed out while triaging. Nobody is running now; dev.0 and pm.0 are waiting on you.", 5 * H)
    send("pe.0", SUPERVISOR, "Run cancelled by the host restart; I will pick up the /v2 review when woken.", 2 * D)
    for index in range(9):
        send("tl.0", "dev", f"Reminder {index + 1}: OpenAPI examples review is still open.", 11 * H - index * 30, item["OpenAPI examples for every error code"], "pending" if index < 5 else "consumed")
    send("dev.1", "pe", "Bulk import: please review the streaming approach.", 26 * H, item["Bulk import endpoint times out over 10,000 rows"], "dead")
    kinds = [("cardea.record.transitioned", "record"), ("cardea.mailbox.sent", "address"), ("cardea.mailbox.dead", "address"), ("cardea.record.claim_expired", "record")]
    view = team.overview(
        state="active", generation=6, cursor=9120,
        collections=[team.collection("work")],
        addresses=[address("api-team", "dev", 5, 0, 0, 140), address("api-team", "pe", 0, 0, 2, 51), address("api-team", "tl", 1, 0, 0, 88)],
        approvals=[approval(team, "dev.0", "vcs.push_branch", "repo:api#cursor-v2", 2 * D)],
        accounts=[account("group", 30.0, 4.1, 60, 9), account("pool:dev", 15.0, 3.3, None, None)],
        expectations=[expectation("dev", 1, "missed", 0), expectation("tl", 1, "missed", 1)],
        events=team.events(9120, kinds, 5 * H), events_total=9120 - 300,
        stall_cause={"cause": "waiting_trigger", "detail": {"pools": ["dev", "tl"]}},
    )
    return {**view, "fixture": team.extras(grants_for("api-team", ["pm", "tl", "dev", "pe"]))}


def quiet(seed: int) -> Json:
    team = Team("quiet", seed, "docs-team", "docs")
    team.add_pool("pm", [{}])
    team.add_pool("tl", [{}])
    team.add_pool("dev", [{}])
    team.add_item("Write the getting-started guide", "open")
    team.add_item("Set up the docs site build", "open")
    team.send(SUPERVISOR, "pm", "Welcome. Start with the getting-started guide; the outline is in the item.", 6)
    kinds = [("cardea.record.created", "none"), ("cardea.mailbox.sent", "address")]
    view = team.overview(
        state="active", generation=1, cursor=14,
        collections=[team.collection("work")],
        addresses=[address("docs-team", "pm", 0, 0, 0, 1)],
        approvals=[],
        accounts=[account("group", 10.0, 0.0, 20, 0)],
        expectations=[],
        events=team.events(14, kinds, 10)[:3], events_total=3,
    )
    extras = team.extras(grants_for("docs-team", ["pm", "tl", "dev"]))
    extras["board"] = board([], read=0)
    return {**view, "fixture": extras}


def blocked(seed: int) -> Json:
    return blocked_team("blocked", seed, "billing-team", "billing", halted=False)


def halted(seed: int) -> Json:
    """The `blocked` team after `teamkit pause`: the supervisor disabled, its runs cancelled,
    its members still enabled and the group still active, so the overview does not say paused."""
    return blocked_team("halted", seed, "ledger-team", "ledger", halted=True)


def blocked_team(scenario: str, seed: int, group: str, namespace: str, halted: bool) -> Json:
    team = Team(scenario, seed, group, namespace)
    team.call_runs = 3
    team.add_pool("pm", [{"last": ("succeeded", None), "idle_minutes": 3 * H}])
    team.add_pool("tl", [{"last": ("succeeded", None), "idle_minutes": 35}])
    working = {"last": ("cancelled", "cancelled"), "idle_minutes": 9} if halted else {"running": True, "running_minutes": 9}
    team.add_pool("dev", [working, {"last": ("succeeded", None), "idle_minutes": 42}])
    team.add_pool("pe", [{"last": ("succeeded", None), "idle_minutes": 20}])
    for spec in team.members:
        tools = {"dev": DEV_TOOLS, "pe": REVIEW_TOOLS}.get(spec["pool"], LEAD_TOOLS)
        team.make_runs(spec, team.rng.randint(8, 16), tools)
    add = team.add_item
    add("Reconcile partial refunds in the ledger export", "in_review", "dev.0", "pe", 18 * H, 18 * H, 2 * D)
    add("Invoice PDF: the tax line wraps on A4", "in_review", "dev.1", "tl", 17 * H, 17 * H, 20 * H)
    add("Webhook retries for failed payouts", "in_progress", "dev.0", "dev", 25, 9, 3 * H)
    add("Statement email: localise the footer", "in_review", "dev.1", "pe", 20 * H, 20 * H, 26 * H)
    for title in ("Export statements as CSV", "Late-payment reminder wording", "Currency rounding on bundles", "Payout calendar for holidays"):
        add(title, "open")
    for title in (
        "Invoice numbering per tax year", "Refund reasons in the dashboard", "Payout failure emails", "Ledger snapshot job",
        "Tax ID validation for the EU", "Dunning schedule v2", "Statement PDF fonts", "Customer credit notes", "Proration on plan changes",
    ):
        add(title, "done")
    for index in range(12):
        add(f"Decision {index + 1}: {('ledger granularity', 'rounding mode', 'retention period', 'invoice locale')[index % 4]}", "null", collection="decisions")
    item = {i["title"]: i for i in team.items}
    approve = (
        "TL status: PR #{a} and PR #{b} are green and reviewed LGTM at their current heads, but vcs.review APPROVE is refused on this host "
        "(approve_refused), so I cannot move them to approved. I will retry on my next run."
    )
    review = (
        "Principal engineer: could not review any item this run. vcs.read_change on PR #{a} and PR #{b} returned 403 "
        "(host_refused: the repository token cannot read this repository). No reviews or transitions made."
    )
    updates = []

    def report(sender: str, text: str, minutes: float, about: Json | None = None) -> None:
        message = team.send(sender, SUPERVISOR, text, minutes, about)
        updates.append({"message_id": message["message_id"], "sender": message["from"]["address"], "title": text[:200], "created_at": message["sent_at"]})

    for index in range(9):
        report("tl.0", approve.format(a=212 + index // 5, b=214 + index // 5), 35 + index * 120, item["Reconcile partial refunds in the ledger export"])
    for index in range(5):
        report("pe.0", review.format(a=212, b=214), 20 + index * 185, item["Statement email: localise the footer"])
    report("pm.0", "PM status: both open reviews wait on the principal engineer; nothing new filed, the queue is healthy.", 3 * H + 5)
    report("dev.1", "Invoice PDF is ready for review; the A4 tax line now fits on two lines.", 17 * H + 10, item["Invoice PDF: the tax line wraps on A4"])
    question = team.send("tl.0", SUPERVISOR, "Can you check the repository token's permissions for this team? Approvals and reads of pull requests are refused on this host, and every review waits on it.", 6 * H)
    kinds = [("cardea.record.transitioned", "record"), ("cardea.mailbox.sent", "address"), ("cardea.mailbox.delivered", "address")]
    view = team.overview(
        state="active", generation=3, cursor=7410,
        collections=[team.collection("work"), team.collection("decisions")],
        addresses=[address(group, "dev", 0, 0, 0, 120), address(group, "pe", 0, 0, 0, 64), address(group, "tl", 0, 0, 0, 212)],
        approvals=[],
        accounts=[account("group", 30.0, 12.4, 100, 41), account("pool:pe", 10.0, 6.1, None, None)],
        expectations=[expectation("pe", 1, "missed", 0)],
        events=team.events(7410, kinds, 60), events_total=7410 - 200,
    )
    pause = {"paused_at": stamp(10), "reason": "Reviews cannot proceed until the repository token is fixed."} if halted else None
    extras = team.extras(grants_for(group, ["pm", "tl", "dev", "pe"]), pause)
    extras["needs"] = [
        {
            "record_id": "rec-4d1e0000000000000000000000000003",
            "kind": "mock",
            "needed": "Approve mock v1: statement email redesign",
            "title": "statement email redesign",
            "mock_version": 1,
            "mock_url": "https://example.com/mocks/statement-email-v1.html",
            "waiting_since": stamp(30 * H),
            "state": "open",
        }
    ] if halted else []
    extras["needs_mail"] = {
        "questions": [{"message_id": question["message_id"], "sender": question["from"]["address"], "title": question["parts"][0]["text"][:200], "created_at": question["sent_at"]}],
        "updates": sorted(updates, key=lambda u: u["created_at"], reverse=True),
        "dead_mail": [
            {
                "delivery_id": 7102,
                "message_id": "msg-d2",
                "recipient": f"{group}.dev.1",
                "attempts": 3,
                "title": "Please re-run the statement export once the repository token is fixed.",
                "failed_at": stamp(5 * H),
            }
        ] if halted else [],
    }
    return {**view, "fixture": extras}


def paused(seed: int) -> Json:
    team = Team("paused", seed, "mobile-team", "mobile")
    stopped = {"disabled": True, "last": ("cancelled", "cancelled"), "idle_minutes": 95}
    team.add_pool("pm", [{"disabled": True, "idle_minutes": 6 * H}])
    team.add_pool("tl", [dict(stopped)])
    team.add_pool("dev", [dict(stopped), dict(stopped), {"disabled": True, "last": ("failed", "attempt_timeout"), "idle_minutes": 4 * H}])
    team.add_pool("ux", [{"disabled": True, "idle_minutes": 20 * H}])
    for spec in team.members:
        team.make_runs(spec, team.rng.randint(6, 15), DEV_TOOLS)
    add = team.add_item
    add("Offline mode for the order list", "in_progress", "dev.0", "dev", 3 * H, 2 * H, 9 * H)
    add("Push notification opt-in screen copy", "in_review", "dev.1", "ux", 20 * H, 20 * H, 30 * H)
    add("Crash on Android 12 when rotating the camera view", "in_progress", "dev.2", "owner", 2 * D, 2 * D, 2 * D)
    for title in ("Biometric login", "Widget for order tracking", "Tablet layout"):
        add(title, "open")
    for title in ("App icon refresh", "Deep links from email"):
        add(title, "done")
    item = {i["title"]: i for i in team.items}
    team.send("dev.2", SUPERVISOR, "The Android 12 crash needs a device lab session. OK to spend $12 on one hour?", 2 * D, item["Crash on Android 12 when rotating the camera view"])
    team.send(SUPERVISOR, "tl", "Pausing the team while the release branch is frozen for store review.", 95)
    kinds = [("cardea.record.transitioned", "record"), ("cardea.mailbox.sent", "address")]
    view = team.overview(
        state="active", generation=9, cursor=20511,
        collections=[team.collection("work")],
        addresses=[address("mobile-team", "dev", 2, 0, 0, 230), address("mobile-team", "tl", 1, 0, 0, 90)],
        approvals=[],
        accounts=[account("group", 40.0, 11.6, 80, 22)],
        expectations=[expectation("dev", 1, "met", 14)],
        events=team.events(20511, kinds, 3 * H), events_total=2400,
    )
    pause = {"paused_at": stamp(95), "reason": "Release branch frozen for the app-store review."}
    return {**view, "fixture": team.extras(grants_for("mobile-team", ["pm", "tl", "dev", "ux"]), pause)}


def desk(seed: int) -> Json:
    team = Team("desk", seed, "macro-desk", "desk")
    team.add_pool("research", [{"running": True, "running_minutes": 17}, {"last": ("succeeded", None), "idle_minutes": 50}])
    team.add_pool("trader", [{"running": True, "running_minutes": 3}])
    team.add_pool("risk", [{"last": ("failed", "attempt_timeout"), "idle_minutes": 22}])
    team.add_pool("ops", [{"last": ("succeeded", None), "idle_minutes": 6 * H}])
    for spec in team.members:
        team.make_runs(spec, team.rng.randint(10, 22), DESK_TOOLS)
    add = partial(team.add_item, collection="ideas")
    add("Thesis: regional utilities re-rate as wholesale power prices normalise — size and stop", "in_progress", "research.0", None, None, 9, 4 * H)
    add("Backtest the momentum sleeve with the 2022 drawdown left in", "in_review", "research.1", None, None, 20 * H, 2 * D)
    add("Hedge the yen exposure ahead of the central-bank meeting", "in_progress", "trader.0", "owner", 3 * H, 3 * H, 5 * H)
    add("Risk: VaR limit breach on the 14:00 snapshot (27.1k vs 25k)", "in_progress", "risk.0", "owner", 40, 40, 70)
    add("Simulated fills differ from the venue by 2 bp on illiquid names", "in_progress", "ops.0", None, None, 7 * H, 8 * H)
    for title in ("Pairs idea: two listed rail operators", "Rates: curve steepener sizing", "Commodities: copper inventory signal", "EM FX carry screen"):
        add(title, "open")
    for title in ("Close the short in the simulated retailer basket", "Weekly P&L attribution", "Rebalance to target weights"):
        add(title, "done")
    item = {i["title"]: i for i in team.items}
    team.send("risk.0", SUPERVISOR, "VaR 27.1k against a 25k limit after the 14:00 snapshot. Options: cut the utilities idea by a third, or raise the limit for today. Trades are frozen until you decide.", 40, item["Risk: VaR limit breach on the 14:00 snapshot (27.1k vs 25k)"])
    team.send("trader.0", SUPERVISOR, "Yen hedge ready: 3-month forward for 60% of exposure. Approve the order in Approvals?", 3 * H, item["Hedge the yen exposure ahead of the central-bank meeting"])
    for index in range(16):
        team.send("research.0", "trader", f"Updated levels for idea {index + 1}; see the item.", 4 * H - index * 12, team.rng.choice(team.items))
    kinds = [("cardea.record.transitioned", "record"), ("cardea.record.updated", "record"), ("cardea.mailbox.sent", "address"), ("cardea.approval.requested", "none")]
    view = team.overview(
        state="active", generation=4, cursor=3307,
        collections=[team.collection("ideas")],
        addresses=[address("macro-desk", "trader", 3, 1, 0, 96), address("macro-desk", "risk", 0, 0, 0, 40), address("macro-desk", "research", 1, 0, 0, 77)],
        approvals=[approval(team, "trader.0", "orders.submit", "book:macro", 3 * H), approval(team, "risk.0", "limits.raise", "book:macro/var", 35)],
        accounts=[account("group", 25.0, 21.75, 50, 44), account("pool:research", 12.0, 11.9, None, None)],
        expectations=[expectation("risk", 1, "met", 24), expectation("ops", 1, "met", 1)],
        events=team.events(3307, kinds, 90), events_total=3307 - 40,
    )
    grants = {
        "research": [("web.fetch", "allow"), ("market.quote", "allow"), ("records:ideas", "allow"), ("orders.submit", "deny")],
        "trader": [("orders.preview", "allow"), ("orders.submit", "allow"), ("market.quote", "allow")],
        "risk": [("risk.var", "allow"), ("limits.raise", "deny"), ("mail:macro-desk.trader", "allow")],
        "ops": [("records:ideas", "allow"), ("mail:macro-desk.risk", "allow")],
    }
    return {**view, "fixture": team.extras(grants)}

# fmt: on


SCENARIOS: dict[str, Callable[[int], Json]] = {
    "busy": busy,
    "stalled": stalled,
    "quiet": quiet,
    "paused": paused,
    "blocked": blocked,
    "halted": halted,
    "desk": desk,
}


def render(scenario: str, seed: int = SEED) -> str:
    """One scenario's fixture file, byte for byte."""
    return json.dumps(SCENARIOS[scenario](seed), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--out", type=Path, default=HERE)
    parser.add_argument("--check", action="store_true", help="fail if a written file differs")
    args = parser.parse_args(argv)
    stale = []
    for scenario in SCENARIOS:
        path = args.out / PATTERN.format(scenario)
        text = render(scenario, args.seed)
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != text:
                stale.append(path.name)
        else:
            path.write_text(text, encoding="utf-8")
    if stale:
        print(f"stale, run `make dashboard-fixtures`: {', '.join(stale)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
