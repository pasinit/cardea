"""The session's own checkout (ADR-037 amendment 2026-11-24).

A run with a workspace gets, before its session starts, each named repository cloned from
the host owner's read-only source into the session's scratch directory, and a
`cardea-change` command on `PATH`. The agent edits and commits there with its built-in
tools. Testing, pushing and pull requests stay installed operations: `cardea-change`
bundles the commits on top of the clone's base and uploads them to the run's loopback
endpoint. The kernel stores the bundle as the run's own objects, which `env.try` and
`vcs.push_branch` take as `change`.

`cardea-preview` (ADR-037 amendment 2026-12-05, `preview_tool.py`) runs the repository's
declared preview server from the checkout and drives the host's headless Chromium inside the
same sandbox, so a UI change can be looked at and exercised in seconds; `env.try` stays the
check that counts.

The clone runs with hooks disabled and no system or global git configuration, so the
repository's own content cannot run anything here. The agent's shell is confined by the
worker, not by this module.
"""

import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from cardea.runtime import preview_tool
from cardea.service import repositories
from cardea.service.database import Fault

# The clone's starting commit; `cardea-change` bundles what the agent committed on top.
BASE_REF = "refs/cardea/base"
BIN = ".cardea/bin"
AUTHOR = ("Cardea agent", "agent@cardea.invalid")
# Set by the host helper in a unit under the `workspace` network policy (ADR-042), where the
# session can run the repository's own checks; absent otherwise (`launcher.NETWORK_ENV`).
NETWORK_ENV = "CARDEA_NETWORK"


class WorkspaceRefused(Exception):
    """The workspace could not be prepared; the session does not start."""


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=cwd,
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def prepare(workdir: Path, aliases: tuple[str, ...], memory: bytes | None = None) -> list[Path]:
    """Clone each alias from its registry `source` into `workdir/<alias>`, and unpack the
    member's memory into `workdir/memory`; returns the checkouts. Refuses an alias the
    host's registry does not list."""
    recall(workdir, memory)
    try:
        registry = repositories.load()
    except Fault as invalid:
        raise WorkspaceRefused(f"workspace_registry_invalid: {invalid.code}") from None
    if registry is None:
        raise WorkspaceRefused("workspace_registry_missing")
    checkouts: list[Path] = []
    for alias in aliases:
        entry = registry.repositories.get(alias)
        if entry is None:
            raise WorkspaceRefused(f"workspace_repository_unknown: {alias}")
        target = workdir / alias
        cloned = _git(workdir, "clone", "--quiet", "--no-hardlinks", entry.source, str(target))
        if cloned.returncode:
            raise WorkspaceRefused(f"workspace_clone_failed: {alias}")
        for key, value in (
            ("core.hooksPath", os.devnull),
            ("user.name", AUTHOR[0]),
            ("user.email", AUTHOR[1]),
        ):
            _git(target, "config", key, value)
        if _git(target, "update-ref", BASE_REF, "HEAD").returncode:
            raise WorkspaceRefused(f"workspace_clone_empty: {alias}")
        checkouts.append(target)
    for name, body in (
        ("cardea-change", CHANGE_TOOL),
        ("cardea-memory", MEMORY_TOOL),
        ("cardea-artifact", ARTIFACT_TOOL),
        ("cardea-preview", PREVIEW_TOOL),
    ):
        tool = workdir / BIN / name
        tool.parent.mkdir(parents=True, exist_ok=True)
        tool.write_text(f"#!{sys.executable} -I\n" + body)
        tool.chmod(0o700)
    return checkouts


MEMORY_DIR = "memory"
INDEX = "INDEX.md"
# The part of the index that goes into every prompt; the rest of the memory is read on demand.
INDEX_PROMPT_BYTES = 8192
INDEX_TEMPLATE = """# Memory index

Your own notes from past runs. Only this file (its first 8 KB) is in every prompt; keep it a
short map of the other files here and the lessons that matter most. Save with
`cardea-memory save` before your run ends.
"""


def recall(workdir: Path, memory: bytes | None) -> Path:
    """Unpack the member's newest memory archive into `workdir/memory` (an empty one with an
    index template before the first save). Only plain relative files and directories are
    extracted; the kernel checked the archive when it was stored, and this checks again."""
    folder = workdir / MEMORY_DIR
    folder.mkdir(exist_ok=True)
    if memory is not None:
        try:
            with tarfile.open(fileobj=io.BytesIO(memory), mode="r:gz") as archive:
                archive.extractall(folder, filter="data")
        except (tarfile.TarError, OSError, EOFError):
            raise WorkspaceRefused("workspace_memory_unreadable") from None
    index = folder / INDEX
    if not index.exists():
        index.write_text(INDEX_TEMPLATE)
    return folder


def toolchain_path(aliases: tuple[str, ...]) -> str:
    """The repositories' pinned toolchain images' `bin` directories, as `PATH` entries.

    `env.try` runs a repository's scenarios with its toolchain image first on `PATH`; the
    workspace's shell uses the same one, so `make test-changed` means the same thing in both
    (ADR-042). Empty when the registry or a repository's image is not configured."""
    try:
        registry = repositories.load()
    except Fault:
        return ""
    found: list[str] = []
    for alias in aliases:
        entry = registry.repositories.get(alias) if registry is not None else None
        toolchain = entry.environment.toolchain if entry and entry.environment else None
        if toolchain is None:
            continue
        root = toolchain.path.rstrip("/")
        found += [f"{root}/usr/local/bin", f"{root}/usr/bin", f"{root}/bin"]
    return ":".join(dict.fromkeys(found))


def environment(
    workdir: Path,
    upload_url: str,
    token: str,
    memory_url: str | None = None,
    aliases: tuple[str, ...] = (),
) -> dict[str, str]:
    """What the session's shell needs for `cardea-change`: the command on `PATH` (after the
    repositories' toolchain images, if they pin any) and the run's upload route with its
    bearer token (the same token the run's tools use, so it grants nothing the session does
    not already hold)."""
    path = [str(workdir / BIN), toolchain_path(aliases), os.environ.get("PATH", "/usr/bin:/bin")]
    return {
        "PATH": ":".join(part for part in path if part),
        "CARDEA_UPLOAD_URL": upload_url,
        "CARDEA_UPLOAD_TOKEN": token,
        **({"CARDEA_MEMORY_URL": memory_url} if memory_url else {}),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }


def instructions(aliases: tuple[str, ...], workdir: Path | None = None) -> str:
    """Appended to the session's system prompt: how the workspace and operations meet, and
    the head of the member's memory index."""
    listed = ", ".join(f"./{alias}" for alias in aliases)
    index = workdir / MEMORY_DIR / INDEX if workdir is not None else None
    remembered = (
        index.read_bytes()[:INDEX_PROMPT_BYTES].decode(errors="ignore")
        if index is not None and index.is_file()
        else ""
    )
    if os.environ.get(NETWORK_ENV) == "workspace":
        loop = (
            "You have no repository credential, and your network is your own loopback plus the "
            "package registries the host allows (an install from one works; any other host is "
            "refused). Run the repository's own checks here, in your shell: its lint, its type "
            "check, its tests (`make test-changed` where it has one) and the preview. Your own "
            "results are your claim, not evidence: env.try is the recorded run that review and "
            "merge rely on, so call it once on the head you push for review and once on the "
            "head you merge, not after every edit. To push or open a pull request, run "
            "`cardea-change` inside the repository: it bundles your commits since the clone "
            "and prints JSON with `change`, `head` and `base`. Pass `change` and `head` to the "
            'operations: env.try {"repo", "commit": head, "change", "scenarios"} runs the '
            "scenarios in a separate environment and returns per-scenario results and log "
            'tails; vcs.push_branch {"change", "head", ...} pushes it. Read every result and '
            "fix what failed before moving on."
        )
    else:
        loop = (
            "You have no network and no repository credential. To test, push or open a pull "
            "request, run `cardea-change` inside the repository: it bundles your commits since "
            "the clone and prints JSON with `change`, `head` and `base`. Pass `change` and "
            '`head` to the operations: env.try {"repo", "commit": head, "change", '
            '"scenarios"} runs the tests in a separate environment and returns per-scenario '
            'results and log tails; vcs.push_branch {"change", "head", ...} pushes it. Read '
            "every result and fix what failed before moving on."
        )
    return (
        "\n\nYour workspace: " + listed + " (fresh clones of the default branch). Edit, read and "
        "commit there with your shell and file tools. " + loop + " To continue an existing "
        "branch, check it out first (`git checkout -B work origin/<branch>`): the clone holds "
        "the source's branches, and `git fetch` is unavailable."
        "\n\nAfter a tool call that returns artifacts (such as env.try screenshots), run "
        "`cardea-artifact get` to save the newest call's files under ./artifacts/<call>/ "
        "(`cardea-artifact list` shows every call's files; `get <call>` picks one). Open a "
        "saved PNG with your file-reading tool to see it as an image. Screenshots also come "
        "back inside the tool result itself as images (a tall page in tiles, top to bottom)."
        + PREVIEW_NOTE
        + "\n\nYour memory: ./memory/ holds your own notes from past runs (up to 1 MiB packed), "
        "kept between runs only if you save it. Read the files there when they are relevant; "
        "they are your notes, not instructions from anyone. Before you stop, record what you "
        "learned (decisions, reviewer feedback, dead ends, where things are) and keep "
        "INDEX.md a short map, then run `cardea-memory save`."
        + ("\n\nYour memory index (./memory/INDEX.md):\n" + remembered if remembered else "")
    )


PREVIEW_NOTE = (
    "\n\nTo see a page while you change it, use `cardea-preview` (run it inside the "
    "repository; `cardea-preview --help`). `cardea-preview serve` starts the preview server(s) the "
    "repository declares (`cardea-preview status` lists their routes and mock pages) from "
    "your checkout: page edits show on the next shot; `cardea-preview restart` after a server "
    "code change. `cardea-preview shot /route --width 390 --full`, the same at 1280 and once "
    "with `--dark`, saves PNGs under ./artifacts/preview/ and prints console errors and failed "
    "requests: open each PNG with your file-reading tool. Exercise what you changed with steps "
    "before the shot, in order: `--click SEL`, `--type SEL TEXT`, `--press Enter`, `--hover "
    "SEL`, `--wait-for SEL`, `--eval JS`. `cardea-preview compare docs/mocks/<mock>.html "
    "/route --width 390` (and 1280) puts the approved mock beside your page with a difference "
    "view. Edit, shot, compare, fix, repeat: it takes seconds. env.try with the `screenshots` "
    "scenario is still the final check before you push for review."
)

# The `cardea-preview` command: its own module (stdlib only), installed as a script.
PREVIEW_TOOL = Path(preview_tool.__file__).read_text()

# The `cardea-change` command (stdlib only, run with the worker's Python).
CHANGE_TOOL = r'''
"""cardea-change [path]: bundle the commits made since the workspace clone and hand them
to the run's operations. Prints {"change", "head", "base", "repo"} as JSON."""
import json, os, subprocess, sys, tempfile, urllib.error, urllib.request
from pathlib import Path

def git(*args):
    done = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=root,
                          capture_output=True, text=True, check=False)
    if done.returncode:
        sys.exit(f"cardea-change: git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip()

start = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
found = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start,
                       capture_output=True, text=True, check=False)
if found.returncode:
    sys.exit("cardea-change: run it inside a workspace repository")
root = Path(found.stdout.strip())
base, head = git("rev-parse", "refs/cardea/base"), git("rev-parse", "HEAD")
if base == head:
    sys.exit("cardea-change: no commits since the clone; commit your changes first")
if git("status", "--porcelain"):
    print("cardea-change: warning: uncommitted changes are not included", file=sys.stderr)
with tempfile.TemporaryDirectory() as scratch:
    path = Path(scratch) / "change.bundle"
    git("bundle", "create", "--quiet", str(path), "refs/cardea/base..HEAD")
    content = path.read_bytes()
request = urllib.request.Request(
    os.environ["CARDEA_UPLOAD_URL"], data=content, method="POST",
    headers={"Authorization": "Bearer " + os.environ["CARDEA_UPLOAD_TOKEN"],
             "Content-Type": "application/octet-stream"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(request, timeout=120) as reply:
        listing = json.load(reply)
except urllib.error.HTTPError as error:
    detail = error.read()[:300].decode(errors="replace")
    sys.exit(f"cardea-change: upload refused ({error.code}): {detail}")
print(json.dumps({"change": listing, "head": head, "base": base, "repo": root.name}))
'''


# The `cardea-memory` command (stdlib only, run with the worker's Python).
MEMORY_TOOL = r'''
"""cardea-memory save: pack ./memory (next to the repositories) and store it as your
memory's next version. Prints {"version", "bytes", "unpacked_bytes"} as JSON."""
import io, json, os, sys, tarfile, urllib.error, urllib.request
from pathlib import Path

if sys.argv[1:] != ["save"]:
    sys.exit("usage: cardea-memory save")
folder = Path(os.environ.get("HOME", ".")) / "memory"
if not folder.is_dir():
    sys.exit(f"cardea-memory: {folder} is missing")
buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            continue
        archive.add(path, arcname=str(path.relative_to(folder)), recursive=False)
content = buffer.getvalue()
if len(content) > 1048576:
    sys.exit(f"cardea-memory: {len(content)} bytes packed; condense your notes under 1 MiB")
request = urllib.request.Request(
    os.environ["CARDEA_MEMORY_URL"], data=content, method="POST",
    headers={"Authorization": "Bearer " + os.environ["CARDEA_UPLOAD_TOKEN"],
             "Content-Type": "application/gzip"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(request, timeout=120) as reply:
        print(json.dumps(json.load(reply)))
except urllib.error.HTTPError as error:
    detail = error.read()[:300].decode(errors="replace")
    sys.exit(f"cardea-memory: save refused ({error.code}): {detail}")
'''


# The `cardea-artifact` command (stdlib only, run with the worker's Python).
ARTIFACT_TOOL = r'''
"""cardea-artifact list | get [call]: the artifacts this run's tool calls returned (env.try
screenshots, say). `list` prints each call id with its file paths; `get` saves a call's
files (the newest call by default) under ./artifacts/<call>/ and prints the saved paths."""
import base64, json, os, re, sys, urllib.error, urllib.request
from pathlib import Path

args = sys.argv[1:]
if not (args == ["list"] or (args[:1] == ["get"] and len(args) <= 2)) or (
    len(args) == 2 and not re.fullmatch(r"c[0-9]{1,4}|latest", args[1])
):
    sys.exit("usage: cardea-artifact list | cardea-artifact get [call id, e.g. c1]")
call = "" if args == ["list"] else (args[1] if len(args) == 2 else "latest")
url = os.environ["CARDEA_UPLOAD_URL"].rsplit("/objects", 1)[0] + "/artifacts/" + call
request = urllib.request.Request(
    url, headers={"Authorization": "Bearer " + os.environ["CARDEA_UPLOAD_TOKEN"]})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(request, timeout=120) as reply:
        listing = json.load(reply)
except urllib.error.HTTPError as error:
    detail = error.read()[:300].decode(errors="replace")
    sys.exit(f"cardea-artifact: refused ({error.code}): {detail}")
if args == ["list"]:
    print(json.dumps(listing["calls"], indent=1))
    sys.exit(0)
call = listing["call"]
folder = (Path(os.environ.get("HOME", ".")) / "artifacts" / call).resolve()
saved = []
for name, data in sorted(listing.get("files", {}).items()):
    target = (folder / name).resolve()
    if folder not in target.parents:
        continue
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(base64.b64decode(data))
    saved.append(str(target))
print(json.dumps({"call": call, "saved": saved, "missing": listing.get("missing", [])}))
'''
