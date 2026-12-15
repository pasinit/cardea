"""Derived views for the team dashboard, computed here and never in the browser.

The kernel's overview and its owner-needs view are raw: ids, ISO times, a count per state and
the messages the members wrote. The pages must answer three questions at a glance (is anything
broken or blocked, what needs me, what is moving), so this module turns the raw views into:

* a health level per team (`running`, `idle`, `paused`, `stalled` or `blocked`) with the reason,
* repeated failures grouped into one line with a count and a time span,
* a de-duplicated digest of the members' updates,
* a roster and a work summary with names and titles instead of addresses and record ids,
* the journal in plain words.

Every function is pure. The clock is the overview's own `as_of`, never the host's, so the same
input always gives the same answer. A message is text written by an agent: failure codes and
the tool that failed are read from it with fixed patterns (the kernel keeps no structured feed
of them); nothing here is trusted as markup and the pages put it in as text only.
"""

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

Json = dict[str, Any]

ROLE_WORDS = {
    "pm": "Product manager",
    "tl": "Team lead",
    "dev": "Developer",
    "pe": "Principal engineer",
    "ux": "Designer",
    "verifier": "Verifier",
}
WAIT_WORDS = {
    "dev": "changes requested",
    "ux": "UX review",
    "pe": "PE review",
    "tl": "lead to triage",
    "owner": "question sent",
    "merger": "approved, to merge",
}
FAILURE_WORDS = {
    "approve_refused": "review approval refused",
    "host_refused": "host refused access",
    "budget_exhausted": "daily budget used up",
    "budget_exceeded": "spending limit hit",
    "env_commit_unknown": "test environment cannot find the commit",
    "attempt_timeout": "run timed out",
    "check_failed": "checks failing",
    "merge_behind_base": "branch behind main",
    "push_rejected": "push rejected",
    "transition_refused": "state change refused",
    "limit_exceeded": "limit exceeded",
    "fetch_timeout": "fetch timed out",
    "principal_disabled": "member disabled",
}
STATE_ORDER = ["open", "ready", "in_progress", "in_review", "approved", "done", "cancelled"]
STATE_LABELS = {"in_progress": "In progress", "in_review": "In review"}
EVENT_WORDS = {
    "mailbox.delivered": "Message delivered",
    "mailbox.sent": "Message sent",
    "mailbox.dead": "Message undeliverable",
    "record.transitioned": "Work item moved",
    "record.created": "Work item created",
    "record.updated": "Work item updated",
    "record.claim_expired": "Claim expired",
    "approval.requested": "Approval requested",
}

LOOKBACK = timedelta(hours=72)  # failures older than this are history, not a pattern
RECENT = timedelta(hours=12)  # a repeated failure last seen within this is still going on
BLOCKING_REPEATS = 3  # the same failure reported this often, and still going on, is a block
STUCK = timedelta(hours=2)  # an item held this long without a change is flagged
CLIP = 190  # the kernel clips a message title at 200 characters
MAX_DIGEST = 12
MAX_FLIGHT = 8
MAX_EVENTS = 10
MAX_TITLE = 56
SIMILAR = 0.4  # word overlap above which two messages from one sender are one update

RECORD_ID = re.compile(r"\brec-[0-9a-f]{8,32}\b")
FAILURE_CODE = re.compile(
    r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)*_(?:refused|denied|forbidden|failed|rejected|unknown|"
    r"unavailable|exceeded|exhausted|timeout|expired|missing|mismatch|conflict|unreachable)\b"
)
TOOL_STATUS = re.compile(
    r"\b([a-z][a-z0-9]+\.[a-z][a-z0-9_]{2,})\b.{0,60}?"
    r"\b(?:returned?|returns|got|gets|fails? with)\s+(?:HTTP\s+)?([45]\d\d)\b"
)
WORD = re.compile(r"[a-z]{4,}")
# "TL status: ..." and "UX: ..." only repeat the sender's role, which the page already shows.
PREFIX = re.compile(
    r"^(?:TL|UX|PM|PE|DEV|Team lead|Principal engineer|Designer|Product manager|Developer)"
    r"(?: status)?:\s+",
    re.IGNORECASE,
)


def parse_time(value: object) -> datetime | None:
    """A kernel timestamp as an aware UTC time, or None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def span_text(delta: timedelta) -> str:
    """`45 min`, `18 h`, `3 d`: the coarse length of a time span."""
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 60:
        return f"{max(minutes, 1)} min"
    if minutes < 48 * 60:
        return f"{round(minutes / 60)} h"
    return f"{round(minutes / 1440)} d"


def role_label(pool: str) -> str:
    return ROLE_WORDS.get(pool) or pool.replace("-", " ").replace("_", " ").capitalize()


def failure_words(code: object) -> str:
    """A failure code as plain words (`approve_refused` is "review approval refused")."""
    text = str(code or "")
    return (
        FAILURE_WORDS.get(text) or text.replace("_", " ").replace(".", " ") or "it did not finish"
    )


class Roster:
    """Names for a team's addresses: `Team lead`, `Developer 2`, `You`, never `grp.dev.1`."""

    def __init__(self, view: Json) -> None:
        self.group = str(view.get("group", ""))
        self.people: dict[str, Json] = {}
        for pool in view.get("pools", []):
            members = pool.get("members", [])
            for member in members:
                label = role_label(str(pool["name"]))
                if len(members) > 1:
                    label = f"{label} {int(member.get('ordinal', 0)) + 1}"
                self.people[str(member["principal_id"])] = {"name": label, "role": pool["name"]}

    def who(self, address: object) -> Json:
        """`{id, name, role}` of an address: a member, a pool, the owner, or the system."""
        text = str(address or "")
        if text in self.people:
            return {"id": text, **self.people[text]}
        pool = text.removeprefix(f"{self.group}.")
        if pool != text and "." not in pool:
            return {"id": text, "name": role_label(pool), "role": pool}
        if text in ("runtime", "cardea", "system", "kernel"):
            return {"id": text, "name": "System", "role": None}
        parts = text.rsplit(".", 2)
        if len(parts) == 3 and parts[1] in ROLE_WORDS and parts[2].isdigit():
            return {
                "id": text,
                "name": f"{role_label(parts[1])} {int(parts[2]) + 1}",
                "role": parts[1],
            }
        return {"id": text, "name": text.rsplit(".", 1)[-1] or "Unknown", "role": None}


def titles_of(view: Json, extra: list[Json] | None = None) -> dict[str, str]:
    """Record id to title for every item the overview or the owner's list names."""
    found: dict[str, str] = {}
    for collection in view.get("collections", []):
        for item in collection.get("claimed") or []:
            found[str(item["record_id"])] = str(item.get("title") or "Untitled item")
    for item in extra or []:
        if item.get("title"):
            found.setdefault(str(item["record_id"]), str(item["title"]))
    return found


def short(text: str, limit: int = MAX_TITLE) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tidy(text: object, titles: dict[str, str] | None = None) -> str:
    """A message as one clean paragraph: record ids become the item's title (or a short id),
    and a text the kernel clipped mid-sentence ends at a word with an ellipsis."""
    raw = " ".join(str(text or "").split())
    known = titles or {}

    def swap(found: re.Match[str]) -> str:
        token = found.group(0)
        matches = [t for r, t in known.items() if r.startswith(token)]
        return f"“{short(matches[0], 48)}”" if len(matches) == 1 else token[:12]

    clean = RECORD_ID.sub(swap, raw)
    if len(raw) >= CLIP and clean[-1:] not in (".", "!", "?", ")", '"', "”", "'"):
        cut = clean.rsplit(" ", 1)[0] if " " in clean else clean
        clean = cut.rstrip(",;:- ") + "…"
    return clean


def sentence(text: str) -> str:
    """The text starting with a capital: removing a role prefix leaves a lower-case start."""
    return text[:1].upper() + text[1:]


def failure_key(text: str) -> tuple[str | None, tuple[str, str] | None]:
    """The failure a message reports: its failure code, and the tool and HTTP status it names."""
    code = FAILURE_CODE.search(text)
    tool = TOOL_STATUS.search(text)
    return (code.group(0) if code else None, (tool.group(1), tool.group(2)) if tool else None)


def failures(updates: list[Json], now: datetime, people: Roster) -> list[Json]:
    """Failures the members keep reporting, grouped: one entry per failure with how many
    messages report it, since when, and who. A tool answer (`vcs.read_change` returned 403)
    joins the failure code that another message names for the same answer."""
    alias: dict[tuple[str, str], str] = {}
    found: list[tuple[datetime, Json, str | None, tuple[str, str] | None]] = []
    for update in updates:
        at = parse_time(update.get("created_at"))
        if at is None or now - at > LOOKBACK:
            continue
        code, tool = failure_key(str(update.get("title", "")))
        if code and tool:
            alias[tool] = code
        found.append((at, update, code, tool))
    groups: dict[str, list[tuple[datetime, Json]]] = {}
    for at, update, code, tool in found:
        key = code or (alias.get(tool) if tool else None)
        if key is None and tool:
            key = f"{tool[0]} {tool[1]}"
        if key:
            groups.setdefault(key, []).append((at, update))
    out: list[Json] = []
    for key, seen in groups.items():
        if len(seen) < 2:
            continue
        seen.sort(key=lambda s: s[0])
        first, last = seen[0][0], seen[-1][0]
        senders = list(dict.fromkeys(str(u.get("sender", "")) for _, u in reversed(seen)))
        coded = " " not in key
        out.append(
            {
                "kind": "messages",
                "code": key,
                "summary": failure_words(key)
                if coded
                else f"{key.split()[0]} refused ({key.split()[1]})",
                "count": len(seen),
                "first_at": first.isoformat(),
                "last_at": last.isoformat(),
                "span": span_text(last - first),
                "who": [people.who(s) for s in senders],
                "sample": tidy(seen[-1][1].get("title")),
                "blocking": len(seen) >= BLOCKING_REPEATS and now - last <= RECENT,
            }
        )
    out.sort(key=lambda g: (not g["blocking"], -g["count"], g["code"]))
    return out


def failing_runs(view: Json, now: datetime, people: Roster) -> list[Json]:
    """Members whose last run failed the same way, as one failure (several at once is a block
    once it is half the team, and at least three members)."""
    members = [m for p in view.get("pools", []) for m in p.get("members", [])]
    by_code: dict[str, list[tuple[datetime, str]]] = {}
    for member in members:
        run = member.get("last_run") or {}
        at = parse_time(run.get("finished_at"))
        if run.get("outcome") == "failed" and run.get("failure_code") and at and now - at <= RECENT:
            by_code.setdefault(str(run["failure_code"]), []).append((at, member["principal_id"]))
    out: list[Json] = []
    for code, seen in by_code.items():
        if len(seen) < 2:
            continue
        seen.sort()
        out.append(
            {
                "kind": "runs",
                "code": code,
                "summary": failure_words(code),
                "count": len(seen),
                "first_at": seen[0][0].isoformat(),
                "last_at": seen[-1][0].isoformat(),
                "span": span_text(seen[-1][0] - seen[0][0]),
                "who": [people.who(s) for _, s in seen],
                "sample": "",
                "blocking": len(seen) >= max(3, math.ceil(len(members) / 2)),
            }
        )
    return out


def headline_of(entry: Json) -> str:
    """`Review approval refused ×6 in 42 h`: the one line that names a failure."""
    what = str(entry["summary"])
    what = what[:1].upper() + what[1:]
    if entry["kind"] == "runs":
        return f"{what}: the last runs of {entry['count']} members"
    return f"{what} ×{entry['count']} in {entry['span']}"


def blocked_headline(blockers: list[Json]) -> str:
    """The failures behind a block as one line: the two most reported, then how many more."""
    text = " · ".join(headline_of(b) for b in blockers[:2])
    return f"{text} · {len(blockers) - 2} more" if len(blockers) > 2 else text


def digest(updates: list[Json], people: Roster, titles: dict[str, str]) -> Json:
    """The members' updates, newest first. A repeat of the same update from the same member
    (the same failure, or mostly the same words) folds into one entry with a `count` and the
    first and last time it was sent."""
    dated = sorted(
        updates, key=lambda u: parse_time(u.get("created_at")) or datetime.min.replace(tzinfo=UTC)
    )[::-1]
    groups: list[Json] = []
    for update in dated:
        text = tidy(update.get("title"), titles)
        words = set(WORD.findall(RECORD_ID.sub("", text).lower()))
        sender = str(update.get("sender", ""))
        code, tool = failure_key(str(update.get("title", "")))
        key = code or (f"{tool[0]} {tool[1]}" if tool else None)
        for group in groups:
            union = words | group["_words"]
            same = key is not None and key == group["_key"]
            alike = bool(union) and len(words & group["_words"]) / len(union) >= SIMILAR
            if group["sender"] == sender and (same or alike):
                group["count"] += 1
                group["first_at"] = update.get("created_at")
                break
        else:
            groups.append(
                {
                    "sender": sender,
                    "who": people.who(sender),
                    "text": sentence(PREFIX.sub("", text) or text),
                    "raw": str(update.get("title", "")),
                    "message_id": update.get("message_id"),
                    "count": 1,
                    "first_at": update.get("created_at"),
                    "last_at": update.get("created_at"),
                    "_words": words,
                    "_key": key,
                }
            )
    for group in groups:
        del group["_words"], group["_key"]
    return {"total": len(updates), "groups": groups[:MAX_DIGEST]}


def needs_view(view: Json, needs: Json) -> Json:
    """The owner's list with names and titles: questions, items and undeliverable mail,
    plus what the members' updates add up to (the digest and the repeated failures)."""
    people = Roster(view)
    titles = titles_of(view, needs.get("items", []))
    now = parse_time(view.get("as_of")) or datetime.now(UTC)
    updates = [*needs.get("updates", []), *needs.get("questions", [])]
    questions = [
        {
            **q,
            "who": people.who(q.get("sender")),
            "text": sentence(PREFIX.sub("", tidy(q.get("title"), titles))),
        }
        for q in needs.get("questions", [])
    ]
    dead = [
        {**d, "who": people.who(d.get("recipient")), "text": tidy(d.get("title"), titles)}
        for d in needs.get("dead_mail", [])
    ]
    found = failures(updates, now, people)
    return {
        "questions": questions,
        "dead_mail": dead,
        "digest": digest(needs.get("updates", []), people, titles),
        "failures": found,
        "blockers": [f for f in found if f["blocking"]],
    }


def roster(view: Json, titles: dict[str, str]) -> list[Json]:
    """Every member with what they are doing, as names and titles."""
    people = Roster(view)
    rows: list[Json] = []
    for pool in view.get("pools", []):
        for member in pool.get("members", []):
            held = [c.rsplit("/", 1)[-1] for c in member.get("claims", [])]
            claims = [
                titles[c] for c in held if c in titles
            ]  # a claim without a known title is not named
            last = member.get("last_run") or None
            failed = bool(last and (last.get("outcome") == "failed" or last.get("failure_code")))
            running = bool(member.get("active_task_id"))
            status = "paused" if member.get("disabled") else "working" if running else "idle"
            rows.append(
                {
                    **people.who(member["principal_id"]),
                    "pool": pool["name"],
                    "status": status,
                    "working_on": claims[0] if running and claims else None,
                    "claims": claims,
                    "claim_count": len(held),
                    "last_run": None
                    if last is None
                    else {
                        "outcome": last.get("outcome"),
                        "failed": failed,
                        "words": failure_words(last.get("failure_code")) if failed else None,
                        "at": last.get("finished_at"),
                        "task_id": last.get("task_id"),
                    },
                }
            )
    return rows


STAT_GROUPS = [
    ("open", "Open", ("open", "ready")),
    ("in_progress", "In progress", ("in_progress",)),
    ("in_review", "In review", ("in_review", "approved")),
    ("done", "Done", ("done",)),
]


def stats(by_state: dict[str, int]) -> tuple[list[Json], list[Json]]:
    """The four numbers every board shows, and the other states (blocked, cancelled…) apart."""
    named = {state for _, _, states in STAT_GROUPS for state in states}
    main = [
        {"key": key, "label": label, "count": sum(by_state.get(s, 0) for s in states)}
        for key, label, states in STAT_GROUPS
    ]
    rest = [
        {"key": s, "label": s.replace("_", " ").capitalize(), "count": n}
        for s, n in sorted(by_state.items())
        if s not in named
    ]
    return main, rest


def work(view: Json, titles: dict[str, str], people: Roster) -> list[Json]:
    """Each collection as counts. A collection without a state machine (every record in the
    `null` state) is a count only; one with states lists what is in flight, longest wait first."""
    now = parse_time(view.get("as_of")) or datetime.now(UTC)
    out: list[Json] = []
    for collection in view.get("collections", []):
        name = str(collection["name"])
        if collection.get("status") != "ok":
            out.append({"name": name, "available": False, "stateful": False, "total": 0})
            continue
        by_state = {k: v for k, v in (collection.get("by_state") or {}).items() if v}
        stateful = bool(set(by_state) - {"null", "None", ""})
        entry: Json = {
            "name": name,
            "available": True,
            "stateful": stateful,
            "total": collection.get("total", 0),
        }
        if stateful:
            entry["stats"], entry["other"] = stats(by_state)
            entry["states"] = []
            entry["summary"] = " · ".join(
                f"{n} {STATE_LABELS.get(k, k.replace('_', ' ')).lower()}"
                for k, n in sorted(
                    by_state.items(),
                    key=lambda kv: STATE_ORDER.index(kv[0]) if kv[0] in STATE_ORDER else 99,
                )
            )
            order = {s: i for i, s in enumerate(STATE_ORDER)}
            for state in sorted(by_state, key=lambda s: (order.get(s, len(order)), s)):
                label = STATE_LABELS.get(state) or state.replace("_", " ").capitalize()
                entry["states"].append({"key": state, "label": label, "count": by_state[state]})
            flight = []
            for item in collection.get("claimed") or []:
                if item.get("state") not in ("in_progress", "in_review"):
                    continue
                since = parse_time(item.get("waiting_since")) or parse_time(item.get("updated_at"))
                changed = parse_time(item.get("updated_at"))
                turn = item.get("waiting_on")
                flight.append(
                    {
                        "record_id": item["record_id"],
                        "collection": name,
                        "title": item.get("title") or "Untitled item",
                        "holder": people.who(item.get("holder")),
                        "state": item["state"],
                        "waiting_on": turn if turn in WAIT_WORDS else None,
                        "waiting_name": ("you" if turn == "owner" else role_label(turn))
                        if turn in WAIT_WORDS
                        else None,
                        "waiting_reason": WAIT_WORDS.get(str(turn)),
                        "since": since.isoformat() if since else None,
                        "changed_at": changed.isoformat() if changed else None,
                        "stuck": bool(changed and now - changed > STUCK),
                    }
                )
            flight.sort(key=lambda i: i["since"] or "9")
            entry["in_flight"] = flight[:MAX_FLIGHT]
            entry["in_flight_more"] = max(0, len(flight) - MAX_FLIGHT)
        out.append(entry)
    return out


def recent(view: Json, titles: dict[str, str], people: Roster) -> list[Json]:
    """The journal's newest events in plain words, without cursors and hex ids."""
    out: list[Json] = []
    for event in (view.get("journal") or {}).get("events", [])[:MAX_EVENTS]:
        kind = str(event.get("type", "")).split(".", 1)[-1]
        what = EVENT_WORDS.get(kind) or kind.replace(".", " ").replace("_", " ").capitalize()
        subject = event.get("subject")
        about = None
        if isinstance(subject, str) and "/" in subject:
            about = titles.get(subject.rsplit("/", 1)[-1]) or "an item"
        elif isinstance(subject, str):
            about = people.who(subject)["name"]
        by = event.get("producer_id")
        out.append(
            {
                "at": event.get("at"),
                "what": what,
                "about": about,
                "by": None if by in (None, "runtime") else people.who(by)["name"],
            }
        )
    return out


def counts(view: Json, needs: Json | None) -> Json:
    """What waits on the owner, as one number per kind."""
    waiting = (view.get("supervisor_mail") or {}).get("unanswered", 0)
    approvals = [
        a for a in (view.get("approvals") or {}).get("items", []) if a.get("state") == "pending"
    ]
    if needs is not None:
        questions = len(needs.get("questions", []))
        items = len(needs.get("items", []))
        dead = len(needs.get("dead_mail", []))
    else:
        questions, items, dead = (
            waiting,
            0,
            sum(a.get("dead", 0) for a in (view.get("mailbox") or {}).get("addresses", [])),
        )
    total = questions + items + dead  # approvals are shown with the team, not on the owner's list
    return {
        "questions": questions,
        "items": items,
        "dead_mail": dead,
        "approvals": len(approvals),
        "total": total,
    }


def spend_today(view: Json) -> Json:
    day = next(
        (
            a
            for a in (view.get("spend") or {}).get("accounts", [])
            if a.get("account") == "group" and str(a.get("window", "")).startswith("day")
        ),
        None,
    )
    if day is None:
        return {"usd": None, "limit": None, "runs": None, "run_limit": None}
    return {
        "usd": day.get("used_usd"),
        "limit": day.get("usd"),
        "runs": day.get("used_runs"),
        "run_limit": day.get("runs"),
    }


def supervisor_updates(view: Json) -> list[Json]:
    """The overview's unanswered messages to the owner as updates (`created_at`, `sender`,
    `title`): the stand-in when the owner's list cannot be read (the oldest unanswered mail
    only, as the overview lists no more)."""
    return [
        {
            "message_id": m.get("message_id"),
            "sender": m.get("from"),
            "title": m.get("preview"),
            "created_at": m.get("sent_at"),
        }
        for m in (view.get("supervisor_mail") or {}).get("items", [])
    ]


def mail_updates(messages: list[Json]) -> list[Json]:
    """The mail view's messages to the owner (`to.role` is `supervisor`) as updates, the text
    clipped as the kernel clips an owner-list title. This is the newest mail, which a paused
    team still serves in full (the overview lists only the oldest unanswered)."""
    found: list[Json] = []
    for message in messages:
        if (message.get("to") or {}).get("role") != "supervisor" or message.get(
            "kind"
        ) != "message":
            continue
        texts = [p["text"] for p in message.get("parts", []) if isinstance(p.get("text"), str)]
        found.append(
            {
                "message_id": message.get("message_id"),
                "sender": (message.get("from") or {}).get("address"),
                "title": (texts[0] if texts else "")[:200],
                "created_at": message.get("sent_at"),
            }
        )
    return found


def _waiting(view: Json) -> list[Json]:
    return [
        a
        for a in (view.get("mailbox") or {}).get("addresses", [])
        if a.get("pending", 0) + a.get("in_flight", 0) > 0
    ]


def stall_why(view: Json, people: Roster, cause: object, detail: object = None) -> str | None:
    """The owner's words for a stall: who has mail waiting, and what to do. Never empty: the
    kernel's `unknown` (or no cause at all) is said as such, with the waiting roles named."""
    names = sorted({str(people.who(a.get("address"))["name"]) for a in _waiting(view)})
    who = ", ".join(names[:3]) + (" and more" if len(names) > 3 else "")
    facts = detail if isinstance(detail, dict) else {}
    if cause == "stopped_claim" and facts.get("holder"):
        return f"{people.who(facts['holder'])['name']} holds a claim but has stopped."
    if cause == "no_trigger" and names:
        return f"No trigger is set for {who}."
    if cause == "run_cap" and names:
        return f"{who} is at its run cap."
    if cause in (None, "unknown", "waiting_trigger") and names:
        if cause == "waiting_trigger":
            return f"Message waiting for {who}; its next trigger will start it."
        return f"Message waiting for {who}; no wake-up is pending."
    if cause in (None, "unknown"):
        return "Cause unknown. Check again in a few minutes."
    return None


def wake_target(view: Json, people: Roster) -> Json | None:
    """The member a Wake button would start: the first with mail waiting, or the first member
    of the pool the mail waits for. Null when the mail's address names nobody."""
    for a in _waiting(view):
        who = people.who(a.get("address"))
        if str(who["id"]) in people.people:
            return {"member": who["id"], "name": who["name"]}
        for pool in view.get("pools", []):
            if f"{people.group}.{pool.get('name')}" == who["id"] and pool.get("members"):
                first = min(pool["members"], key=lambda m: int(m.get("ordinal", 0)))
                name = people.who(first["principal_id"])["name"]
                return {"member": first["principal_id"], "name": name}
    return None


def oldest_waiting(view: Json) -> object:
    """When the oldest message still waiting was sent, as the kernel reports it."""
    times = [a["oldest_at"] for a in _waiting(view) if a.get("oldest_at")]
    return min(times) if times else None


def health(
    view: Json,
    state: str,
    needs: Json | None = None,
    pause: Json | None = None,
) -> Json:
    """One team's health: `level`, a one-line `headline`, the failures behind a block, and the
    numbers the overview shows. `state` is the old four-way state (`dashboard.team_state`).

    `paused` first (the owner did it: the supervisor is disabled, which the overview does not
    say, so `state` carries it), then `blocked` (a failure repeated, or several members failing
    the same way), `stalled` (mail waits and nobody runs), `running`, else `idle`. A paused team
    is paused whatever it reported: what blocked it stays as `was_blocked`, and nothing counts as
    running. What waits on the owner still counts: a pause answers no question and settles no
    undeliverable mail, and the kernel still serves that list; only the owner's actions are
    refused until the team resumes.
    """
    people = Roster(view)
    now = parse_time(view.get("as_of")) or datetime.now(UTC)
    members = [m for p in view.get("pools", []) for m in p.get("members", [])]
    working = sum(1 for m in members if m.get("active_task_id") and not m.get("disabled"))
    # Without the owner's list (a kernel that refuses it to a paused team), the overview's
    # unanswered mail stands in.
    updates = (
        [*needs.get("updates", []), *needs.get("questions", [])]
        if needs is not None
        else supervisor_updates(view)
    )
    found = failures(updates, now, people)
    found += failing_runs(view, now, people)
    blockers = [f for f in found if f["blocking"]]
    by_state: dict[str, int] = {}
    for collection in view.get("collections", []):
        if collection.get("status") == "ok":
            for key, value in (collection.get("by_state") or {}).items():
                by_state[key] = by_state.get(key, 0) + value
    queued = sum(
        a.get("pending", 0) + a.get("in_flight", 0)
        for a in (view.get("mailbox") or {}).get("addresses", [])
    )
    if state == "paused":
        level, working = "paused", 0
    elif blockers:
        level = "blocked"
    elif not working and queued:
        level = "stalled"
    else:
        level = "running" if working else "idle"
    if level == "blocked":
        headline = headline_of(blockers[0])
        if len(blockers) > 1:
            headline += f" · {len(blockers) - 1} more"
    elif level == "paused":
        headline = "Paused"
    elif level == "stalled":
        headline = f"Nothing is running, {queued} message{'s' if queued != 1 else ''} waiting"
    elif level == "running":
        headline = f"{working} of {len(members)} working"
    else:
        headline = "Nobody is working right now"
    finished = [parse_time((m.get("last_run") or {}).get("finished_at")) for m in members]
    last = max((t for t in finished if t), default=None)
    return {
        "level": level,
        "headline": headline,
        "blockers": [] if level == "paused" else blockers,
        "was_blocked": blockers if level == "paused" else [],
        "was_blocked_headline": blocked_headline(blockers)
        if level == "paused" and blockers
        else None,
        "failures": found,
        # The kernel's own cause (never guessed here); null unless the team is stalled.
        "stall_cause": view.get("stall_cause") if level == "stalled" else None,
        "stall_why": stall_why(
            view,
            people,
            (view.get("stall_cause") or {}).get("cause") if view.get("stall_cause") else None,
            (view.get("stall_cause") or {}).get("detail"),
        )
        if level == "stalled"
        else None,
        "wake": wake_target(view, people) if level == "stalled" else None,
        "oldest_wait_at": oldest_waiting(view) if level == "stalled" else None,
        "members": {"total": len(members), "working": working},
        "work": {
            "open": by_state.get("open", 0) + by_state.get("ready", 0),
            "in_progress": by_state.get("in_progress", 0),
            "in_review": by_state.get("in_review", 0) + by_state.get("approved", 0),
            "done": by_state.get("done", 0),
        },
        "needs": counts(view, needs),
        "spend": spend_today(view),
        "last_run_at": last.isoformat() if last else None,
        "pause": pause,
    }


def report(view: Json, state: str, needs: Json | None, pause: Json | None) -> Json:
    """Everything the Teams page derives for one team, to be merged into its entry."""
    people = Roster(view)
    titles = titles_of(view, (needs or {}).get("items", []))
    return {
        "health": health(view, state, needs, pause),
        "roster": roster(view, titles),
        "work": work(view, titles, people),
        "recent": recent(view, titles, people),
    }
