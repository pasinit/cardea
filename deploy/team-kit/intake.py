"""Work intake from issue trackers: one work item per labelled issue, idempotent by issue id.

A tracker's webhook payload (GitHub, GitLab or Bitbucket) is turned into one neutral `Issue`.
`Intake.handle` creates a work item for an issue that carries the intake label and has not been
seen, and reports the new item back to the tracker once:

* idempotent: the issue's key (`provider:project:id`) is recorded in a state file under a lock
  before anything is created, so a duplicate or concurrent webhook creates nothing more;
* status written back once: the write-back is recorded as done only after it succeeded, and a
  retry of a half-done delivery repeats only the missing step (create is passed the key as its
  idempotency key, so a repeated create is the same item);
* tokens never visible to agents: this module holds no credential. `create` and `write_back` are
  callables owned by the operator side (the kernel's credential-holding operations); the state
  file, the results and the item text hold only issue ids, titles and item ids.

Issue text is data from outside: it is cut to a bound and stripped of control characters, and
it is stored as the item body, never run.
"""

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROVIDERS = ("github", "gitlab", "bitbucket")
MAX_TITLE = 200
MAX_BODY = 8000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class IntakeError(ValueError):
    """The payload is not an issue event of the named provider."""


@dataclass(frozen=True)
class Issue:
    provider: str
    project: str
    number: str
    title: str
    body: str
    labels: tuple[str, ...]
    url: str
    action: str

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.project}:{self.number}"


def _text(value: object, limit: int) -> str:
    return _CONTROL.sub("", value if isinstance(value, str) else "")[:limit]


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _names(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, list) else []
    return tuple(
        _text(i.get("name") or i.get("title"), 100) if isinstance(i, dict) else _text(i, 100)
        for i in items
    )


def _need(value: str, what: str) -> str:
    if not value:
        raise IntakeError(f"payload has no {what}")
    return value


def parse(provider: str, payload: object) -> Issue:
    """The neutral issue of a webhook payload; `IntakeError` when it is not an issue event."""
    body = _dict(payload)
    if provider == "github":
        issue = _dict(body.get("issue"))
        if not issue or "pull_request" in issue:
            raise IntakeError("not an issue event")
        project = _text(_dict(body.get("repository")).get("full_name"), 200)
        return Issue(
            provider,
            _need(project, "repository"),
            _need(str(issue.get("number", "")), "issue number"),
            _text(issue.get("title"), MAX_TITLE),
            _text(issue.get("body"), MAX_BODY),
            _names(issue.get("labels")),
            _text(issue.get("html_url"), 500),
            _text(body.get("action"), 40),
        )
    if provider == "gitlab":
        attrs = _dict(body.get("object_attributes"))
        if body.get("object_kind") != "issue" or not attrs:
            raise IntakeError("not an issue event")
        project = _text(_dict(body.get("project")).get("path_with_namespace"), 200)
        return Issue(
            provider,
            _need(project, "project"),
            _need(str(attrs.get("iid", "")), "issue number"),
            _text(attrs.get("title"), MAX_TITLE),
            _text(attrs.get("description"), MAX_BODY),
            _names(body.get("labels") or attrs.get("labels")),
            _text(attrs.get("url"), 500),
            _text(attrs.get("action"), 40),
        )
    if provider == "bitbucket":
        issue = _dict(body.get("issue"))
        if not issue:
            raise IntakeError("not an issue event")
        project = _text(_dict(body.get("repository")).get("full_name"), 200)
        content = _dict(issue.get("content"))
        links = _dict(_dict(issue.get("links")).get("html"))
        return Issue(
            provider,
            _need(project, "repository"),
            _need(str(issue.get("id", "")), "issue id"),
            _text(issue.get("title"), MAX_TITLE),
            _text(content.get("raw"), MAX_BODY),
            _names(issue.get("labels"))
            or ((_text(issue.get("kind"), 100),) if issue.get("kind") else ()),
            _text(links.get("href"), 500),
            _text(body.get("action") or "issue:created", 40),
        )
    raise IntakeError(f"unknown provider {provider!r}")


class Intake:
    def __init__(
        self,
        state: Path,
        label: str,
        create: Callable[[dict[str, Any], str], str],
        write_back: Callable[[Issue, str], None],
    ) -> None:
        self.state, self.label = state, label
        self._create, self._write_back = create, write_back

    @contextmanager
    def _locked(self) -> Iterator[dict[str, dict[str, Any]]]:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state.with_suffix(".lock"), "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = json.loads(self.state.read_text()) if self.state.exists() else {}
            try:
                yield data
            finally:  # progress made before a failure is kept, so a retry resumes
                fd, tmp = tempfile.mkstemp(dir=self.state.parent)
                with os.fdopen(fd, "w") as out:
                    json.dump(data, out, sort_keys=True)
                os.replace(tmp, self.state)

    def handle(self, provider: str, payload: object) -> dict[str, str]:
        """Process one delivery; the result names what was done and holds no issue text."""
        issue = parse(provider, payload)
        if self.label not in issue.labels:
            return {"status": "ignored", "key": issue.key}
        with self._locked() as seen:
            entry = seen.setdefault(issue.key, {})
            if entry.get("reported"):
                return {"status": "duplicate", "key": issue.key, "item": str(entry["item"])}
            if "item" not in entry:
                entry["item"] = self._create(self._item(issue), issue.key)
            self._write_back(issue, str(entry["item"]))
            entry["reported"] = True
            return {"status": "created", "key": issue.key, "item": str(entry["item"])}

    @staticmethod
    def _item(issue: Issue) -> dict[str, Any]:
        body = f"{issue.body}\n\nSource: {issue.url}" if issue.url else issue.body
        return {
            "title": issue.title or f"Issue {issue.number}",
            "body": body,
            "labels": ["kind:intake", f"source:{issue.provider}"],
        }
