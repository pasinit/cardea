"""Bring a team host's /opt/cardea checkout to the newest main commit, safely and unattended.

Run as root, usually from `cardea-update.timer`:

    python3 -I cardea-update.py --host /etc/cardea/team.host.json [--require-ci] [--approve]
        [--target SHA] [--dry-run]

It deploys a commit only when it can do so without stranding the team's runs:

* **Hot update** (team kit, role instructions, dashboard pages, operation workers, docs):
  check out, reinstall the ops packages installed as copies, add new descriptors, worker
  profiles and workers, re-apply the team. No kernel restart, no run is cancelled.
* **Restart update** (kernel code, its dependencies, operation descriptors): first `drain`
  (no new runs are admitted, the running ones finish), then the same steps plus a kernel
  restart, then `apply` (which admits again).
* **Owner approval**: a change to what runs as root on the host (the host helper and the
  deploy files) is not deployed until it is run with `--approve`. The kernel unit's
  drop-ins are then updated too, when the installed copy was never edited on the host.

After either update it checks the kernel, the host helper and the team's status, and runs
`cardea-ready.py` (beside this script) until every check that passed before the deploy
passes again, for up to two minutes; if a check fails it goes back to the previous commit
the same way and exits 1. A check that was already failing before (a lapsed token, a stale
mirror) is not the deploy's doing and does not roll it back. With `--require-ci` a
commit is deployed only when every GitHub check run on it succeeded (the repository is
public, so no token is needed). After 3 rollbacks of the same commit in a row it alerts the
owner (stderr, /var/log/cardea-update.alert, and CARDEA_ALERT_COMMAND if set). Every run appends one JSON line to /var/log/cardea-update.log.
"""

import argparse
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
import tomllib
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

CHECKOUT = Path("/opt/cardea")
VENV_PYTHON = CHECKOUT / "apps/api/.venv/bin/python"
TEAMKIT = CHECKOUT / "deploy/team-kit/teamkit.py"
HELPER = Path("/usr/libexec/cardea-host")
LAUNCHER = "apps/api/src/cardea/hosts/launcher.py"
WORKERS = Path("/etc/cardea-host-workers.json")
WORKERS_SOURCE = "deploy/small-host/cardea/cardea-host-workers.json"
OPERATIONS = Path("/etc/cardea/operations")
DROPINS = Path("/etc/systemd/system/cardea-kernel.service.d")
DROPINS_SOURCE = "deploy/small-host/cardea/cardea-kernel.service.d"
REGISTRY = Path("/opt/cardea-code/repositories.json")
TOOLCHAIN_SCRIPT = "packaging/try_toolchain.py"
LOG = Path("/var/log/cardea-update.log")
LOCK = Path("/run/cardea-update.lock")
ALERT = Path("/var/log/cardea-update.alert")
# Consecutive rollbacks of one target before the owner is alerted (and again at each multiple).
ALERT_AFTER = 3
KERNEL_USER = "cardea-kernel"
KERNEL_CONFIG = "/etc/cardea/config.json"

# What runs as root on the host: deployed only with --approve.
ROOT_PATHS = (LAUNCHER, "deploy/small-host/*", "packaging/debian/*")
# What the long-running kernel process loads: needs a drained restart.
RESTART_PATHS = (
    "apps/api/src/cardea/*",
    "apps/api/pyproject.toml",
    "apps/api/uv.lock",
    "packages/*/descriptors/*.json",
    f"{DROPINS_SOURCE}/*",
)
# A deploy that adds one of these changes the store for good: it is never rolled back.
MIGRATIONS = "apps/api/src/cardea/service/migrations/versions/"
# Run in a fresh process per call, so a new checkout is picked up without a restart.
HOT_EXCEPTIONS = ("apps/api/src/cardea/hosts/operation_worker.py",)
# Host data the update syncs itself (new entries only), so they need no approval.
SYNCED_PATHS = (WORKERS_SOURCE,)


def run(*argv: str, check: bool = True, user: str | None = None) -> str:
    command = ["runuser", "-u", user, "--", *argv] if user else list(argv)
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if check and done.returncode != 0:
        raise RuntimeError(
            f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed: {done.stderr.strip()[-400:]}"
        )
    return done.stdout


def git(*args: str) -> str:
    return run("git", "-c", f"safe.directory={CHECKOUT}", "-C", str(CHECKOUT), *args).strip()


def teamkit(host: Path, *args: str, check: bool = True) -> str:
    return run(
        str(VENV_PYTHON),
        "-I",
        str(TEAMKIT),
        *args,
        "--host",
        str(host),
        check=check,
        user=KERNEL_USER,
    )


def classify(paths: list[str]) -> dict[str, list[str]]:
    """Which of the changed paths need the owner's approval, and which a restart."""

    def matches(path: str, patterns: tuple[str, ...]) -> bool:
        return any(fnmatch(path, pattern) for pattern in patterns)

    root = [p for p in paths if matches(p, ROOT_PATHS) and not matches(p, SYNCED_PATHS)]
    restart = [
        p
        for p in paths
        if (matches(p, RESTART_PATHS) and not matches(p, HOT_EXCEPTIONS)) or p == LAUNCHER
    ]
    return {"root": root, "restart": restart}


def checks_passed(sha: str) -> bool:
    """Every GitHub check run on the commit completed successfully (at least one ran)."""
    remote = git("remote", "get-url", "origin")
    slug = remote.removesuffix(".git").split("github.com")[-1].lstrip(":/")
    url = f"https://api.github.com/repos/{slug}/commits/{sha}/check-runs?per_page=100"
    request = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": "cardea-update"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        runs = json.load(response).get("check_runs", [])
    return bool(runs) and all(r.get("conclusion") == "success" for r in runs)


def real_descriptor(source: Path) -> bool:
    """Only real ops packages' descriptors are installed, never the reference fakes
    (packages/cardea-reference-ops: a fake broker, quotes, risk check and CI status)."""
    return "cardea-reference-ops" not in source.parts


def install(target: str, old: str) -> list[str]:
    """Check out `target` and bring the host's copies in line. Returns what it did."""
    did = []
    git("checkout", "-q", "--detach", target)
    site = next((CHECKOUT / "apps/api/.venv/lib").glob("python3*/site-packages"))
    for package in sorted((CHECKOUT / "packages").iterdir()):
        module = package.name.replace("-", "_")
        if (site / module).is_dir():  # installed as a copy, not editable
            run(
                "/usr/local/bin/uv",
                "pip",
                "install",
                "-q",
                "--python",
                str(VENV_PYTHON),
                "--no-deps",
                "--reinstall",
                str(package),
            )
            did.append(f"{package.name} reinstalled")
        elif _sync_entry_points(package / "pyproject.toml", site):
            did.append(f"{package.name} entry points updated")
    for source in sorted(CHECKOUT.glob("packages/cardea-*-ops/src/*/descriptors/*.json")):
        if not real_descriptor(source):
            continue
        installed = OPERATIONS / source.name
        relative = str(source.relative_to(CHECKOUT))
        if not installed.exists():
            did.append(f"descriptor {source.stem} installed")
        elif installed.read_bytes() == source.read_bytes():
            continue
        elif installed.read_bytes() not in _history(relative, old):
            did.append(f"descriptor {source.stem} LOCALLY CHANGED, left as is")
            continue
        else:
            did.append(f"descriptor {source.stem} updated")
        run(
            "install",
            "-m",
            "0600",
            "-o",
            KERNEL_USER,
            "-g",
            KERNEL_USER,
            str(source),
            str(installed),
        )
    did += _sync_python_deps(old, target)
    did += _sync_workers()
    did += _sync_dropins(old)
    did += _sync_packages()
    if git("rev-parse", f"{old}:{LAUNCHER}") != git("rev-parse", f"{target}:{LAUNCHER}"):
        run(
            "install",
            "-m",
            "0755",
            "-o",
            "root",
            "-g",
            "root",
            str(CHECKOUT / LAUNCHER),
            str(HELPER),
        )
        did.append("host helper installed")
    return did


def _entry_points(pyproject: Path) -> str | None:
    """The entry_points.txt an install of this package would write, or None if it has none."""
    project = tomllib.loads(pyproject.read_text()).get("project", {})
    groups = project.get("entry-points") or {}
    if not groups:
        return None
    return "".join(
        f"[{group}]\n" + "".join(f"{k} = {v}\n" for k, v in sorted(names.items())) + "\n"
        for group, names in sorted(groups.items())
    )


def _sync_entry_points(pyproject: Path, site: Path) -> bool:
    """An editable install reads code from the checkout but its entry points from the
    dist-info written at install time, so a new operation's entry point never reaches it
    and its worker exits with "unknown operation". Rewrite them from pyproject.toml."""
    if not pyproject.exists():
        return False
    want = _entry_points(pyproject)
    name = tomllib.loads(pyproject.read_text())["project"]["name"].replace("-", "_")
    infos = sorted(site.glob(f"{name}-*.dist-info"))
    if want is None or not infos:
        return False
    path = infos[0] / "entry_points.txt"
    if path.exists() and path.read_text() == want:
        return False
    path.write_text(want)
    return True


def _sync_python_deps(old: str, target: str) -> list[str]:
    """Install new Python dependencies when the lock or pyproject changed, then check that
    the kernel still imports before `init` runs."""
    changed = git(
        "diff", "--name-only", old, target, "--", "apps/api/pyproject.toml", "apps/api/uv.lock"
    )
    if not changed.strip():
        return []
    run("/usr/local/bin/uv", "sync", "--frozen", "--project", str(CHECKOUT / "apps/api"))
    run(str(VENV_PYTHON), "-c", "import cardea.service, cardea.hosts.launcher")
    return ["python dependencies synced"]


def _sync_packages() -> list[str]:
    """Bring the host in line with the registry's `environment.packages`: install the ones
    workspaces need (the preview's browser), then build and pin a new try toolchain when the
    declared list changed. A package missing from the suite fails the update (package_unknown)."""
    if not REGISTRY.exists():
        return []
    script = CHECKOUT / TOOLCHAIN_SCRIPT
    spec = importlib.util.spec_from_file_location("try_toolchain", script)
    assert spec is not None and spec.loader is not None
    toolchain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(toolchain)
    declared = toolchain.declared_packages(REGISTRY)
    toolchain.check_packages(declared)
    did = []
    host = [p for p in toolchain.WORKSPACE_PACKAGES if p in declared]
    if host:
        run("apt-get", "install", "-y", "--no-install-recommends", *host)
        did.append(f"host packages {', '.join(host)}")
    digest = run(
        "/usr/bin/python3", "-I", str(script), "ensure", str(REGISTRY), "--root",
        str(toolchain.DEFAULT_ROOT),
    ).strip()
    if digest != "unchanged":
        did.append(f"toolchain {digest[:12]} built and pinned")
    return did


def _history(path: str, old: str) -> list[bytes]:
    """The file as it was at `old` and in its earlier versions: an installed copy equal to
    one of them was never edited on the host, so it may be replaced."""
    versions = []
    for commit in git("log", "--format=%H", "-30", old, "--", path).split():
        shown = subprocess.run(
            [
                "git",
                "-c",
                f"safe.directory={CHECKOUT}",
                "-C",
                str(CHECKOUT),
                "show",
                f"{commit}:{path}",
            ],
            capture_output=True,
            check=False,
        )
        if shown.returncode == 0:
            versions.append(shown.stdout)
    return versions


def _sync_dropins(old: str) -> list[str]:
    """Updates the kernel unit's installed drop-ins that were never edited on the host (equal
    to an earlier version); a missing or locally changed one is left as is. The kernel picks
    them up at its restart (they are restart paths)."""
    did = []
    for source in sorted((CHECKOUT / DROPINS_SOURCE).glob("*.conf")):
        installed = DROPINS / source.name
        if not installed.exists() or installed.read_bytes() == source.read_bytes():
            continue
        if installed.read_bytes() not in _history(str(source.relative_to(CHECKOUT)), old):
            did.append(f"drop-in {source.name} LOCALLY CHANGED, left as is")
            continue
        run("install", "-m", "0644", "-o", "root", "-g", "root", str(source), str(installed))
        did.append(f"drop-in {source.name} updated")
    if any(entry.endswith(" updated") for entry in did):
        run("systemctl", "daemon-reload")
    return did


def _sync_workers() -> list[str]:
    """Adds the profiles and workers the repository has and the host lacks; never changes
    a tuned entry. A worker naming a missing profile would make the helper refuse the file."""
    current = json.loads(WORKERS.read_text())
    source = json.loads((CHECKOUT / WORKERS_SOURCE).read_text())
    added = []
    for section in ("profiles", "workers"):
        for name, entry in source[section].items():
            if name not in current[section]:
                current[section][name] = entry
                added.append(f"{section[:-1]} {name} added")
    if added:
        staged = WORKERS.with_suffix(".new")
        staged.write_text(json.dumps(current, indent=2) + "\n")
        staged.chmod(0o644)
        staged.replace(WORKERS)
    return added


def helper_ok() -> bool:
    done = subprocess.run(
        ["runuser", "-u", KERNEL_USER, "--", "sudo", "-n", str(HELPER)],
        input='{"action": "profiles"}',
        capture_output=True,
        text=True,
        check=False,
    )
    return '"profiles"' in done.stdout


def load_ready() -> Any:
    """`cardea-ready.py` beside this script, loaded once so the same checks run before and
    after the checkout changes; None when this checkout predates it."""
    path = Path(__file__).with_name("cardea-ready.py")
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("cardea_ready", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


READY = load_ready()
# How long a deploy waits for `cardea-ready` to stop reporting regressions.
READY_WAIT_SECONDS = 120.0


def readiness(host: Path, ready: Any = None) -> dict[str, Any] | None:
    """The host's readiness (`cardea-ready.py`), or None without it or when it fails."""
    ready = ready or READY
    if ready is None:
        return None
    try:
        result: dict[str, Any] = ready.readiness(host)
    except Exception as error:
        print(f"cardea-ready failed: {type(error).__name__}")
        return None
    return result


def ready_regressions(
    host: Path,
    baseline: dict[str, Any] | None,
    ready: Any = None,
    wait_seconds: float = READY_WAIT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """The checks that passed before the deploy and still fail after `wait_seconds` (the
    kernel may take a while to come up). A check that was already failing does not count:
    a lapsed token or a stale mirror is reported by `cardea-ready`, not rolled back."""
    ready = ready or READY
    if ready is None or baseline is None:
        return []
    deadline = clock() + wait_seconds
    while True:
        after = readiness(host, ready)
        broken: list[str] = (
            ready.regressions(baseline, after) if after is not None else ["cardea-ready"]
        )
        if not broken or clock() >= deadline:
            return broken
        sleep(10)


def healthy(host: Path, baseline: dict[str, Any] | None = None) -> tuple[bool, str]:
    for _ in range(40):
        status = teamkit(host, "status", check=False)
        if "as of" in status:
            break
        time.sleep(3)
    else:
        return False, "kernel did not answer status"
    if run("systemctl", "is-active", "cardea-kernel", check=False).strip() != "active":
        return False, "cardea-kernel is not active"
    if not helper_ok():
        return False, "host helper refuses its worker configuration"
    broken = ready_regressions(host, baseline)
    if broken:
        return False, "cardea-ready checks that passed before now fail: " + ", ".join(broken)
    return True, "ok"


def deploy(host: Path, target: str, old: str, restart: bool) -> list[str]:
    did = install(target, old)
    if not helper_ok():
        raise RuntimeError("host helper refuses its worker configuration")
    if restart:
        # `init` refuses (service_running) while the kernel runs: stop it first.
        run("systemctl", "stop", "cardea-kernel")
        # The new kernel refuses an old schema (unsupported_schema): migrate first.
        run(
            str(VENV_PYTHON),
            "-m",
            "cardea.service",
            "init",
            "--config",
            KERNEL_CONFIG,
            user=KERNEL_USER,
        )
        did.append("store initialized")
        run("systemctl", "restart", "cardea-kernel")
        did.append("kernel restarted")
    run("systemctl", "try-restart", "cardea-dashboard", check=False)
    for _ in range(40):
        if "as of" in teamkit(host, "status", check=False):
            break
        time.sleep(3)
    teamkit(host, "apply")
    did.append("team applied")
    return did


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", type=Path, required=True)
    parser.add_argument("--target", default="origin/main")
    parser.add_argument("--require-ci", action="store_true")
    parser.add_argument(
        "--approve", action="store_true", help="deploy a change to what runs as root on the host"
    )
    parser.add_argument("--drain-wait", type=float, default=2700.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    with LOCK.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another update is running")
            return 0
        return update(args)


def update(args: argparse.Namespace) -> int:
    git("fetch", "-q", "origin", "main")
    old, target = git("rev-parse", "HEAD"), git("rev-parse", args.target)
    entry: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "from": old[:7], "to": target[:7]}
    if old == target:
        print(f"up to date at {old[:7]}")
        return 0
    paths = git("diff", "--name-only", old, target).split()
    kinds = classify(paths)
    entry.update(kinds)
    restart = bool(kinds["restart"])
    plan = f"{old[:7]} -> {target[:7]}: {'restart' if restart else 'hot'} update"
    if args.require_ci and not checks_passed(target):
        print(f"{plan}: waiting for every check on {target[:7]} to pass")
        return 0
    if kinds["root"] and not args.approve:
        print(f"{plan}: needs the owner's approval (--approve) for {', '.join(kinds['root'])}")
        _log({**entry, "result": "needs_approval"})
        return 0
    print(plan)
    if args.dry_run:
        print("\n".join(f"  {k}: {v}" for k, v in kinds.items()))
        return 0
    if restart and team_paused(args.host):
        # A paused team's supervisor is disabled: `apply` would be refused after the
        # restart, and the closing resume would undo the owner's (or the brake's) pause.
        print(f"{plan}: the team is paused; the deploy waits until it is resumed")
        _log({**entry, "result": "waiting_paused"})
        return 0
    # What passed before the deploy must pass after it (`cardea-ready.py`).
    baseline = readiness(args.host)
    if restart:
        left = teamkit(args.host, "drain", "--wait", str(args.drain_wait), check=False)
        print(left.strip())
    try:
        migrates = any(p.startswith(MIGRATIONS) for p in paths)
        return _deploy_or_roll_back(args, entry, target, old, restart, baseline, migrates)
    finally:
        if restart:
            # Every exit path, including a failed rollback, lets the team run again.
            teamkit(args.host, "resume", check=False)


def _deploy_or_roll_back(
    args: argparse.Namespace,
    entry: dict[str, Any],
    target: str,
    old: str,
    restart: bool,
    baseline: dict[str, Any] | None,
    migrates: bool = False,
) -> int:
    try:
        did = deploy(args.host, target, old, restart)
        ok, why = healthy(args.host, baseline)
        if not ok:
            raise RuntimeError(why)
    except (RuntimeError, OSError, StopIteration) as failed:
        if migrates:
            return _keep_migrated(args, entry, target, failed, baseline)
        print(f"FAILED: {failed}; going back to {old[:7]}")
        try:
            deploy(args.host, old, target, restart=True)
            back, why = healthy(args.host, baseline)
        except (RuntimeError, OSError) as again:
            back, why = False, str(again)
        _log(
            {
                **entry,
                "result": "rolled_back" if back else "rollback_failed",
                "error": str(failed)[:300],
            }
        )
        print("rolled back" if back else f"ROLLBACK FAILED: {why}")
        streak = rollback_streak(target)
        if streak % ALERT_AFTER == 0:
            alert(target, streak, str(failed)[:300])
        return 1
    print("\n".join(f"  {line}" for line in did))
    print(f"deployed {target[:7]}")
    _log({**entry, "result": "deployed", "did": did})
    return 0


def _keep_migrated(
    args: argparse.Namespace,
    entry: dict[str, Any],
    target: str,
    failed: BaseException,
    baseline: dict[str, Any] | None,
) -> int:
    """A failed deploy whose target adds a store migration is not rolled back: the older
    kernel refuses the migrated store (`unsupported_schema`), so going back would leave no
    kernel at all. Keep the target, make sure its kernel runs, and alert the owner."""
    print(f"FAILED: {failed}; NOT rolled back: {target[:7]} migrates the store")
    try:
        run("systemctl", "restart", "cardea-kernel")
        up, why = healthy(args.host, baseline)
    except (RuntimeError, OSError) as again:
        up, why = False, str(again)
    _log(
        {
            **entry,
            "result": "failed_kept_target" if up else "failed_kernel_down",
            "error": str(failed)[:300],
        }
    )
    print(f"kept {target[:7]}: {'kernel running' if up else 'KERNEL DOWN: ' + why}")
    alert(target, rollback_streak(target), str(failed)[:300])
    return 1


def team_paused(host: Path) -> bool:
    """Whether the team is paused (its supervisor disabled), from `teamkit status`."""
    return "team paused" in teamkit(host, "status", check=False)


def rollback_streak(target: str, path: Path | None = None) -> int:
    """How many deploys of `target` in a row (the newest log lines) ended in a rollback,
    counting the one just logged."""
    count = 0
    try:
        lines = (path or LOG).read_text().splitlines()
    except OSError:
        return 0
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("to") != target[:7]:
            continue
        if entry.get("result") not in ("rolled_back", "rollback_failed"):
            break
        count += 1
    return count


def alert(target: str, streak: int, error: str, path: Path | None = None) -> str:
    """Tell the owner: a loud line on stderr (journald), the alert file, and the command in
    CARDEA_ALERT_COMMAND (if set) run with the message as its one argument."""
    message = (
        f"cardea-update: {target[:7]} was rolled back {streak} times in a row; "
        f"the deploy keeps failing: {error}"
    )
    print(f"ALERT: {message}", file=sys.stderr)
    try:
        with (path or ALERT).open("a") as out:
            out.write(json.dumps({"at": datetime.now(UTC).isoformat(), "alert": message}) + "\n")
    except OSError as failed:
        print(f"could not write the alert file: {failed}", file=sys.stderr)
    command = os.environ.get("CARDEA_ALERT_COMMAND")
    if command:
        try:
            subprocess.run([command, message], check=False, timeout=60)
        except (OSError, subprocess.SubprocessError) as failed:
            print(f"alert command failed: {failed}", file=sys.stderr)
    return message


def _log(entry: dict[str, Any]) -> None:
    with LOG.open("a") as log:
        log.write(json.dumps(entry) + "\n")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
