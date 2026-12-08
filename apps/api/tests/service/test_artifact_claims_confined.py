# ruff: noqa: F811 - the `host`, `session`, `github` and `helper` fixtures are shared with
# test_vcs_confined
"""Claims at `vcs.push_branch` in its confined worker (ADR-044 decision 7): the kernel hands
the repository's live path claims to the worker in the job document, and the worker, which
reads the change's bundle itself, refuses what they forbid. The installed descriptors, the
real worker command and the fake host are those of test_vcs_confined."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import test_vcs_ops as vcs_ops
from cardea_vcs_ops import descriptors
from cardea_vcs_ops.fake import FakeGitHub
from test_agent_runs import FakeSession
from test_artifact_claims_vcs import (
    BRANCH,
    CLAIM_GRANTS,
    CLAIM_OPERATIONS,
    acquire_step,
    claim,
    make_paths_change,
    push_step,
)
from test_vcs_confined import LocalVcsHost, github, helper, host, session  # noqa: F401
from test_vcs_ops import run_calls, text

from cardea.service.confined import Workers
from cardea.service.kernel import Kernel
from cardea.service.operations import Registry

pytestmark = pytest.mark.loopback


@pytest.fixture
def kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: FakeSession, helper: LocalVcsHost
) -> Iterator[Kernel]:
    monkeypatch.setattr(vcs_ops, "RUN_GRANTS", (*vcs_ops.RUN_GRANTS, *CLAIM_GRANTS))
    monkeypatch.setattr(vcs_ops, "OPERATIONS", (*vcs_ops.OPERATIONS, *CLAIM_OPERATIONS))
    instance = vcs_ops.build_kernel(
        tmp_path, monkeypatch, session, Registry(descriptors(), {}), Workers(helper)
    )
    try:
        yield instance
    finally:
        instance.database.close()


def test_the_worker_refuses_a_path_another_principal_holds(
    kernel: Kernel, session: FakeSession, host: FakeGitHub, helper: LocalVcsHost, tmp_path: Path
) -> None:
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a", "src/app.py": "b"})
    claim(kernel, "path", "docs/")
    before = len(host.authorizations)
    _, state, (pushed,) = run_calls(kernel, session, [push_step(change)])
    assert pushed.is_error and "artifact_claimed" in text(pushed), text(pushed)
    assert "loner" in text(pushed) and "docs/guide.md" in text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) is None
    # The one request the refusal cost is the read of the default branch.
    assert len(host.authorizations) == before + 1
    # The kernel handed the worker the claims it read when it dispatched the call.
    (worker, document, _) = helper.requests[-1]
    assert worker == "vcs-push-branch"
    sent = json.loads(document)["context"]["claims"]
    assert sent["required"] is False and sent["ours"] == []
    assert [(e["key"], e["holder"], e["epoch"]) for e in sent["theirs"]] == [("docs/", "loner", 1)]


def test_the_worker_enforces_a_repository_that_requires_claims(
    kernel: Kernel,
    session: FakeSession,
    host: FakeGitHub,
    helper: LocalVcsHost,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = Path(helper.env["CARDEA_REPOSITORIES"])
    document = json.loads(registry.read_text())
    document["repositories"]["cardea"]["claims"] = "required"
    registry.write_text(json.dumps(document))
    monkeypatch.setenv("CARDEA_REPOSITORIES", str(registry))
    change = make_paths_change(kernel, tmp_path, {"docs/guide.md": "a"})
    _, state, (unclaimed, claimed, pushed) = run_calls(
        kernel, session, [push_step(change), acquire_step("docs/"), push_step(change)]
    )
    assert unclaimed.is_error and "artifact_unclaimed" in text(unclaimed), text(unclaimed)
    assert not claimed.is_error and not pushed.is_error, text(pushed)
    assert host.repositories["acme/cardea"].head(BRANCH) == change["head"]
    first = json.loads(helper.requests[0][1])["context"]["claims"]
    assert first["required"] is True and first["ours"] == [] and first["theirs"] == []
    last = json.loads(helper.requests[-1][1])["context"]["claims"]
    assert [e["key"] for e in last["ours"]] == ["docs/"]
