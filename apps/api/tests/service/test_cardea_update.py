"""The unattended update's plan: which changes are hot, which need a drained restart and
which wait for the owner's approval."""

import importlib.util
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[4] / "deploy/small-host/cardea/cardea-update.py"


def module() -> Any:
    spec = importlib.util.spec_from_file_location("cardea_update", SCRIPT)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def test_team_kit_dashboard_and_worker_code_are_hot() -> None:
    kinds = module().classify(
        [
            "deploy/team-kit/teamkit.py",
            "deploy/team-kit/dashboard_teams.js",
            "packages/cardea-vcs-ops/src/cardea_vcs_ops/ops.py",
            "apps/api/src/cardea/hosts/operation_worker.py",
            "docs/operations.md",
        ]
    )
    assert kinds == {"root": [], "restart": []}


def test_kernel_code_and_descriptors_need_a_restart() -> None:
    kinds = module().classify(
        [
            "apps/api/src/cardea/service/confined.py",
            "apps/api/uv.lock",
            "packages/cardea-vcs-ops/src/cardea_vcs_ops/descriptors/vcs.merge.json",
        ]
    )
    assert kinds["root"] == []
    assert len(kinds["restart"]) == 3


def test_what_runs_as_root_waits_for_the_owner() -> None:
    update = module()
    kinds = update.classify(
        [update.LAUNCHER, "deploy/small-host/cardea/cardea-update.py", update.WORKERS_SOURCE]
    )
    # New worker entries are synced by the update itself; the helper and this script are not.
    assert kinds["root"] == [update.LAUNCHER, "deploy/small-host/cardea/cardea-update.py"]
    assert kinds["restart"] == [update.LAUNCHER]


def test_the_reference_fakes_are_never_installed() -> None:
    update = module()
    root = Path(__file__).parents[4]
    sources = sorted(root.glob("packages/cardea-*-ops/src/*/descriptors/*.json"))
    installed = {s.stem for s in sources if update.real_descriptor(s)}
    assert "broker.place_order" not in installed and "market.quotes" not in installed
    assert {"vcs.merge", "email.send", "env.try"} <= installed


def test_a_restart_deploy_migrates_the_store_before_restarting_the_kernel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update = module()
    calls: list[tuple[str, ...]] = []
    update.install = lambda target, old: []
    update.helper_ok = lambda: True
    monkeypatch.setattr(update.time, "sleep", lambda seconds: None)

    def fake_run(*argv: str, check: bool = True, user: str | None = None) -> str:
        calls.append((user or "", *argv))
        return "as of now"

    update.run = fake_run
    update.teamkit = lambda host, *args, check=True: "as of now"
    did = update.deploy(Path("/x"), "new", "old", restart=True)
    init = next(i for i, c in enumerate(calls) if "init" in c)
    restart = next(i for i, c in enumerate(calls) if c[1:3] == ("systemctl", "restart"))
    assert init < restart
    assert calls[init][0] == "cardea-kernel"
    # The installed venv has no `cardea` console script: run the module with its python.
    assert calls[init][1].endswith("apps/api/.venv/bin/python")
    assert calls[init][2:4] == ("-m", "cardea.service")
    assert calls[init][-2:] == ("--config", "/etc/cardea/config.json")
    assert "store initialized" in did
    calls.clear()
    update.deploy(Path("/x"), "new", "old", restart=False)
    assert not any("init" in c for c in calls)


def test_a_failed_migration_stops_the_deploy_before_the_kernel_restarts() -> None:
    update = module()
    calls: list[tuple[str, ...]] = []
    update.install = lambda target, old: []
    update.helper_ok = lambda: True

    def fake_run(*argv: str, check: bool = True, user: str | None = None) -> str:
        calls.append(argv)
        if "init" in argv:
            raise RuntimeError("migration failed")
        return ""

    update.run = fake_run
    try:
        update.deploy(Path("/x"), "new", "old", restart=True)
    except RuntimeError:
        pass
    else:
        raise AssertionError("deploy must fail when the store cannot be migrated")
    assert not any(c[:2] == ("systemctl", "restart") for c in calls)


def test_repeated_rollbacks_of_one_target_alert_the_owner(tmp_path: Path) -> None:
    update = module()
    log = tmp_path / "update.log"
    rows = [
        '{"to": "abc1234", "result": "deployed"}',
        '{"to": "abc1234", "result": "rolled_back"}',
        '{"to": "other00", "result": "deployed"}',
        '{"to": "abc1234", "result": "rolled_back"}',
        '{"to": "abc1234", "result": "rollback_failed"}',
    ]
    log.write_text("\n".join(rows) + "\n")
    assert update.rollback_streak("abc1234" + "0" * 33, log) == 3
    assert update.rollback_streak("other00" + "0" * 33, log) == 0
    out = tmp_path / "alert"
    message = update.alert("abc1234" + "0" * 33, 3, "kernel down", out)
    assert "abc1234" in message and "3 times" in message
    assert "kernel down" in out.read_text()


def test_the_init_entry_point_the_update_runs_exists() -> None:
    update = module()
    assert not hasattr(update, "CARDEA_BIN")
    import importlib.util as util

    assert util.find_spec("cardea.service.__main__") is not None


def test_a_restart_deploy_stops_the_kernel_before_the_store_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update = module()
    calls: list[tuple[str, ...]] = []
    update.install = lambda target, old: []
    update.helper_ok = lambda: True
    monkeypatch.setattr(update.time, "sleep", lambda seconds: None)

    def fake_run(*argv: str, check: bool = True, user: str | None = None) -> str:
        calls.append(argv)
        return "as of now"

    update.run = fake_run
    update.teamkit = lambda host, *args, check=True: "as of now"
    update.deploy(Path("/x"), "new", "old", restart=True)
    stop = calls.index(("systemctl", "stop", "cardea-kernel"))
    init = next(i for i, c in enumerate(calls) if "init" in c)
    assert stop < init


def _update_args(tmp_path: Path) -> Any:
    import argparse

    return argparse.Namespace(
        host=Path("/x"),
        target="origin/main",
        require_ci=False,
        approve=True,
        drain_wait=0.0,
        dry_run=False,
    )


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_admissions_resume_when_the_deploy_and_the_rollback_fail(
    tmp_path: Path, rollback_fails: bool
) -> None:
    update = module()
    teamkit_calls: list[str] = []

    def fake_git(*a: str) -> str:
        if a[0] != "rev-parse":
            return "deploy/small-host/cardea/cardea-update.py"
        return "old" if a[1] == "HEAD" else "new"

    update.git = fake_git
    update.classify = lambda paths: {"restart": ["x"], "root": [], "hot": []}
    update.readiness = lambda host, ready=None: None
    update._log = lambda entry: None
    update.rollback_streak = lambda target, path=None: 1
    update.alert = lambda *a, **k: ""

    def teamkit(host: Path, *args: str, check: bool = True) -> str:
        teamkit_calls.append(args[0])
        return ""

    def deploy(host: Path, target: str, old: str, restart: bool) -> list[str]:
        if target == "new" or rollback_fails:
            raise RuntimeError("boom")
        return []

    update.teamkit = teamkit
    update.deploy = deploy
    update.healthy = lambda host, baseline=None: (True, "ok")
    assert update.update(_update_args(tmp_path)) == 1
    assert teamkit_calls[-1] == "resume"


def test_kernel_dropins_restart_and_wait_for_the_owner() -> None:
    update = module()
    path = f"{update.DROPINS_SOURCE}/repositories.conf"
    kinds = update.classify([path])
    assert kinds == {"root": [path], "restart": [path]}


def test_unedited_kernel_dropins_are_updated_and_edited_ones_left(tmp_path: Path) -> None:
    update = module()
    checkout, dropins = tmp_path / "checkout", tmp_path / "dropins"
    source = checkout / update.DROPINS_SOURCE
    source.mkdir(parents=True)
    dropins.mkdir()
    for name in ("repositories.conf", "host-execution.conf", "extra.conf"):
        (source / name).write_text(f"[Service]\n# new {name}\n")
    (dropins / "repositories.conf").write_text("old\n")  # an earlier version
    (dropins / "host-execution.conf").write_text("edited on the host\n")
    # extra.conf is not installed: left out.
    calls: list[tuple[str, ...]] = []

    def fake_run(*argv: str, check: bool = True, user: str | None = None) -> str:
        calls.append(argv)
        if argv[0] == "install":
            Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())
        return ""

    update.CHECKOUT, update.DROPINS, update.run = checkout, dropins, fake_run
    update._history = lambda path, old: [b"old\n"]
    did = update._sync_dropins("old")
    assert did == [
        "drop-in host-execution.conf LOCALLY CHANGED, left as is",
        "drop-in repositories.conf updated",
    ]
    assert (dropins / "repositories.conf").read_text().endswith("# new repositories.conf\n")
    assert (dropins / "host-execution.conf").read_text() == "edited on the host\n"
    assert not (dropins / "extra.conf").exists()
    assert calls[-1] == ("systemctl", "daemon-reload")
    calls.clear()
    assert update._sync_dropins("old") == [
        "drop-in host-execution.conf LOCALLY CHANGED, left as is"
    ]
    assert calls == []


def _fake_update(update: Any, changed: str, teamkit_out: str = "") -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"teamkit": [], "deploy": [], "log": [], "alert": [], "run": []}

    def fake_git(*a: str) -> str:
        if a[0] != "rev-parse":
            return changed
        return "old" if a[1] == "HEAD" else "new"

    def teamkit(host: Path, *args: str, check: bool = True) -> str:
        seen["teamkit"].append(args[0])
        return teamkit_out if args[0] == "status" else ""

    def deploy(host: Path, target: str, old: str, restart: bool) -> list[str]:
        seen["deploy"].append(target)
        raise RuntimeError("principal_disabled")

    update.git = fake_git
    update.classify = lambda paths: {"restart": ["x"], "root": [], "hot": []}
    update.readiness = lambda host, ready=None: None
    update._log = lambda entry: seen["log"].append(entry)
    update.rollback_streak = lambda target, path=None: 1

    def alert(*a: Any, **k: Any) -> str:
        seen["alert"].append(a)
        return ""

    def run(*argv: str, check: bool = True, user: str | None = None) -> str:
        seen["run"].append(argv)
        return ""

    update.alert = alert
    update.run = run
    update.teamkit = teamkit
    update.deploy = deploy
    update.healthy = lambda host, baseline=None: (True, "ok")
    return seen


def test_a_restart_deploy_waits_while_the_team_is_paused(tmp_path: Path) -> None:
    update = module()
    seen = _fake_update(update, "apps/api/src/cardea/service/x.py", "team paused: ...")
    assert update.update(_update_args(tmp_path)) == 0
    assert seen["deploy"] == [] and seen["log"][-1]["result"] == "waiting_paused"
    # No drain and no resume: the owner's pause stands.
    assert seen["teamkit"] == ["status"]


def test_a_failed_deploy_that_migrates_the_store_is_not_rolled_back(tmp_path: Path) -> None:
    update = module()
    migration = "apps/api/src/cardea/service/migrations/versions/m23_x.py"
    seen = _fake_update(update, migration)
    assert update.update(_update_args(tmp_path)) == 1
    # Deployed once, never back to the old commit; the target's kernel is restarted.
    assert seen["deploy"] == ["new"]
    assert ("systemctl", "restart", "cardea-kernel") in seen["run"]
    assert seen["log"][-1]["result"] == "failed_kept_target" and seen["alert"]


def test_an_editable_package_gets_its_new_entry_points(tmp_path: Path) -> None:
    update = module()
    package = tmp_path / "cardea-vcs-ops"
    package.mkdir()
    (package / "pyproject.toml").write_text(
        '[project]\nname = "cardea-vcs-ops"\n\n'
        '[project.entry-points."cardea.operations"]\n'
        '"vcs.merge" = "cardea_vcs_ops:merge"\n'
        '"vcs.close_change" = "cardea_vcs_ops:close_change"\n'
    )
    info = tmp_path / "site" / "cardea_vcs_ops-0.1.0.dist-info"
    info.mkdir(parents=True)
    (info / "entry_points.txt").write_text(
        "[cardea.operations]\nvcs.merge = cardea_vcs_ops:merge\n"
    )
    assert update._sync_entry_points(package / "pyproject.toml", tmp_path / "site")
    assert (
        "vcs.close_change = cardea_vcs_ops:close_change" in (info / "entry_points.txt").read_text()
    )
    # Already in line: nothing to do.
    assert not update._sync_entry_points(package / "pyproject.toml", tmp_path / "site")


def test_every_ops_package_entry_point_is_written() -> None:
    update = module()
    root = Path(__file__).parents[4]
    text = update._entry_points(root / "packages/cardea-vcs-ops/pyproject.toml")
    assert "vcs.hand_over = cardea_vcs_ops:hand_over" in text
