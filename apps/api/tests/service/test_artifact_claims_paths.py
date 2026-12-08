"""What the repository gates compare (ADR-044 decision 7), without a kernel: the paths of a
change read from its bundle with git, the comparison with the claims the kernel handed over,
and what reaches a confined worker. The gates themselves are in test_artifact_claims_vcs.py."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cardea_vcs_ops import descriptors
from cardea_vcs_ops.credentials import Credential
from cardea_vcs_ops.git import BundleInvalid, Workspace
from cardea_vcs_ops.ops import check_claims
from pydantic import JsonValue

from cardea.hosts import operation_worker
from cardea.service.confined import job_document
from cardea.service.models import now
from cardea.service.operations import OperationContext, OperationRejected

GIT = ["git", "-c", "user.name=agent", "-c", "user.email=agent@example.invalid"]


def git(*args: str, cwd: Path, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        [*GIT, "-C", str(cwd), *args], input=stdin, capture_output=True, check=True
    )
    return done.stdout.decode().strip()


def committed(work: Path, message: str) -> str:
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", message, cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def paths_of(
    work: Path, host_repo: Path, ref: str, base: str | None = None, default: str = "main"
) -> tuple[str, ...]:
    """What the workspace reports for a bundle of branch `ref`, thin over `base`, against a
    host that already has what `host_repo` holds and whose default branch is `default`."""
    head = git("rev-parse", ref, cwd=work)
    bundle = work.parent / f"{head[:8]}.bundle"
    git("bundle", "create", "-q", str(bundle), ref, *([f"^{base}"] if base else []), cwd=work)
    credential = Credential("token", datetime.now(UTC) + timedelta(minutes=5))
    with Workspace(bundle.read_bytes(), head, str(host_repo), credential) as workspace:
        workspace.prepare()
        return workspace.changed_paths(default)


def at(work: Path, name: str, commit: str) -> str:
    """A branch called `name` at `commit`, so a bundle can name it."""
    git("branch", "-f", name, commit, cwd=work)
    return name


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    """A work repository and the bare repository that stands for the host."""
    work, bare = tmp_path / "work", tmp_path / "host.git"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    return work, bare


def test_changed_paths_list_what_every_new_commit_touches_including_both_sides_of_a_rename(
    repo: tuple[Path, Path],
) -> None:
    work, bare = repo
    (work / "a").mkdir()
    (work / "a/old.txt").write_text("one\ntwo\nthree\nfour\n")
    (work / "keep.txt").write_text("keep\n")
    (work / "gone.txt").write_text("gone\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main", cwd=work)
    git("mv", "a/old.txt", "b-new.txt", cwd=work)
    (work / "keep.txt").write_text("changed\n")
    (work / "gone.txt").unlink()
    (work / "sp ace").mkdir()
    (work / "sp ace/caf\u00e9.txt").write_text("x")
    (work / "line\nbreak.txt").write_text("x")
    committed(work, "second")
    (work / "later.txt").write_text("y")
    committed(work, "third")
    assert paths_of(work, bare, "main", base) == tuple(
        sorted(
            [
                "a/old.txt",
                "b-new.txt",
                "gone.txt",
                "keep.txt",
                "later.txt",
                "line\nbreak.txt",
                "sp ace/caf\u00e9.txt",
            ]
        )
    )


def test_a_path_a_later_commit_reverts_is_still_a_path_the_change_touched(
    repo: tuple[Path, Path],
) -> None:
    work, bare = repo
    (work / "keep.txt").write_text("keep\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main", cwd=work)
    (work / "tmp.txt").write_text("x")
    committed(work, "add")
    (work / "tmp.txt").unlink()
    committed(work, "remove")
    assert paths_of(work, bare, "main", base) == ("tmp.txt",)


def test_bringing_the_base_branch_in_does_not_make_the_bases_paths_the_changes(
    repo: tuple[Path, Path],
) -> None:
    work, bare = repo
    (work / "shared.txt").write_text("shared\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main", cwd=work)
    git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "feature.txt").write_text("feature\n")
    committed(work, "feature work")
    git("checkout", "-q", "main", cwd=work)
    (work / "main-only.txt").write_text("main\n")
    (work / "shared.txt").write_text("shared and moved on\n")
    committed(work, "main moves on")
    git("push", "-q", str(bare), "main", cwd=work)
    git("checkout", "-q", "feature", cwd=work)
    git("merge", "-q", "--no-edit", "main", cwd=work)
    # The host has `main`; the new commits are the feature commit and the merge, which
    # changes nothing of its own.
    assert paths_of(work, bare, "feature", base) == ("feature.txt",)


def test_a_resolved_conflict_is_a_path_the_merge_touched(repo: tuple[Path, Path]) -> None:
    work, bare = repo
    (work / "both.txt").write_text("base\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main", cwd=work)
    git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "both.txt").write_text("feature\n")
    committed(work, "feature edit")
    git("checkout", "-q", "main", cwd=work)
    (work / "both.txt").write_text("main\n")
    committed(work, "main edit")
    git("push", "-q", str(bare), "main", cwd=work)
    git("checkout", "-q", "feature", cwd=work)
    subprocess.run([*GIT, "-C", str(work), "merge", "-q", "main"], capture_output=True)
    (work / "both.txt").write_text("resolved\n")
    (work / "extra.txt").write_text("sneaked into the merge\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "--no-edit", cwd=work)
    assert paths_of(work, bare, "feature", base) == ("both.txt", "extra.txt")


def test_a_path_that_is_not_valid_utf8_refuses_the_change(repo: tuple[Path, Path]) -> None:
    work, bare = repo
    (work / "ok.txt").write_text("ok\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main", cwd=work)
    blob = git("hash-object", "-w", "ok.txt", cwd=work)
    tree = git(
        "mktree", "-z", cwd=work, stdin=f"100644 blob {blob}\tbad\xff.txt\0".encode("latin-1")
    )
    head = git("commit-tree", tree, "-p", base, "-m", "bad name", cwd=work)
    git("update-ref", "refs/heads/main", head, cwd=work)
    with pytest.raises(BundleInvalid, match="not valid UTF-8"):
        paths_of(work, bare, "main", base)


# A merge cannot hide a path (review finding): the net change against the default branch counts

CLAIMED_STYLE: dict[str, JsonValue] = {
    "theirs": [
        {"key": "style.css", "holder": "B", "epoch": 1, "expires_at": "2026-12-08T12:00:00+00:00"}
    ],
    "ours": [],
    "required": False,
}
BODY = "x\n" * 8


def refused(paths: tuple[str, ...]) -> bool:
    try:
        check_claims(CLAIMED_STYLE, paths)
    except OperationRejected as rejected:
        assert rejected.code == "artifact_claimed"
        return True
    return False


@pytest.fixture
def styled(repo: tuple[Path, Path]) -> tuple[Path, Path, dict[str, str]]:
    """The host's main at c2, where B's claimed `style.css` was last changed, with c0 (no
    stylesheet yet) and c1 (its first version) behind it."""
    work, bare = repo
    (work / "other.txt").write_text("o\n")
    c0 = committed(work, "c0 without a stylesheet")
    (work / "style.css").write_text(f"a1\n{BODY}b1\n")
    c1 = committed(work, "c1")
    (work / "style.css").write_text(f"a2\n{BODY}b2\n")
    c2 = committed(work, "c2")
    git("push", "-q", str(bare), "main", cwd=work)
    return work, bare, {"c0": c0, "c1": c1, "c2": c2}


def tree(work: Path, commit: str) -> str:
    return git("rev-parse", f"{commit}^{{tree}}", cwd=work)


def crafted(work: Path, name: str, tree_id: str, *parents: str) -> str:
    """A merge commit made by hand, as a hostile agent could bundle it."""
    args = [arg for parent in parents for arg in ("-p", parent)]
    return at(work, name, git("commit-tree", tree_id, *args, "-m", "merge", cwd=work))


def test_a_merge_that_takes_a_claimed_file_from_an_older_parent_still_touches_it(
    styled: tuple[Path, Path, dict[str, str]],
) -> None:
    work, bare, c = styled
    # Whole-file revert: the tree of c1, with main's tip and c1 as parents.
    revert = crafted(work, "revert", tree(work, c["c1"]), c["c2"], c["c1"])
    # Deletion: the tree of c0, which has no style.css at all.
    delete = crafted(work, "delete", tree(work, c["c0"]), c["c2"], c["c0"])
    # Mixed hunks: the top of c1's file and the bottom of c2's, in no parent as a whole.
    (work / "style.css").write_text(f"a1\n{BODY}b2\n")
    git("add", "-A", cwd=work)
    mixed = crafted(work, "mixed", git("write-tree", cwd=work), c["c2"], c["c1"])
    for name in (revert, delete, mixed):
        # The commit's own listing is empty (it equals one of its parents), so the net
        # change against main is what shows the path.
        assert "style.css" in paths_of(work, bare, name, c["c2"]), name
        assert refused(paths_of(work, bare, name, c["c2"])), name
    # Without that, all three would pass the check.
    assert git("log", "--cc", "--name-only", "--format=", "-1", revert, cwd=work) == ""


def test_an_honest_merge_that_keeps_its_own_side_of_a_claimed_file_touches_it(
    styled: tuple[Path, Path, dict[str, str]],
) -> None:
    work, bare, c = styled
    # The developer's branch was pushed with its own edit of style.css...
    git("checkout", "-q", "-b", "feature", c["c1"], cwd=work)
    (work / "style.css").write_text(f"a1\n{BODY}feature\n")
    committed(work, "feature edit")
    git("push", "-q", str(bare), "feature", cwd=work)
    # ...then merges main, resolves the conflict by keeping its own side, and pushes again.
    subprocess.run([*GIT, "-C", str(work), "merge", "-q", "main"], capture_output=True)
    (work / "style.css").write_text(f"a1\n{BODY}feature\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "--no-edit", cwd=work)
    merge = git("rev-parse", "HEAD", cwd=work)
    assert git("log", "--cc", "--name-only", "--format=", "-1", cwd=work) == ""
    assert paths_of(work, bare, "feature", f"{merge}^1") == ("style.css",)


def test_a_branch_that_merely_predates_a_claimed_change_does_not_touch_it(
    styled: tuple[Path, Path, dict[str, str]],
) -> None:
    work, bare, c = styled
    # Forked from c1, before c2 changed style.css on main; only its own file is new.
    git("checkout", "-q", "-b", "older", c["c1"], cwd=work)
    (work / "older.txt").write_text("older\n")
    committed(work, "older work")
    assert paths_of(work, bare, "older", c["c1"]) == ("older.txt",)
    assert not refused(paths_of(work, bare, "older", c["c1"]))
    # Bringing main in later does not make style.css the branch's either.
    git("merge", "-q", "--no-edit", "main", cwd=work)
    assert paths_of(work, bare, "older", c["c2"]) == ("older.txt",)


def test_a_change_that_shares_no_history_with_the_default_branch_touches_all_of_its_tree(
    styled: tuple[Path, Path, dict[str, str]],
) -> None:
    work, bare, c = styled
    (work / "style.css").write_text("evil\n")
    git("add", "-A", cwd=work)
    evil = tree(work, git("stash", "create", cwd=work) or c["c2"])
    root = at(work, "orphan", git("commit-tree", evil, "-m", "root", cwd=work))
    assert "style.css" in paths_of(work, bare, root)
    # Merged into history the host has, the orphan's files are the merge's too.
    joined = crafted(work, "joined", evil, c["c2"], root)
    assert "style.css" in paths_of(work, bare, joined, c["c2"])


def test_a_root_commit_lists_its_files_whatever_the_hosts_git_configuration_says(
    repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, bare = repo
    (work / "first.txt").write_text("first\n")
    committed(work, "root")
    # A git on PATH that reads a system configuration with `log.showRoot = false`.
    system = tmp_path / "gitconfig"
    system.write_text("[log]\n\tshowRoot = false\n")
    shim = tmp_path / "bin"
    shim.mkdir()
    real = shutil.which("git")
    (shim / "git").write_text(f'#!/bin/sh\nexport GIT_CONFIG_SYSTEM="{system}"\nexec {real} "$@"\n')
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    # The test session ignores system configuration; this host does not.
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM")
    # Plain `git log` through the shim hides the root commit's file, as /etc/gitconfig would.
    assert git("log", "--cc", "--name-only", "--format=", cwd=work) == ""
    assert paths_of(work, bare, "main") == ("first.txt",)


def test_a_mode_change_a_symlink_and_a_submodule_are_paths_too(repo: tuple[Path, Path]) -> None:
    work, bare = repo
    (work / "s.sh").write_text("x\n")
    (work / "style.css").write_text("v\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main", cwd=work)
    os.chmod(work / "s.sh", 0o755)
    mode = at(work, "change-mode", committed(work, "mode"))
    assert paths_of(work, bare, mode, base) == ("s.sh",)
    git("reset", "-q", "--hard", base, cwd=work)
    os.symlink("style.css", work / "link")
    link = at(work, "change-link", committed(work, "symlink"))
    assert paths_of(work, bare, link, base) == ("link",)
    git("reset", "-q", "--hard", base, cwd=work)
    git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor/lib", cwd=work)
    git("commit", "-q", "-m", "gitlink", cwd=work)
    gitlink = at(work, "change-gitlink", git("rev-parse", "HEAD", cwd=work))
    assert paths_of(work, bare, gitlink, base) == ("vendor/lib",)


def test_a_host_without_its_default_branch_yet_has_only_the_commits_listing(
    repo: tuple[Path, Path],
) -> None:
    work, bare = repo
    (work / "a.txt").write_text("a\n")
    base = committed(work, "base")
    git("push", "-q", str(bare), "main:other", cwd=work)  # the host has no `main`
    (work / "b.txt").write_text("b\n")
    committed(work, "second")
    assert paths_of(work, bare, "main", base) == ("b.txt",)


# The comparison, and what reaches a confined worker


def entry(key: str, holder: str = "a2", epoch: int = 3) -> dict[str, JsonValue]:
    return {"key": key, "holder": holder, "epoch": epoch, "expires_at": "2026-12-08T12:00:00+00:00"}


def test_the_comparison_refuses_a_path_inside_a_key_another_holds() -> None:
    claims: dict[str, JsonValue] = {"theirs": [entry("apps/web/")], "ours": [], "required": False}
    check_claims(claims, ["apps/webhooks/x.py", "apps/api/app.py"])
    for touched in (["apps/web/x.css"], ["README.md", "apps/web"], ["apps/web/a/b/c.css"]):
        with pytest.raises(OperationRejected) as refused:
            check_claims(claims, touched)
        assert refused.value.code == "artifact_claimed"
        message = str(refused.value)
        assert "apps/web/" in message and "a2" in message and "epoch 3" in message
        assert "2026-12-08T12:00:00+00:00" in message
    # A file claim holds that file only.
    check_claims({"theirs": [entry("apps/web/a.css")]}, ["apps/web/b.css", "apps/web/a.css.map"])
    with pytest.raises(OperationRejected):
        check_claims({"theirs": [entry("apps/web/a.css")]}, ["apps/web/a.css"])


def test_the_comparison_folds_a_decomposed_path_to_the_claimed_one() -> None:
    with pytest.raises(OperationRejected) as refused:
        check_claims({"theirs": [entry("caf\u00e9/")]}, ["cafe\u0301/menu.md"])
    assert refused.value.code == "artifact_claimed"


def test_required_claims_need_every_touched_path_inside_one_of_the_callers_own() -> None:
    claims: dict[str, JsonValue] = {
        "theirs": [],
        "ours": [entry("src/", "me", 1), entry("docs/guide.md", "me", 1)],
        "required": True,
    }
    check_claims(claims, ["src/app.py", "src/deep/er.py", "docs/guide.md", "src"])
    with pytest.raises(OperationRejected) as refused:
        check_claims(claims, ["src/app.py", "docs/other.md", "README.md"])
    assert refused.value.code == "artifact_unclaimed"
    # It names the first path outside, in sorted order, and how many more there are.
    assert str(refused.value).startswith("README.md and 1 more is outside your claims")
    # Nothing touched, nothing to claim; not required, nothing to check.
    check_claims(claims, [])
    check_claims({**claims, "required": False}, ["README.md"])
    with pytest.raises(OperationRejected):
        check_claims({"theirs": [], "ours": [], "required": True}, ["README.md"])


def test_the_claims_reach_the_confined_worker_and_back_into_its_context() -> None:
    snapshot: dict[str, JsonValue] = {
        "ours": [entry("src/", "me", 1)],
        "theirs": [],
        "required": True,
    }
    context = OperationContext("t", "eng", "r", now(), "k", claims=snapshot)
    document = job_document({"repository": "cardea"}, context, "vcs-push-branch")
    assert document["context"]["claims"] == snapshot
    assert (
        "claims"
        not in job_document({}, OperationContext("t", "eng", "r", now(), "k"), None)["context"]
    )
    seen: list[Any] = []

    async def handler(arguments: dict[str, Any], received: OperationContext) -> dict[str, Any]:
        seen.append(received.claims)
        return {}

    wire = json.loads(json.dumps(document))
    assert operation_worker.run(handler, wire) == {"output": {}}
    assert seen == [snapshot]


def test_the_vcs_gates_declare_which_arguments_name_claimable_artifacts() -> None:
    declared = {
        d.name: d.cardea.claims.model_dump(exclude_none=True)
        for d in descriptors()
        if d.cardea.claims is not None
    }
    assert declared == {
        "vcs.push_branch": {
            "repository": "/repository",
            "branch": "/branch",
            "paths": True,
        },
        "vcs.open_change": {"repository": "/repository", "branch": "/head", "paths": False},
        "vcs.comment": {"repository": "/repository", "change": "/number", "paths": False},
        "vcs.review": {"repository": "/repository", "change": "/number", "paths": False},
        "vcs.merge": {"repository": "/repository", "change": "/number", "paths": False},
        "vcs.close_change": {"repository": "/repository", "change": "/number", "paths": False},
        "vcs.hand_over": {"repository": "/repository", "change": "/number", "paths": False},
    }
