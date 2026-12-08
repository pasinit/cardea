# ruff: noqa: F811 - the `host`, `session` and `vcs` fixtures are shared with test_vcs_ops
"""Claims at the repository gates (ADR-044 decision 7): `vcs.push_branch` compares the paths
of its change, read from the bundle with git, with the repository's live path claims;
`vcs.open_change`, `vcs.comment`, `vcs.review` and `vcs.merge` refuse a branch or pull
request another principal holds. Fixtures and the fake repository host come from
test_vcs_ops."""

import subprocess
from collections.abc import Iterator
from datetime import timedelta
from itertools import count
from pathlib import Path
from typing import Any

import pytest
import test_vcs_ops as vcs_ops
from cardea_vcs_ops import Vcs
from cardea_vcs_ops.fake import FakeGitHub
from pydantic import JsonValue
from test_agent_runs import FakeSession
from test_vcs_ops import (  # noqa: F401 - pytest fixtures
    calls,
    host,
    run_calls,
    session,
    text,
    untouched,
    vcs,
)

from cardea.kernel.models import ResourceRef
from cardea.service import artifact_claims
from cardea.service.database import borrow
from cardea.service.kernel import Kernel
from cardea.service.models import OperationTaskRequest, now
from cardea.service.operation_runtime import OperationRuntime
from cardea.service.operations import OperationContext, OperationRejected, Registry
from cardea.service.records import stamp

pytestmark = pytest.mark.loopback

CLAIM_OPERATIONS = ("claims.acquire", "claims.release", "claims.list")
CLAIM_GRANTS = ("claims:read", "claims:acquire")
BRANCH = "agent/eng/login-retry"
GIT = ["git", "-c", "user.name=agent", "-c", "user.email=agent@example.invalid"]
REQUESTS = count()


@pytest.fixture
def kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: FakeSession, vcs: Vcs
) -> Iterator[Kernel]:
    """test_vcs_ops's kernel, whose group members may also claim."""
    monkeypatch.setattr(vcs_ops, "RUN_GRANTS", (*vcs_ops.RUN_GRANTS, *CLAIM_GRANTS))
    monkeypatch.setattr(vcs_ops, "OPERATIONS", (*vcs_ops.OPERATIONS, *CLAIM_OPERATIONS))
    instance = vcs_ops.build_kernel(
        tmp_path, monkeypatch, session, Registry(vcs_ops.in_process(), vcs.handlers())
    )
    try:
        yield instance
    finally:
        instance.database.close()


def git(*args: str, cwd: Path, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        [*GIT, "-C", str(cwd), *args], input=stdin, capture_output=True, check=True
    )
    return done.stdout.decode().strip()


def make_paths_change(
    kernel: Kernel, tmp_path: Path, files: dict[str, str], message: str = "Change files"
) -> dict[str, Any]:
    """One commit that adds these files, bundled and stored as an object in `eng`."""
    work = tmp_path / f"paths-{next(REQUESTS)}"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    for name, content in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", message, cwd=work)
    head = git("rev-parse", "HEAD", cwd=work)
    bundle = work.parent / f"{work.name}.bundle"
    git("bundle", "create", "-q", str(bundle), "main", cwd=work)
    return store_bundle(kernel, bundle, head)


def store_bundle(kernel: Kernel, bundle: Path, head: str) -> dict[str, Any]:
    with kernel.database.engine.begin() as conn, borrow(conn) as tx:
        stored = tx.put_object(
            ResourceRef(namespace="eng", resource_id=f"change-{bundle.stem}"),
            bundle.read_bytes(),
            expected_version=0,
            producer_id="supervisor",
            at=now(),
        )
    return {"change": stored.model_dump(mode="json"), "head": head}


def as_other(
    kernel: Kernel, operation: str, arguments: dict[str, Any], agent: str = "loner"
) -> tuple[str, Any, str | None]:
    """An operation task by an agent outside the group (it can claim, not push)."""
    request = OperationTaskRequest.model_validate(
        {
            "request_id": f"other-{next(REQUESTS)}",
            "agent_id": agent,
            "namespace": "eng",
            "objective": operation,
            "operation": operation,
            "arguments": arguments,
            "grants": ["objects.read", "objects.write", *CLAIM_GRANTS, "repo:cardea"],
        }
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    state = OperationRuntime(kernel).execute(task_id)
    (receipt,) = calls(kernel, task_id)
    output = receipt.result.get("output") if receipt.result else None
    return state, output, receipt.failure.code if receipt.failure else None


def claim(kernel: Kernel, kind: str, key: Any, agent: str = "loner") -> dict[str, Any]:
    repository = {} if kind == "name" else {"repository": "cardea"}
    state, output, code = as_other(
        kernel, "claims.acquire", {**repository, "kind": kind, "key": key}, agent
    )
    assert state == "succeeded" and output is not None, code
    claimed: dict[str, Any] = output
    return claimed


def acquire_step(key: str, kind: str = "path") -> tuple[str, dict[str, Any]]:
    return "claims-acquire", {"repository": "cardea", "kind": kind, "key": key}


def push_step(change: dict[str, Any], branch: str = BRANCH) -> tuple[str, dict[str, Any]]:
    return "vcs-push_branch", {"repository": "cardea", "branch": branch, **change}


def require_claims(
    host: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias: str = "cardea"
) -> None:
    """The host's repository registry says `claims: required` for one repository."""
    registry = host.registry()
    entry = registry.repositories[alias].model_copy(update={"claims": "required"})
    registry.repositories[alias] = entry
    path = tmp_path / "repositories.json"
    path.write_text(registry.model_dump_json())
    path.chmod(0o600)
    monkeypatch.setenv("CARDEA_REPOSITORIES", str(path))


# Acceptance test 4: a path held by another principal


def test_a_push_touching_a_path_another_principal_holds_is_refused_before_anything_is_sent(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a", "src/app.py": "b"})
    held = claim(kernel, "path", "docs/")
    before = len(host.authorizations)
    _, state, (acquired, pushed) = run_calls(
        kernel, session, [acquire_step("other/", "path"), push_step(change)]
    )
    assert state == "succeeded" and not acquired.is_error, text(acquired)
    assert pushed.is_error and "artifact_claimed" in text(pushed)
    # The refusal names the holder, the key it holds and when its lease ends.
    assert "loner" in text(pushed) and "docs/" in text(pushed) and "until" in text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) is None
    # Nothing was sent: the one request the refusal cost is the read of the default branch.
    assert len(host.authorizations) == before + 1 and host.repositories["acme/cardea"].pulls == []
    # Once its holder gives the path back, the same change is pushed; so is it under the
    # caller's own claim of the path.
    state, _, _ = as_other(
        kernel, "claims.release", {"claim_id": held["claim_id"], "epoch": held["epoch"]}
    )
    assert state == "succeeded"
    _, state, (acquired, pushed) = run_calls(
        kernel, session, [acquire_step("docs/"), push_step(change)]
    )
    assert state == "succeeded" and not pushed.is_error, text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) == change["head"]


def test_the_holder_of_a_path_pushes_the_change_that_touches_it(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a", "src/app.py": "b"})
    _, state, results = run_calls(
        kernel, session, [acquire_step("docs/"), acquire_step("src/app.py"), push_step(change)]
    )
    assert state == "succeeded" and [r.is_error for r in results] == [False] * 3, [
        text(r) for r in results
    ]
    assert host.repositories["acme/cardea"].head(BRANCH) == change["head"]


def test_claims_on_other_paths_names_and_branches_do_not_block_a_push(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    claim(kernel, "path", "docs-old/")  # a sibling, not a prefix of the path's segments
    claim(kernel, "path", "docs/guide.md/x")  # a file holds nothing
    claim(kernel, "name", "docs/")
    claim(kernel, "branch", "agent/eng/other")
    _, state, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert state == "succeeded" and not pushed.is_error, text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) == change["head"]


def test_a_lapsed_claim_holds_nothing(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    held = claim(kernel, "path", "docs/")
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE artifact_claims SET lease_expires_at=? WHERE claim_id=?",
            (stamp(now() - timedelta(seconds=5)), held["claim_id"]),
        )
    _, state, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert state == "succeeded" and not pushed.is_error, text(pushed)


def test_a_push_in_a_repository_with_too_many_claims_fails_closed(
    kernel: Kernel,
    session: FakeSession,
    host: FakeGitHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(artifact_claims, "MAX_GATE_CLAIMS", 1)
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    claim(kernel, "path", "a/")
    claim(kernel, "path", "b/")
    _, state, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert pushed.is_error and "claims_too_many" in text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) is None


def test_a_crafted_merge_that_takes_a_claimed_file_back_is_refused_by_the_push(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    """Review finding: a merge of main and an older commit, whose tree is the older one's,
    lists no path of its own, and reverts the file another principal holds."""
    work = tmp_path / "crafted"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "other.txt").write_text("o\n")
    (work / "style.css").write_text("a1\n" + "x\n" * 8 + "b1\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "c1", cwd=work)
    older = git("rev-parse", "HEAD", cwd=work)
    (work / "style.css").write_text("a2\n" + "x\n" * 8 + "b2\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "c2", cwd=work)
    tip = git("rev-parse", "HEAD", cwd=work)
    git("push", "-q", str(host.repositories["acme/cardea"].path), "main", cwd=work)
    tree = git("rev-parse", f"{older}^{{tree}}", cwd=work)
    merge = git("commit-tree", tree, "-p", tip, "-p", older, "-m", "merge", cwd=work)
    git("branch", "crafted", merge, cwd=work)
    bundle = tmp_path / "crafted-merge.bundle"
    git("bundle", "create", "-q", str(bundle), "crafted", f"^{tip}", cwd=work)
    change = store_bundle(kernel, bundle, merge)
    claim(kernel, "path", "style.css")
    _, _, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert pushed.is_error and "artifact_claimed" in text(pushed), text(pushed)
    assert "style.css" in text(pushed) and "loner" in text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) is None
    # Without the claim, the same bundle is pushed as it always was.
    other = make_paths_change(kernel, tmp_path, {"unrelated.txt": "u"})
    _, _, (fine,) = run_calls(kernel, session, [push_step(other, "agent/eng/unrelated")])
    assert not fine.is_error, text(fine)


def test_a_push_without_the_claims_is_refused_never_skipped(vcs: Vcs) -> None:
    """A descriptor installed before claims existed hands the worker none."""
    import asyncio

    context = OperationContext(
        "t", "eng", "r", now(), "k", group="eng", inputs={"/change": b"bundle"}
    )
    arguments: dict[str, JsonValue] = {"repository": "cardea", "branch": BRANCH, "head": "0" * 40}
    with pytest.raises(OperationRejected) as refused:
        asyncio.run(vcs.push_branch(arguments, context))
    assert refused.value.code == "claims_unavailable"


# Acceptance test 5: `claims: required`


def test_a_repository_that_requires_claims_refuses_a_path_outside_the_callers_claims(
    kernel: Kernel,
    session: FakeSession,
    host: FakeGitHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_claims(host, tmp_path, monkeypatch)
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a", "src/app.py": "b"})
    before = len(host.authorizations)
    _, state, results = run_calls(
        kernel,
        session,
        [
            push_step(change),  # nothing claimed yet
            acquire_step("docs/"),
            push_step(change),  # src/app.py is still outside
            acquire_step("src/app.py"),
            push_step(change),
        ],
    )
    unclaimed, _, still, _, pushed = results
    assert unclaimed.is_error and "artifact_unclaimed" in text(unclaimed)
    assert "docs/guide.md" in text(unclaimed)
    assert still.is_error and "artifact_unclaimed" in text(still) and "src/app.py" in text(still)
    assert not pushed.is_error, text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) == change["head"]
    assert len(host.authorizations) > before


def test_a_claim_that_lapsed_covers_the_holders_push_again_only_when_it_re_claims(
    kernel: Kernel,
    session: FakeSession,
    host: FakeGitHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_claims(host, tmp_path, monkeypatch)
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    run_calls(kernel, session, [acquire_step("docs/")])
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE artifact_claims SET lease_expires_at=?", (stamp(now() - timedelta(seconds=5)),)
        )
    _, _, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert pushed.is_error and "artifact_unclaimed" in text(pushed)
    _, _, (again, pushed) = run_calls(kernel, session, [acquire_step("docs/"), push_step(change)])
    assert not again.is_error and not pushed.is_error, text(pushed)
    with kernel.database.read() as conn:
        epochs = [
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT epoch FROM artifact_claims WHERE \"key\"='docs/' ORDER BY rowid"
            )
        ]
    assert epochs == [1, 2]


def test_a_path_held_by_another_wins_over_a_requirement_the_caller_cannot_meet(
    kernel: Kernel,
    session: FakeSession,
    host: FakeGitHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_claims(host, tmp_path, monkeypatch)
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    claim(kernel, "path", "docs/guide.md")
    _, _, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert pushed.is_error and "artifact_claimed" in text(pushed)


def test_the_registry_default_leaves_claims_optional(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    # Claims exist for another path, and the repository does not require them.
    claim(kernel, "path", "elsewhere/")
    _, _, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert not pushed.is_error, text(pushed)


# Acceptance test 6: branches and changes


def test_a_branch_held_by_another_principal_refuses_push_and_open_change(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"README.md": "a"})
    held = claim(kernel, "branch", BRANCH)
    before = len(host.authorizations)
    opening = {"repository": "cardea", "head": BRANCH, "base": "main", "title": "Retry login"}
    _, state, (pushed, opened) = run_calls(
        kernel, session, [push_step(change), ("vcs-open_change", opening)]
    )
    for refused in (pushed, opened):
        assert refused.is_error and "artifact_claimed" in text(refused)
        assert "loner" in text(refused) and BRANCH in text(refused)
    assert host.repositories["acme/cardea"].head(BRANCH) is None
    assert untouched(host, before) and host.repositories["acme/cardea"].pulls == []
    # Given back, the branch is the caller's to push and open.
    as_other(kernel, "claims.release", {"claim_id": held["claim_id"], "epoch": held["epoch"]})
    _, state, (pushed, opened) = run_calls(
        kernel, session, [push_step(change), ("vcs-open_change", opening)]
    )
    assert not pushed.is_error and not opened.is_error, [text(pushed), text(opened)]


def test_a_change_held_by_another_principal_refuses_comment_review_and_merge(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"README.md": "a"})
    opening = {"repository": "cardea", "head": BRANCH, "base": "main", "title": "Retry login"}
    run_calls(kernel, session, [push_step(change), ("vcs-open_change", opening)])
    assert host.repositories["acme/cardea"].pulls[0]["number"] == 1
    held = claim(kernel, "change", 1)
    target = {"repository": "cardea", "number": 1}
    steps = [
        ("vcs-comment", {**target, "body": "Ready.", "client_key": "c1"}),
        (
            "vcs-review",
            {**target, "event": "COMMENT", "body": "Looks fine.", "client_key": "r1"},
        ),
        ("vcs-merge", target),
    ]
    before = len(host.authorizations)
    _, _, results = run_calls(kernel, session, steps)
    for refused in results:
        assert refused.is_error and "artifact_claimed" in text(refused), text(refused)
    assert untouched(host, before) and not host.repositories["acme/cardea"].comments.get(1)
    as_other(kernel, "claims.release", {"claim_id": held["claim_id"], "epoch": held["epoch"]})
    _, _, (commented, *_) = run_calls(kernel, session, steps[:1])
    assert not commented.is_error, text(commented)
    # A claim on another pull request of the repository changes nothing here.
    claim(kernel, "change", 2)
    _, _, (again,) = run_calls(
        kernel, session, [("vcs-comment", {**target, "body": "More.", "client_key": "c2"})]
    )
    assert not again.is_error, text(again)
