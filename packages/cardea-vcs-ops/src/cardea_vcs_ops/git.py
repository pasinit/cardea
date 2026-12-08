"""Push one ref from a change bundle (ADR-037 decision 2).

The change never gets a working tree. A `Workspace` is an empty bare repository in a
private temporary directory:

1. `prepare` fetches the host's branch heads (a thin bundle such as `code.session`'s
   `base..HEAD` needs its base commits), verifies the bundle and fetches its ref at the
   named commit, which must be exactly that commit;
2. `content` returns what the push would send, for the content gate: a unified diff of the
   commits the host does not have, and their messages; `changed_paths` lists the paths the
   change touches, for the claim check (ADR-044);
3. `push` pushes exactly one ref, without force.

Every `git` command runs with hooks disabled and no credential helper. The token reaches
`git` only through `GIT_ASKPASS` and a variable in that child's environment; it is never on
a command line, in a URL or on disk.
"""

import asyncio
import os
import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import TracebackType

from cardea.runtime.harness import PROXY_VARIABLES
from cardea_vcs_ops.credentials import Credential

# Answers git's username and password prompts from the child's environment.
ASKPASS = """#!/bin/sh
case "$1" in
  Username*) echo x-access-token ;;
  *) printf '%s\\n' "$CARDEA_GIT_TOKEN" ;;
esac
"""
SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "credential.helper=")
HOST = "refs/remotes/host"
# System CA bundles remote git may use (Debian and derivatives first, then RHEL-like).
CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")


class BundleInvalid(Exception):
    """The change bundle does not verify or does not hold the named commit."""


class PushRejected(Exception):
    """The host refused the push (for example not a fast-forward): nothing changed."""


def ca_bundle() -> dict[str, str]:
    """`GIT_SSL_CAINFO` for remote git: `SSL_CERT_FILE` if set, else the first system bundle
    present. Inside a sandbox the bundle exists only if the worker binds it read-only
    (`/etc/ssl/certs`); without one git keeps its default and TLS fails after CONNECT."""
    named = os.environ.get("SSL_CERT_FILE")
    for path in (named, *CA_BUNDLES) if named else CA_BUNDLES:
        if Path(path).is_file():
            return {"GIT_SSL_CAINFO": path}
    return {}


class Workspace:
    def __init__(self, bundle: bytes, head: str, git_url: str, credential: Credential) -> None:
        self.bundle, self.head, self.git_url = bundle, head, git_url
        self._credential = credential
        self._directory: tempfile.TemporaryDirectory[str] | None = None

    def __enter__(self) -> "Workspace":
        self._directory = tempfile.TemporaryDirectory(prefix="cardea-vcs-")
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if self._directory is not None:
            self._directory.cleanup()

    @property
    def work(self) -> Path:
        assert self._directory is not None, "use the workspace as a context manager"
        return Path(self._directory.name)

    @property
    def repo(self) -> Path:
        return self.work / "repo.git"

    def _git(
        self, *args: str, remote: bool = False, utf8: bool = False
    ) -> subprocess.CompletedProcess[str]:
        # `utf8` reads names as UTF-8 whatever the locale; bytes that are not stay as
        # surrogate escapes for the caller to refuse.
        encoding, errors = ("utf-8", "surrogateescape") if utf8 else (None, None)
        return subprocess.run(
            ["git", *SAFE, *args],
            cwd=self.repo if self.repo.exists() else self.work,
            env=self._environment()
            if remote
            # No system configuration: what git prints must not depend on the host's
            # /etc/gitconfig (`log.showRoot`, for one).
            else {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1"},
            capture_output=True,
            text=True,
            encoding=encoding,
            errors=errors,
            timeout=120,
            check=False,
        )

    def _environment(self) -> dict[str, str]:
        askpass = self.work / "askpass"
        if not askpass.exists():
            askpass.write_text(ASKPASS)
            askpass.chmod(0o700)
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.work),
            "GIT_ASKPASS": str(askpass),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "CARDEA_GIT_TOKEN": self._credential.token,
            # Inside a confined worker the profile's egress proxy is the only route out.
            **{name: os.environ[name] for name in PROXY_VARIABLES if name in os.environ},
            **ca_bundle(),
        }

    def prepare(self) -> None:
        bundle = self.work / "change.bundle"
        bundle.write_bytes(self.bundle)
        if self._git("init", "--bare", "-q", str(self.repo)).returncode != 0:
            raise RuntimeError("git init failed")
        # The host's heads, so the bundle's prerequisites (its base) are present.
        fetched = self._git("fetch", "-q", self.git_url, f"+refs/heads/*:{HOST}/*", remote=True)
        if fetched.returncode != 0:
            raise RuntimeError(f"git fetch from the host failed with status {fetched.returncode}")
        if self._git("bundle", "verify", "-q", str(bundle)).returncode:
            raise BundleInvalid("the change bundle does not verify against the repository")
        listed = self._git("bundle", "list-heads", str(bundle))
        refs = [line.split(maxsplit=1) for line in listed.stdout.splitlines() if line.strip()]
        source = next((ref for sha, ref in refs if sha == self.head), None)
        if source is None:
            raise BundleInvalid("the change bundle has no ref at the named commit")
        if self._git("fetch", "-q", str(bundle), f"{source}:refs/cardea/change").returncode:
            raise BundleInvalid("the change bundle could not be read")
        if self._git("rev-parse", "refs/cardea/change").stdout.strip() != self.head:
            raise BundleInvalid("the change bundle's head is not the named commit")

    def content(self) -> tuple[str, dict[str, str]]:
        """The commits the host does not have yet: their added lines and messages."""
        new = (self.head, "--not", f"--remotes={HOST.removeprefix('refs/remotes/')}")
        diff = self._git("log", "-p", "--no-color", "--format=", "--reverse", *new)
        logged = self._git("log", "--format=%H%x00%B%x00", *new)
        if diff.returncode or logged.returncode:
            raise BundleInvalid("the change bundle's history could not be read")
        parts = logged.stdout.split("\x00")
        messages = {
            f"commit_message:{sha.strip()[:12]}": body.strip()
            for sha, body in zip(parts[0::2], parts[1::2], strict=False)
            if sha.strip()
        }
        return diff.stdout, messages

    def changed_paths(self, default_branch: str) -> tuple[str, ...]:
        """Every path the change touches, read from the bundle itself: the union of what each
        commit the host does not have changes and the net change against the host's default
        branch (`default_branch`, as the host names it).

        The commits' own listing has a rename's old and new path, and lists a merge commit's
        paths only where its result differs from every parent. That alone hides a merge that
        takes a claimed file from an older parent, or deletes it, so the net change counts
        too: the diff from the merge base of the head and the default branch to the head. It
        is the change the branch makes to the default branch, so it neither lists what the
        default branch gained after the branch forked, nor what a merge of the default branch
        brought in. A head that shares no history with the default branch changes all of its
        tree. A host with no such branch yet (an empty repository) has only the first part.

        Sorted, without duplicates; a path that is not valid UTF-8 refuses the change, because
        no claim could name it.
        """
        new = (self.head, "--not", f"--remotes={HOST.removeprefix('refs/remotes/')}")
        listed = self._git(
            "log",
            "--root",
            "--cc",
            "--no-renames",
            "--name-only",
            "-z",
            "--format=",
            *new,
            utf8=True,
        )
        unreadable = BundleInvalid("the change bundle's history could not be read")
        if listed.returncode:
            raise unreadable
        found = listed.stdout
        target = f"{HOST}/{default_branch}"
        if self._git("rev-parse", "--verify", "--quiet", target).returncode == 0:
            base = self._git("merge-base", self.head, target)
            if base.returncode == 0:
                since = base.stdout.strip()
                net = self._git(
                    "diff", "--name-only", "--no-renames", "-z", since, self.head, utf8=True
                )
            elif base.returncode == 1:
                # No common ancestor: all of the change's tree is new to the default branch.
                net = self._git("ls-tree", "-r", "--name-only", "-z", self.head, utf8=True)
            else:
                raise unreadable
            if net.returncode:
                raise unreadable
            found += "\0" + net.stdout
        paths = {name for name in found.split("\0") if name}
        for name in paths:
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                raise BundleInvalid("the change touches a path that is not valid UTF-8") from None
        return tuple(sorted(paths))

    def push(self, branch: str) -> None:
        pushed = self._git(
            "push", "--porcelain", self.git_url, f"{self.head}:refs/heads/{branch}", remote=True
        )
        if pushed.returncode != 0:
            if "[rejected]" in pushed.stdout or "rejected" in pushed.stderr:
                raise PushRejected("the host refused the push (not a fast-forward)")
            # Exit status only: git's stderr may quote the remote; never repeat it.
            raise RuntimeError(f"git push failed with status {pushed.returncode}")


Pusher = Callable[[Workspace, str], Awaitable[None]]


async def push(workspace: Workspace, branch: str) -> None:
    await asyncio.to_thread(workspace.push, branch)
