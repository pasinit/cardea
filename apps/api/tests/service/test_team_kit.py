"""The deployable dev-team kit (deploy/team-kit): its rendered documents are valid, apply
to a kernel, wake the right roles, give one claim per task, and stop on the kill switch."""

import importlib.util
import json
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from cardea_coding_ops import descriptors as coding_descriptors
from cardea_email_ops import Email
from cardea_email_ops import descriptors as email_descriptors
from cardea_email_ops import handlers as email_handlers
from cardea_env_ops import descriptors as env_descriptors
from cardea_vcs_ops import in_process_descriptors
from cardea_vcs_ops.ops import merge_owner
from mcp.client.session import ClientSession
from test_agent_runs import FakeSession, call
from test_vcs_ops import text

from cardea.kernel.models import DispatchLease, TaskState
from cardea.runtime.agent_session import SessionRequest, SessionResult
from cardea.service import agent_run_runtime, claims, journal, waiting
from cardea.service import kernel as handlers
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.auth import Authentication, Proof
from cardea.service.client import ClientError
from cardea.service.confined import Workers
from cardea.service.database import Database, Fault, borrow
from cardea.service.groups import apply
from cardea.service.harnesses import IMPLICIT_ID, Catalog, Harnesses, ModelEntry, implicit_entry
from cardea.service.kernel import Kernel, provision
from cardea.service.models import AgentGroup, AgentRunRequest, Provisioning, Signal, now
from cardea.service.operations import OperationDescriptor, OperationRejected, Registry
from cardea.service.policy import Policy
from cardea.service.records import CollectionDocument, apply_collection
from cardea.service.turn_spec import TurnSpec

KIT = Path(__file__).resolve().parents[4] / "deploy" / "team-kit"


def kit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("teamkit", KIT / "teamkit.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def example() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((KIT / "team.host.example.json").read_text()))


def test_the_example_renders_valid_documents(tmp_path: Path) -> None:
    module = kit()
    paths = module.render(example(), tmp_path)
    assert {p.name for p in paths} >= {"group.json", "collection.work.json"}
    group = AgentGroup.model_validate_json((tmp_path / "group.json").read_text())
    assert [p.name for p in group.spec.pools] == ["pm", "tl", "dev", "pe", "ux"]
    for name in ("collection.work.json", "collection.decisions.json"):
        CollectionDocument.model_validate_json((tmp_path / name).read_text())
    # Conservative defaults: 30 runs a day for the team, a run ceiling per role.
    assert group.spec.spend is not None and group.spec.spend.runs == 30
    assert all(p.spend is not None and p.spend.runs for p in group.spec.pools)
    # Every file is private to the host owner.
    assert all(p.stat().st_mode & 0o077 == 0 for p in paths)
    vcs = json.loads((tmp_path / "vcs.team.json").read_text())
    assert vcs["credentials"]["pools"] == {
        "dev-team.pe": "github-reviewer",
        "dev-team.tl": "github-reviewer",
    }
    # The principal engineer and the team lead share the review queue.
    assert vcs["allow_approve"] == ["dev-team.pe", "dev-team.tl", "dev-team.dev"]
    credentials = vcs["credentials"]
    # Developers and the UX designer author as the bot and review as the reviewer.
    reviewer = credentials["pools"]["dev-team.pe"]
    assert credentials["review_pools"] == {"dev-team.dev": reviewer, "dev-team.ux": reviewer}
    email = json.loads((tmp_path / "email.team.json").read_text())
    assert set(email["roles"]) == {f"dev-team.{p}" for p in ("pm", "tl", "pe", "ux")}
    assert all(r["recipients"] == ["client"] for r in email["roles"].values())


def test_the_triggers_are_the_planned_ones() -> None:
    group = kit().group_document(example())
    pools = {p["name"]: p for p in group["spec"]["pools"]}

    def kinds(name: str) -> list[Any]:
        return [t.get("schedule", {}).get("cron") or t["event"] for t in pools[name]["triggers"]]

    assert kinds("pm")[:2] == ["0 9 * * 1-5", "0 15 * * 1-5"]  # twice a day
    assert "env.try" in pools["pm"]["run"]["operations"]
    assert "vcs.list_changes" in pools["pm"]["run"]["operations"]
    assert "vcs.list_changes" in pools["pm"]["grants"]
    assert kinds("tl")[0] == "30 8 * * 1-5"
    assert kinds("tl")[1]["types"] == ["cardea.record.created"]
    dev = kinds("dev")
    assert {"exact": {"recordstate": "ready"}} in dev[0]["filters"]  # assigned
    assert {"exact": {"recordstate": "in_review"}} in kinds("pe")[0]["filters"]  # PR opened
    mail = {"types": ["cardea.mailbox.sent"], "subjects": ["$member", "$pool"]}
    assert all(kinds(name)[-1] == mail for name in ("pm", "pe"))
    # The owner's decisions wake the team lead, developers and the UX designer.
    decided = {
        "types": ["cardea.record.created"],
        "filters": [{"prefix": {"subject": "decisions/"}}],
    }
    assert kinds("dev")[-1] == decided
    # The UX designer's own builds: named triggers after its schedules.
    ux = pools["ux"]["triggers"]
    assert [t.get("name") for t in ux[-2:]] == ["approved", "changes"]
    assert {"exact": {"recordstate": "approved"}} in ux[-2]["event"]["filters"]
    assert {"exact": {"transition": "request_changes"}} in ux[-1]["event"]["filters"]
    assert decided in [t["event"] for t in ux]
    assert kinds("dev")[-2] == mail
    # A lapsed work claim wakes the team lead, after its decisions trigger.
    lapsed = {
        "types": ["cardea.record.claim_expired"],
        "filters": [{"prefix": {"subject": "work/"}}],
    }
    assert kinds("tl")[-2] == lapsed and kinds("tl")[-3] == decided
    # A developer waiting for an answer wakes the team lead.
    assert [t.get("name") for t in pools["tl"]["triggers"][-2:]] == ["lapsed", "waited"]
    assert {"exact": {"transition": "wait"}} in kinds("tl")[-1]["filters"]
    # The team lead reviews too: woken by a pull request opened, after its mail trigger.
    assert kinds("tl")[-5] == mail
    assert {"exact": {"recordstate": "in_review"}} in kinds("tl")[-4]["filters"]
    # Developers and the team lead merge, the PE and the UX designer do not.
    assert "vcs.merge" in pools["dev"]["grants"] and "vcs.merge" not in pools["pe"]["grants"]
    work = kit().work_collection(example())
    approve = next(t for t in work["spec"]["transitions"] if t["name"] == "approve")
    assert approve["requires_receipt"]["result"] == "result.state == 'APPROVED'"


def test_workspace_roles_test_in_their_workspace_and_call_env_try_on_the_heads_that_leave() -> None:
    # ADR-042: the workspace's unit runs the repository's own checks; env.try stays the
    # recorded run, once on the head pushed for review and once on the head merged.
    document = {**example(), "workspace_roles": ["dev", "ux"]}
    assert kit().workspace_checks(document) is True
    pools = pools_of(document)
    for name in ("dev", "ux"):
        text = pools[name]["run"]["instructions"]
        for needle in (
            "make test-changed",
            "lint and type-check targets",
            "cardea-preview",
            "your own claim, not evidence",
            "once on the head you push for review and once on the head you merge",
            "not after every edit",
        ):
            assert needle in text, (name, needle)
        # No more env.try round per edit, and nothing that pushes an untried head.
        assert 'scenarios ["test-changed"]' not in text
        assert "Only a head that passed env.try is pushed" in text
        assert text.endswith(kit().UI_LOOP_NOTES[name])
    # The merge gate's own instruction is untouched: a passing env.try of the merged head.
    merging = {**document, "env_try": {"scenarios": ["try"], "merge_scenarios": ["try"]}}
    dev = pools_of(merging)["dev"]["run"]["instructions"]
    assert "the kernel needs a passing env.try of the pull request's current head" in dev
    assert "pass the same SHA as head_sha to vcs.merge" in dev
    AgentGroup.model_validate(kit().group_document(document))


def test_without_workspace_checks_members_keep_the_env_try_loop() -> None:
    document = {**example(), "workspace_roles": ["dev"], "workspace_checks": False}
    assert kit().workspace_checks(document) is False
    text = pools_of(document)["dev"]["run"]["instructions"]
    assert 'scenarios ["test-changed"]' in text and "make test-changed" not in text
    assert "Never push a head that has not passed." in text
    # No workspace role, no checks: the option means nothing without a workspace.
    assert kit().workspace_checks({**example(), "workspace_checks": True}) is False


def test_a_workspace_role_is_held_to_the_workspace_profiles_wall_time(tmp_path: Path) -> None:
    module = kit()
    workers = tmp_path / "workers.json"
    workers.write_text(
        json.dumps(
            {"profiles": {"session": {"wall_seconds": 1800}, "workspace": {"wall_seconds": 3600}}}
        )
    )
    plain = {**example(), "workers_config": str(workers)}
    assert [p.split(":")[0] for p in module.wall_problems(plain)] == ["dev", "pm"]
    # The developer's pool runs in the workspace profile, whose wall time is an hour.
    document = {**plain, "workspace_roles": ["dev", "ux"]}
    assert module.session_wall(document, "dev") == 3600 and module.session_wall(document) == 1800
    assert [p.split(":")[0] for p in module.wall_problems(document)] == ["pm"]
    off = {**document, "workspace_checks": False}
    assert [p.split(":")[0] for p in module.wall_problems(off)] == ["dev", "pm"]


def test_developers_get_env_try_and_its_instructions_follow_the_host_options() -> None:
    def dev(host: dict[str, Any]) -> dict[str, Any]:
        pools = {p["name"]: p for p in kit().group_document(host)["spec"]["pools"]}
        pool: dict[str, Any] = pools["dev"]
        return pool

    # The merge check defaults to the "try" scenario, so developers get env.try.
    default = {k: v for k, v in example().items() if k != "env_try"}
    assert "env.try" in dev(default)["grants"]
    # Every role holds env.try; with no merge check the developer is not told to run it.
    without = {**example(), "env_try": {"scenarios": ["try"], "merge_scenarios": []}}
    assert "env.try" in dev(without)["grants"]
    assert "env.try" in dev(without)["run"]["operations"]
    assert "Before you merge" not in dev(without)["run"]["instructions"]
    with_check = {**example(), "env_try": {"scenarios": ["try"], "dev_scenarios": ["check"]}}
    pool = dev(with_check)
    assert "env.try" in pool["grants"] and "env.try" in pool["run"]["operations"]
    assert "Before every submit, run env.try" in pool["run"]["instructions"]
    assert 'scenarios ["check"]' in pool["run"]["instructions"]


def test_the_pe_runs_named_scenarios_only_with_pe_scenarios() -> None:
    def pe(host: dict[str, Any]) -> dict[str, Any]:
        pools = {p["name"]: p for p in kit().group_document(host)["spec"]["pools"]}
        pool: dict[str, Any] = pools["pe"]
        return pool

    assert "env.try" in pe(example())["grants"]
    assert "scenarios [" not in pe(example())["run"]["instructions"]
    host = {**example(), "env_try": {"scenarios": ["try"], "pe_scenarios": ["screenshots"]}}
    pool = pe(host)
    assert "env.try" in pool["grants"] and "env.try" in pool["run"]["operations"]
    assert 'scenarios ["screenshots"]' in pool["run"]["instructions"]


def test_developer_and_pe_schedules_are_opt_in() -> None:
    def crons(host: dict[str, Any], name: str) -> list[str]:
        pools = {p["name"]: p for p in kit().group_document(host)["spec"]["pools"]}
        return [t["schedule"]["cron"] for t in pools[name]["triggers"] if "schedule" in t]

    assert crons(example(), "dev") == [] and crons(example(), "pe") == []
    host = {**example(), "schedules": {"dev": ["*/20 * * * *"], "pe": ["5-59/20 * * * *"]}}
    assert crons(host, "dev") == ["*/20 * * * *"]
    assert crons(host, "pe") == ["5-59/20 * * * *"]
    assert crons(host, "tl") == ["30 8 * * 1-5"]  # a partial override keeps the defaults
    # Trigger ids are positional: the fixed triggers keep their places when a schedule is
    # added, so an applied team can turn the schedule on (the kernel refuses kind changes).
    before = {p["name"]: p["triggers"] for p in kit().group_document(example())["spec"]["pools"]}
    after = {p["name"]: p["triggers"] for p in kit().group_document(host)["spec"]["pools"]}
    for name in ("dev", "pe"):
        assert after[name][: len(before[name])] == before[name]


def test_provisioning_merges_the_team_into_the_host_document() -> None:
    module = kit()
    base = {
        "principals": [
            {
                "principal_id": "runtime",
                "kind": "service",
                "auth_kind": "spiffe",
                "issuer": "i",
                "subject": "runtime",
            }
        ],
        "permissions": [
            {
                "principal_id": "sup-dev",
                "namespace": "dev",
                "operation": "stale",
                "expires_at": "2026-01-01T00:00:00+00:00",
            },
            {
                "principal_id": "other",
                "namespace": "ops",
                "operation": "objects.read",
                "expires_at": "2026-01-01T00:00:00+00:00",
            },
        ],
        "platform": [],
    }
    host = example()
    merged = module.merge_provisioning(base, module.provisioning_fragment(host), "dev")
    assert [p["principal_id"] for p in merged["principals"]] == ["runtime", "sup-dev"]
    ops = {p["operation"] for p in merged["permissions"] if p["principal_id"] == "sup-dev"}
    assert "stale" not in ops and {"groups.manage", "env.try", "vcs.merge"} <= ops
    # The owner's answer goes back to whichever member asked, the team lead included.
    assert {"mail:dev-team.tl.0", "mail:dev-team.pe.0", "mail:dev-team.ux.0"} <= ops
    assert {"mail:dev-team.dev.0", "mail:dev-team.pm.0"} <= ops
    assert any(p["principal_id"] == "other" for p in merged["permissions"])
    paused = module.merge_provisioning(base, module.provisioning_fragment(host, paused=True), "dev")
    assert paused["principals"][-1]["disabled"] is True


# Against a kernel


class FakeClient:
    def __init__(self, **kwargs: Any) -> None:
        pass

    def enqueue_in_transaction(self, *args: Any) -> None:
        pass

    def send_in_transaction(self, *args: Any, **kwargs: Any) -> None:
        pass

    def destroy(self) -> None:
        pass


class Profiles:
    """A helper with the coding and try profiles installed; nothing here starts a worker."""

    def profiles(self) -> dict[str, Any]:
        return {
            "profiles": {
                name: {"wall_seconds": 3600, "network": {"policy": "none"}, "sha256": name}
                for name in ("coding", "try")
            },
            "workers": {"code-session": ["coding"], "env-try": ["try"]},
            "sha256": "config",
        }


def test_role_instructions_name_the_repository_and_branch_from_the_host_file() -> None:
    document = {**example(), "repository": "widgets", "default_branch": "trunk"}
    group = kit().group_document(document)
    instructions = {p["name"]: p["run"]["instructions"] for p in group["spec"]["pools"]}
    # Every role with repository-scoped operations is told the exact alias it was granted.
    for name in ("pm", "dev", "pe"):
        assert "The repository is `widgets`: pass exactly that" in instructions[name], name
        assert "default branch is `trunk`" in instructions[name], name
    assert "(`repo` for env.try)" in instructions["pm"]
    assert "the head of trunk" in instructions["pm"] and "main" not in instructions["pm"]
    assert "repository is `widgets`" in instructions["tl"]  # it reviews pull requests
    # Without the field the default branch is main.
    plain = kit().group_document({**example(), "repository": "widgets"})
    pm = next(p for p in plain["spec"]["pools"] if p["name"] == "pm")
    assert "default branch is `main`" in pm["run"]["instructions"]


def pools_of(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["name"]: p for p in kit().group_document(document)["spec"]["pools"]}


def test_the_product_goals_reach_the_product_manager_and_in_short_the_team_lead() -> None:
    module = kit()
    document = example()
    goals = "Serve small teams.\n" + "\n".join(f"- Outcome {i}: measurable." for i in range(80))
    document["product"] = {"goals": goals, "non_goals": "- No mobile app."}
    pools = pools_of(document)
    pm, tl = pools["pm"]["run"]["instructions"], pools["tl"]["run"]["instructions"]
    assert pm.endswith("Non-goals (never build these):\n- No mobile app.")
    assert "Product goals (from the host owner):\n" + goals in pm
    # It designs and decides features itself, filed with problem, behaviour and criteria.
    assert "without waiting for approval" in pm
    assert all(w in pm for w in ("user problem", "proposed behaviour", "acceptance criteria"))
    # The team lead gets the first lines only, within the summary bound.
    assert "Serve small teams." in tl and "Outcome 79" not in tl and "No mobile app" not in tl
    summary = tl.split("Product goals, in short (prioritise by them):\n", 1)[1]
    assert len(summary.encode()) <= module.MAX_GOALS_SUMMARY
    assert summary.endswith("(shortened; the product manager has the full goals)")
    # Without goals, the product manager only tests, and nothing about goals is rendered.
    del document["product"]
    plain = pools_of(document)
    assert "Product goals" not in plain["pm"]["run"]["instructions"]
    assert "Product goals" not in plain["tl"]["run"]["instructions"]
    assert "without waiting for approval" not in plain["pm"]["run"]["instructions"]


def test_goals_can_come_from_a_file_beside_the_host_file(tmp_path: Path) -> None:
    module = kit()
    document = example()
    document["product"] = {"goals_file": "goals.md"}
    (tmp_path / "goals.md").write_text("# Goals\nShip the importer.\n")
    host = tmp_path / "team.host.json"
    host.write_text(json.dumps(document))
    loaded = module.load_host(host)
    assert loaded["product"]["goals_file"] == str(tmp_path / "goals.md")
    pm = pools_of(loaded)["pm"]["run"]["instructions"]
    assert pm.endswith("Product goals (from the host owner):\n# Goals\nShip the importer.")


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ({"goals": "x" * 8193}, "over 8192 bytes"),
        ({"goals": "x" * 6000, "non_goals": "y" * 3000}, "over 8192 bytes"),
        ({"goals_file": "big.md"}, "over 8192 bytes"),
        ({"goals_file": "missing.md"}, "cannot be read"),
        ({"goals": "a", "goals_file": "goals.md"}, "exactly one"),
        ({"non_goals": "a"}, "exactly one"),
        ({"goals": "   "}, "non-empty"),
        ({"goals": "ok\x1b[31m"}, "control characters"),
        ({"goals": "ok", "owner": "me"}, "takes goals or goals_file"),
        ("ship it", "takes goals or goals_file"),
    ],
)
def test_oversize_or_malformed_goals_are_refused(
    tmp_path: Path, section: object, message: str
) -> None:
    module = kit()
    (tmp_path / "big.md").write_text("g" * 9000)
    document = {**example(), "product": section}
    host = tmp_path / "team.host.json"
    host.write_text(json.dumps(document))
    with pytest.raises(module.HostError, match=message):
        module.load_host(host)


def test_the_email_policy_is_rendered_only_when_the_pm_may_email() -> None:
    document = example()
    pm = pools_of(document)["pm"]
    assert "email.send" in pm["grants"] and "email.send" in pm["run"]["operations"]
    text = pm["run"]["instructions"]
    assert "email.send to `client`" in text and '"X or Y?"' in text
    assert "never wait for it and never let it block work" in text
    assert "never a status report" in text and "the team's pick" in text
    assert "at most 10 emails every 1 days" in text
    del document["email"]
    plain = pools_of(document)["pm"]
    assert "email.send" not in plain["grants"] and "email.send" not in plain["run"]["operations"]
    assert "email" not in plain["run"]["instructions"].lower()
    # The developers may not email the client; every other role may, and is told when.
    others = pools_of(example())
    for name in ("dev",):
        assert "email.send" not in others[name]["grants"], name
        assert "email.send" not in others[name]["run"]["operations"], name
        assert "email.send" not in others[name]["run"]["instructions"], name
    for name in ("pm", "tl", "pe", "ux"):
        assert "email.send" in others[name]["grants"], name
        assert "email.send" in others[name]["run"]["operations"], name
        assert "email.send to `client`" in others[name]["run"]["instructions"], name
        assert "never a status report" in others[name]["run"]["instructions"], name
    assert "cannot settle it; otherwise decide" in " ".join(
        others["tl"]["run"]["instructions"].split()
    )
    assert "costly to undo" in others["pe"]["run"]["instructions"]
    ux = others["ux"]
    assert "email.send" in ux["grants"] and "email.send" in ux["run"]["operations"]
    assert "email.send to `client`" in ux["run"]["instructions"]
    assert "the team's pick" in ux["run"]["instructions"]
    assert "never a status report" in ux["run"]["instructions"]
    without = pools_of(document)
    for name in ("pm", "tl", "pe", "ux"):
        assert "email.send" not in without[name]["grants"], name
        assert "email" not in without[name]["run"]["instructions"].lower(), name


def test_the_email_rate_limit_is_a_host_setting() -> None:
    document = example()
    document["email"] = {**document["email"], "rate_limit": {"count": 4, "window_days": 2}}
    fragment = kit().email_fragment(document)
    expected = {"count": 4, "window_days": 2}
    assert fragment["roles"]["dev-team.pm"]["rate_limit"] == expected
    # The UX designer's limit is its own setting, not the PM's.
    assert fragment["roles"]["dev-team.ux"]["rate_limit"] == {"count": 10, "window_days": 7}
    assert "at most 4 emails every 2 days" in pools_of(document)["pm"]["run"]["instructions"]
    assert "at most 4 emails" not in pools_of(document)["ux"]["run"]["instructions"]
    del document["email"]["rate_limit"]
    assert kit().email_fragment(document)["roles"]["dev-team.pm"]["rate_limit"]["count"] == 10


@pytest.mark.parametrize(
    "limit",
    [{"count": 0, "window_days": 1}, {"count": 10}, {"count": "10", "window_days": 1}, 5]
    + [{"count": 10, "window_days": 91}, {"count": True, "window_days": 1}],
)
def test_the_email_rate_limit_must_be_valid(tmp_path: Path, limit: object) -> None:
    module = kit()
    document = example()
    document["email"] = {**document["email"], "rate_limit": limit}
    path = tmp_path / "team.host.json"
    path.write_text(json.dumps(document))
    with pytest.raises(module.HostError, match="email.rate_limit"):
        module.load_host(path)


def test_the_host_file_refuses_an_invalid_default_branch(tmp_path: Path) -> None:
    path = tmp_path / "team.host.json"
    path.write_text(json.dumps({**example(), "default_branch": "no spaces"}))
    module = kit()
    with pytest.raises(module.HostError, match="default_branch"):
        module.load_host(path)


class Auth:
    def runtime_proof(self) -> Proof:
        return Proof("spiffe", "test", "runtime", time.time() + 60)

    def validate(self, token: str, kind: str = "spiffe") -> Proof:
        return Proof("spiffe", "test", token, time.time() + 60)


def host() -> dict[str, Any]:
    """The example without a harness or model, so the implicit test harness runs it."""
    document = example()
    for key in ("harness", "model", "email"):
        document.pop(key, None)
    document["supervisor"] = {
        "principal_id": "sup-dev",
        "kind": "human",
        "auth_kind": "spiffe",
        "issuer": "test",
        "subject": "sup-dev",
    }
    return document


def registry() -> Registry:
    from cardea_vcs_ops import Vcs
    from cardea_vcs_ops.config import FixedTokenConfig, VcsConfig
    from cardea_vcs_ops.fake import FakeGitHub
    from pydantic import SecretStr

    confined = tuple(
        OperationDescriptor.model_validate_json(p.read_text()) for p in coding_descriptors()
    )
    vcs = Vcs(
        VcsConfig(
            credentials=FixedTokenConfig(kind="test", token=SecretStr("t" * 16)),
        ),
        transport=FakeGitHub(Path("/nonexistent")).transport(),
    )
    # The team's mail operations are installed so its policy provisions; no mail is sent here.
    stub = SimpleNamespace(send=None, find_sent=None, poll_replies=None, poll_inbound=None)
    mail = cast(Email, stub)
    return Registry(
        (*in_process_descriptors(), *confined, *env_descriptors(), *email_descriptors()),
        {**vcs.handlers(), **email_handlers(mail)},
    )


@pytest.fixture
def team(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[tuple[Kernel, FakeSession]]:
    """The example team; parametrized indirectly with "email", with its email component, or
    "verifier", with the optional verifier pool (ADR-045)."""
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    monkeypatch.setattr(agent_run_runtime, "POLL_SECONDS", 0.05)
    module = kit()
    document = host()
    if getattr(request, "param", None) == "email":
        document["email"] = example()["email"]
    if getattr(request, "param", None) == "verifier":
        document["verifier"] = {}
    base = {
        "principals": [
            {
                "principal_id": "runtime",
                "kind": "service",
                "auth_kind": "spiffe",
                "issuer": "test",
                "subject": "runtime",
            }
        ],
        "permissions": [],
        "platform": [],
    }
    installed = registry()
    database = Database(tmp_path / "data")
    database.migrate()
    merged = module.merge_provisioning(base, module.provisioning_fragment(document), "dev")
    provision(database, Provisioning.model_validate(merged), installed)
    session = FakeSession()
    entry = implicit_entry("model-a").model_copy(update={"models": {"model-a": ModelEntry()}})
    harnesses = Harnesses(
        {IMPLICIT_ID: session}, Catalog({IMPLICIT_ID: entry}, IMPLICIT_ID, implicit=IMPLICIT_ID)
    )
    kernel = Kernel(
        database,
        cast(Authentication, Auth()),
        operations=installed,
        harnesses=harnesses,
        workers=Workers(cast(Any, Profiles())),
    )
    with database.engine.begin() as conn:
        for collection in (module.work_collection(document), module.decisions_collection(document)):
            apply_collection(
                conn, "sup-dev", CollectionDocument.model_validate(collection), dry_run=False
            )
    apply(
        kernel,
        kernel.auth.validate("sup-dev"),
        "dev-team",
        AgentGroup.model_validate(module.group_document(document)),
        False,
    )
    try:
        yield kernel, session
    finally:
        database.close()


def member_run(kernel: Kernel, member: str, trigger: str = "t0") -> str:
    with kernel.database.read() as conn:
        definition = conn.exec_driver_sql(
            "SELECT definition_json FROM triggers WHERE trigger_id=?", (f"{member}.{trigger}",)
        ).scalar_one()
    template = json.loads(definition)["template"]
    request = AgentRunRequest.model_validate(
        {**template, "request_id": f"{member}.run-{time.monotonic_ns()}"}
    )
    return kernel.submit(kernel.auth.validate("sup-dev"), request).task.task_id


def admitted(kernel: Kernel, agent: str) -> list[str]:
    with kernel.database.read() as conn:
        return [
            str(r[0])
            for r in conn.exec_driver_sql(
                "SELECT task_id FROM task_bindings WHERE agent_id=? ORDER BY rowid", (agent,)
            )
        ]


def ready_item(kernel: Kernel, session: FakeSession, title: str = "Fix it") -> str:
    """A work item the team lead created and triaged; its record ID."""
    created: dict[str, Any] = {}

    async def lead(client: ClientSession, request: SessionRequest) -> SessionResult:
        made = await call(
            client, "records-create", collection="work", client_key=title, data={"title": title}
        )
        assert not made.is_error, made.content
        created.update(made.structured_content["record"])
        moved = await call(
            client,
            "records-transition",
            collection="work",
            record_id=created["record_id"],
            transition="triage",
        )
        assert not moved.is_error, moved.content
        return SessionResult(text="Triaged.", is_error=False)

    session.scripts = [lead]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.tl.0")) == "succeeded"
    return str(created["record_id"])


@pytest.mark.loopback
def test_an_assignment_wakes_the_developers_and_only_one_claims_it(
    team: tuple[Kernel, FakeSession],
) -> None:
    kernel, session = team
    created: dict[str, Any] = {}

    async def lead(client: ClientSession, request: SessionRequest) -> SessionResult:
        made = await call(
            client, "records-create", collection="work", client_key="k1", data={"title": "Fix it"}
        )
        assert not made.is_error, made.content
        record = made.structured_content["record"]
        created.update(record)
        moved = await call(
            client,
            "records-transition",
            collection="work",
            record_id=record["record_id"],
            transition="triage",
        )
        assert not moved.is_error, moved.content
        return SessionResult(text="Triaged.", is_error=False)

    session.scripts = [lead]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.tl.0")) == "succeeded"
    journal.Dispatcher(kernel).tick()
    runs = [*admitted(kernel, "dev-team.dev.0"), *admitted(kernel, "dev-team.dev.1")]
    assert len(runs) == 2  # both developers woke for the ready item
    assert admitted(kernel, "dev-team.pe.0") == []  # nothing in review yet
    outcomes: list[bool] = []

    async def developer(client: ClientSession, request: SessionRequest) -> SessionResult:
        started = await call(
            client,
            "records-transition",
            collection="work",
            record_id=created["record_id"],
            transition="start",
        )
        outcomes.append(not started.is_error)
        return SessionResult(text="Done.", is_error=False)

    session.scripts = [developer, developer]
    for task_id in runs:
        AgentRunRuntime(kernel).execute(task_id)
    assert sorted(outcomes) == [False, True]  # one claim per task
    with kernel.database.read() as conn:
        holder = conn.exec_driver_sql(
            "SELECT holder FROM records WHERE record_id=?", (created["record_id"],)
        ).scalar_one()
    assert holder in {"dev-team.dev.0", "dev-team.dev.1"}
    # The same event never wakes them twice.
    journal.Dispatcher(kernel).tick()
    assert len([*admitted(kernel, "dev-team.dev.0"), *admitted(kernel, "dev-team.dev.1")]) == 2


def test_the_kill_switch_refuses_every_new_run(team: tuple[Kernel, FakeSession]) -> None:
    kernel, _ = team
    module = kit()
    base = {
        "principals": [
            {
                "principal_id": "runtime",
                "kind": "service",
                "auth_kind": "spiffe",
                "issuer": "test",
                "subject": "runtime",
            }
        ],
        "permissions": [],
        "platform": [],
    }
    paused = module.merge_provisioning(
        base, module.provisioning_fragment(host(), paused=True), "dev"
    )
    provision(kernel.database, Provisioning.model_validate(paused), kernel.operations)
    with pytest.raises(Fault) as refused:
        member_run(kernel, "dev-team.tl.0")
    assert refused.value.code == "principal_disabled"
    resumed = module.merge_provisioning(base, module.provisioning_fragment(host()), "dev")
    provision(kernel.database, Provisioning.model_validate(resumed), kernel.operations)
    assert member_run(kernel, "dev-team.tl.0")


def test_the_team_stops_at_its_daily_run_ceiling(team: tuple[Kernel, FakeSession]) -> None:
    kernel, _ = team
    # The PM's role ceiling is 4 runs a day in the example.
    for _ in range(4):
        member_run(kernel, "dev-team.pm.0", "t2")
        with kernel.database.engine.begin() as conn, borrow(conn):
            conn.exec_driver_sql(
                "UPDATE tasks SET state='succeeded' WHERE task_id IN "
                "(SELECT task_id FROM task_bindings WHERE agent_id='dev-team.pm.0')"
            )
    with pytest.raises(Fault) as refused:
        member_run(kernel, "dev-team.pm.0", "t2")
    assert (
        refused.value.code == "budget_exhausted" and "pool pm run ceiling" in refused.value.message
    )


def test_status_summarises_the_overview(team: tuple[Kernel, FakeSession]) -> None:
    from fastapi.testclient import TestClient

    from cardea.service.app import create_app

    kernel, _ = team
    view = TestClient(create_app(kernel)).get(
        "/v0.2/groups/dev-team/overview",
        params={"namespace": "dev"},
        headers={"Authorization": "Bearer sup-dev"},
    )
    assert view.status_code == 200, view.text
    lines = kit().summarise(view.json())
    assert any(line.strip().startswith("dev-team.dev.0: idle") for line in lines), lines
    assert any("spend group" in line and "runs 0/30" in line for line in lines), lines
    assert any("spend pool:pm" in line and "runs 0/4" in line for line in lines), lines


def test_provision_and_apply_refuse_placeholder_values(tmp_path: Path) -> None:
    module = kit()
    document = example()
    with pytest.raises(module.HostError, match="credentials/reviewer_login"):
        module.provision(document, paused=False)
    with pytest.raises(module.HostError, match="placeholder"):
        module.apply(document)
    document["credentials"]["reviewer_login"] = "real-login"
    document["supervisor"]["issuer"] = "https://issuer.example.invalid"
    assert module.placeholders(document) == ["/supervisor/issuer"]
    document["supervisor"]["issuer"] = "cardea.internal"
    assert module.placeholders(document) == []


@pytest.mark.loopback
def test_a_refused_repository_call_records_the_missing_grant(
    team: tuple[Kernel, FakeSession], logs: pytest.LogCaptureFixture
) -> None:
    kernel, session = team

    async def guesses(client: ClientSession, request: SessionRequest) -> SessionResult:
        refused = await call(client, "vcs-read_branch", repository="guessed", branch="main")
        assert refused.is_error and "task_grant_denied" in str(refused.content)
        return SessionResult(text="Could not read.", is_error=False)

    session.scripts = [guesses]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.pm.0")) == "succeeded"
    (event,) = [r for r in logs.records if r.getMessage() == "tool call refused"]
    assert event.__dict__["code"] == "task_grant_denied"
    assert event.__dict__["grant"] == "repo:guessed" and event.__dict__["holder"] == "task"


# Kill switch, oversight, wall time, mail addresses


def provision_team(kernel: Kernel, *, paused: bool) -> None:
    provision_team_for(kernel, host(), paused=paused)


def provision_team_for(kernel: Kernel, document: dict[str, Any], *, paused: bool = False) -> None:
    module = kit()
    base = {
        "principals": [
            {
                "principal_id": "runtime",
                "kind": "service",
                "auth_kind": "spiffe",
                "issuer": "test",
                "subject": "runtime",
            }
        ],
        "permissions": [],
        "platform": [],
    }
    fragment = module.provisioning_fragment(document, paused=paused)
    merged = module.merge_provisioning(base, fragment, "dev")
    provision(kernel.database, Provisioning.model_validate(merged), kernel.operations)


def test_disabling_the_supervisor_cancels_its_unfinished_runs(
    team: tuple[Kernel, FakeSession],
) -> None:
    kernel, session = team
    queued = member_run(kernel, "dev-team.tl.0")
    second = member_run(kernel, "dev-team.dev.0")
    # An attempt that lost its worker: running, with a lease that has expired.
    interrupted = member_run(kernel, "dev-team.dev.1")
    with kernel.database.engine.begin() as conn, borrow(conn) as tx:
        task = tx.get_task(interrupted)
        start = now()
        tx.change_task(
            interrupted,
            TaskState.RUNNING,
            expected_revision=task.revision,
            at=start,
            lease=DispatchLease(
                lease_id="lease-lost",
                worker_id="runtime",
                acquired_at=start,
                expires_at=start + timedelta(milliseconds=50),
            ),
        )
    # now() never steps back, so wait on it, not on the wall clock: an earlier test in this
    # process may have left it ahead.
    while now() <= start + timedelta(milliseconds=60):
        time.sleep(0.01)
    provision_team(kernel, paused=True)
    with kernel.database.read() as conn:
        requests = conn.exec_driver_sql(
            "SELECT kind,request_id FROM control_requests WHERE task_id=?", (queued,)
        ).all()
    assert [(kind, rid.split(".")[0]) for kind, rid in requests] == [("cancel", "disabled")]
    # Nothing has to run for the status to be true: no runtime picks these up while the
    # supervisor is disabled, so the cancel itself makes them terminal.
    with kernel.database.engine.begin() as conn, borrow(conn) as tx:
        states = [tx.get_task(t).state for t in (queued, second, interrupted)]
    assert states == [TaskState.CANCELLED] * 3
    # A runtime that reaches a run later finds it settled and starts no session.
    assert AgentRunRuntime(kernel).execute(queued) == "cancelled"
    assert session.requests == []
    provision_team(kernel, paused=True)
    with kernel.database.read() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT COUNT(*) FROM control_requests WHERE task_id=?", (queued,)
            ).scalar_one()
            == 1
        )


@pytest.mark.loopback
def test_a_holder_interrupted_by_the_kill_switch_is_woken_after_resume(
    team: tuple[Kernel, FakeSession],
) -> None:
    """A run the pause cancelled leaves its holder's claim idle; once the team is resumed,
    the next tick wakes the holder for it, without waiting for half the lease."""
    kernel, session = team
    record_id = ready_item(kernel, session)

    async def start(client: ClientSession, request: SessionRequest) -> SessionResult:
        started = await call(
            client,
            "records-transition",
            collection="work",
            record_id=record_id,
            transition="start",
        )
        assert not started.is_error, started.content
        return SessionResult(text="Started.", is_error=False)

    session.scripts = [start]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.dev.0")) == "succeeded"
    interrupted = member_run(kernel, "dev-team.dev.0", "t1")
    provision_team(kernel, paused=True)
    at = now() + timedelta(minutes=1)
    assert claims.followups(kernel, at) == []  # nothing is admitted while paused
    provision_team(kernel, paused=False)
    woken = claims.followups(kernel, at)
    assert len(woken) == 1 and woken[0] != interrupted
    assert admitted(kernel, "dev-team.dev.0")[-1] == woken[0]
    # One wake per interruption: the follow-up is now the holder's latest run.
    assert claims.followups(kernel, at) == []


@pytest.mark.loopback
def test_submit_records_the_pull_request_and_reviews_drive_the_item(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`submit` copies the opened pull request's number onto the item (data.change), where
    the PE reads it; `request_changes`, like `approve`, needs the PE's matching review."""
    kernel, session = team
    record_id = ready_item(kernel, session)
    events: list[str] = []

    async def opened(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return {"number": 42, "url": "https://git.example/pull/42", "state": "open", "head": "b"}

    async def reviewed(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        events.append(arguments["event"])
        state = {"REQUEST_CHANGES": "CHANGES_REQUESTED", "APPROVE": "APPROVED"}
        return {
            "review_id": len(events),
            "state": state.get(arguments["event"], "COMMENTED"),
            "url": "https://git.example/pull/42#r",
        }

    for name, fake in (("vcs.open_change", opened), ("vcs.review", reviewed)):
        handler = kernel.operations.get(name).cardea.handler
        monkeypatch.setitem(kernel.operations.handlers, str(handler), fake)

    async def develop(client: ClientSession, request: SessionRequest) -> SessionResult:
        for transition in ("start", "submit"):
            if transition == "submit":
                made = await call(
                    client,
                    "vcs-open_change",
                    repository="cardea",
                    head="agent/dev-team/fix",
                    base="main",
                    title="Fix it",
                    record_id=record_id,
                )
                assert not made.is_error, made.content
            moved = await call(
                client,
                "records-transition",
                collection="work",
                record_id=record_id,
                transition=transition,
                **({"claim_epoch": 1} if transition == "submit" else {}),
            )
            assert not moved.is_error, moved.content
        return SessionResult(text="Submitted.", is_error=False)

    session.scripts = [develop]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.dev.0")) == "succeeded"
    with kernel.database.read() as conn:
        state, data = conn.exec_driver_sql(
            "SELECT state, data_json FROM records WHERE record_id=?", (record_id,)
        ).one()
    assert state == "in_review" and json.loads(data) == {"title": "Fix it", "change": 42}
    refusals: list[str] = []

    async def review(client: ClientSession, request: SessionRequest) -> SessionResult:
        async def request_changes() -> Any:
            return await call(
                client,
                "records-transition",
                collection="work",
                record_id=record_id,
                transition="request_changes",
            )

        refusals.append(text(await request_changes()))  # no review yet
        for event in ("COMMENT", "REQUEST_CHANGES"):
            made = await call(
                client,
                "vcs-review",
                repository="cardea",
                number=42,
                event=event,
                body="Please add a test.",
                client_key=f"review-{event}",
                record_id=record_id,
            )
            assert not made.is_error, made.content
            moved = await request_changes()
            if event == "COMMENT":
                refusals.append(text(moved))  # a comment is not a changes-requested review
            else:
                assert not moved.is_error, moved.content
        return SessionResult(text="Changes requested.", is_error=False)

    session.scripts = [review]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.pe.0")) == "succeeded"
    assert "receipt_required" in refusals[0] and "receipt_result_refused" in refusals[1]
    assert events == ["COMMENT", "REQUEST_CHANGES"]
    with kernel.database.read() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT state FROM records WHERE record_id=?", (record_id,)
            ).scalar_one()
            == "in_progress"
        )
    pe = next(p for p in kit().group_document(host())["spec"]["pools"] if p["name"] == "pe")
    assert "data.change" in pe["run"]["instructions"]


def test_the_pe_approves_only_over_passing_checks() -> None:
    """The kernel refuses the approval (test_vcs_approve_checks.py); the instructions tell
    the PE what to do in each case."""
    pools = kit().group_document(host())["spec"]["pools"]
    text = " ".join(next(p for p in pools if p["name"] == "pe")["run"]["instructions"].split())
    assert "every check on the pull request's head has passed" in text
    assert "approve_checks_pending" in text and "wait for your next run" in text
    assert "name the failing check" in text and "or say that no check ran" in text


def test_reviewers_review_each_head_once() -> None:
    """The kernel refuses a second review of the same head (test_vcs_ops.py); the
    reviewers' instructions say to wait for a new push instead."""
    pools = kit().group_document(host())["spec"]["pools"]
    for name in ("pe", "tl", "ux"):
        text = " ".join(next(p for p in pools if p["name"] == name)["run"]["instructions"].split())
        assert "already_reviewed_head" in text and "wait for a new push" in text, name


def test_the_ux_role_renders_from_the_kit_and_gates_ui_pull_requests(tmp_path: Path) -> None:
    module = kit()
    module.render(example(), tmp_path)
    AgentGroup.model_validate_json((tmp_path / "group.json").read_text())
    pools = {p["name"]: p for p in module.group_document(example())["spec"]["pools"]}
    ux = pools["ux"]
    assert ux["replicas"] == 1 and ux["spend"]["runs"] == 8
    assert {"vcs.review", "vcs.read_change", "env.try", "record:work/create"} <= set(ux["grants"])
    # It reviews but never approves or requests changes; it builds and merges page items.
    assert not {"record:work/approve", "record:work/request_changes"} & set(ux["grants"])
    assert {"vcs.merge", "record:work/start", "record:work/merge"} <= set(ux["grants"])
    assert {"exact": {"recordstate": "in_review"}} in ux["triggers"][0]["event"]["filters"]
    text = " ".join(ux["run"]["instructions"].split())
    for needle in (
        "You own the design of every page",
        "existing app's style",
        "screenshot",
        "phone width (390px)",
        "desktop width",
        "Approved mock",
        "Request changes",
        "unless you have seen the page rendered at both widths and it matches the approved mock",
        "UX REVIEW: PASS",
    ):
        assert needle in text, needle
    # Its reviews use the reviewer credential, and it may not approve on the host.
    vcs = json.loads((tmp_path / "vcs.team.json").read_text())
    assert vcs["credentials"]["review_pools"]["dev-team.ux"] == "github-reviewer"
    assert "dev-team.ux" not in vcs["allow_approve"]
    # The PE may not approve a UI change before the UX review.
    pe = " ".join(pools["pe"]["run"]["instructions"].split())
    assert "must not be approved before the UX designer has reviewed it" in pe
    assert "UX REVIEW: PASS" in pe and "current head commit" in pe


@pytest.mark.loopback
def test_events_refused_while_paused_wake_the_members_on_resume(
    team: tuple[Kernel, FakeSession],
) -> None:
    kernel, session = team
    ready_item(kernel, session)
    provision_team(kernel, paused=True)
    # The item became ready, but the team is paused: refused, not consumed.
    journal.Dispatcher(kernel).tick()
    journal.Dispatcher(kernel).tick()
    developers = ("dev-team.dev.0", "dev-team.dev.1")
    assert [admitted(kernel, d) for d in developers] == [[], []]
    with kernel.database.read() as conn:
        refusals = conn.exec_driver_sql(
            "SELECT trigger_id, code FROM trigger_deliveries WHERE outcome='refused' "
            "AND trigger_id LIKE 'dev-team.dev.%' ORDER BY trigger_id"
        ).all()
    # One refusal each, however many ticks pass while paused.
    assert [tuple(r) for r in refusals] == [
        ("dev-team.dev.0.t0", "principal_disabled"),
        ("dev-team.dev.1.t0", "principal_disabled"),
    ]
    provision_team(kernel, paused=False)
    journal.Dispatcher(kernel).tick()
    assert [len(admitted(kernel, d)) for d in developers] == [1, 1]
    journal.Dispatcher(kernel).tick()  # each kept event wakes its member once
    assert [len(admitted(kernel, d)) for d in developers] == [1, 1]


def test_the_supervisor_oversees_its_members_runs(team: tuple[Kernel, FakeSession]) -> None:
    """A member run's grants hold no task rights; its supervisor still inspects, reads
    events and cancels it under its own authority, and nothing more."""
    kernel, _ = team
    task_id = member_run(kernel, "dev-team.dev.0")
    supervisor = kernel.auth.validate("sup-dev")
    assert kernel.inspect(supervisor, task_id).task.task_id == task_id
    with kernel.database.read() as conn:
        Policy(conn).access("sup-dev", task_id, "events.read")
        with pytest.raises(Fault) as resume:
            Policy(conn).access("sup-dev", task_id, "tasks.resume")
        assert resume.value.code == "task_grant_denied"
        with pytest.raises(Fault) as member:
            Policy(conn).access("dev-team.dev.0", task_id, "tasks.cancel")
        assert member.value.code == "task_grant_denied"  # the member cannot cancel itself
    cancelled = kernel.control(supervisor, task_id, Signal(request_id="stop-1"), "cancel")
    assert cancelled.task.task_id == task_id
    with kernel.database.read() as conn, pytest.raises(Fault) as outsider:
        # Another member of the group is not this run's supervisor.
        Policy(conn).access("dev-team.pe.0", task_id, "tasks.inspect")
    assert outsider.value.code == "task_not_found"


def test_pause_disables_first_even_when_the_kernel_cannot_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = kit()
    calls: list[bool] = []

    def unreachable(host: dict[str, Any]) -> dict[str, Any]:
        raise OSError("kernel socket unavailable")

    monkeypatch.setattr(module, "overview", unreachable)
    monkeypatch.setattr(module, "provision", lambda host, paused: calls.append(paused))
    assert module.pause(example()) == [] and calls == [True]
    monkeypatch.setattr(module, "client", lambda host: (_ for _ in ()).throw(OSError("down")))
    runs, problem = module.stop(example())
    assert runs == [] and problem is not None and calls == [True, True]


def test_status_shows_a_paused_team(monkeypatch: pytest.MonkeyPatch) -> None:
    from cardea.service.client import ClientError

    module = kit()

    def disabled(host: dict[str, Any]) -> dict[str, Any]:
        raise ClientError("principal_disabled", 403)

    monkeypatch.setattr(module, "overview", disabled)
    assert module.status(example())[0].startswith("team paused")
    monkeypatch.setattr(
        module, "overview", lambda host: (_ for _ in ()).throw(ClientError("x", 500))
    )
    with pytest.raises(ClientError):
        module.status(example())


def test_status_while_paused_shows_reason_tokens_and_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cardea.service.client import ClientError

    module = kit()
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"principals": [], "grants": [], "platform": []}))
    document = {
        **example(),
        "provisioning": {"base": str(base), "out": str(tmp_path / "provision.json")},
    }
    document["credentials"] = {**document["credentials"], "expires_on": "2027-01-31"}
    failed = {
        "task_id": "t-9",
        "outcome": "failed",
        "failure_code": "attempt_timeout",
        "finished_at": "2026-11-21T10:00:00Z",
    }
    view = {"pools": [{"members": [{"principal_id": "dev-team.dev.0", "last_run": failed}]}]}
    monkeypatch.setattr(module, "overview", lambda host: view)
    monkeypatch.setattr(module, "provision", lambda host, paused: None)
    module.pause(document, "rotating the \x1b[31mtoken\nnow")

    def disabled(host: dict[str, Any]) -> dict[str, Any]:
        raise ClientError("principal_disabled", 403)

    monkeypatch.setattr(module, "overview", disabled)
    text = "\n".join(module.status(document, today=date(2026, 11, 22)))
    assert text.startswith("team paused")
    assert "pause reason since " in text and "rotating the  [31mtoken now" in text
    assert "dev-team.dev.0: attempt_timeout (t-9, 2026-11-21T10:00:00Z)" in text
    assert "github, github-reviewer expire on 2027-01-31: 70 day(s) left" in text
    # The pause record holds no secrets, only the reason, time and failure codes.
    assert set(json.loads(module.pause_record_path(document).read_text())) == {
        "paused_at",
        "reason",
        "failures",
    }
    monkeypatch.setattr(module, "provision", lambda host, paused: None)
    module.resume(document)
    assert "not recorded" in "\n".join(module.status(document))


def test_a_token_within_the_warning_window_is_flagged() -> None:
    module = kit()
    document = example()
    document["credentials"] = {**document["credentials"], "expires_on": "2026-12-01"}
    (soon,) = module.token_lines(document, date(2026, 11, 25))
    assert "EXPIRES SOON, in 6 day(s)" in soon and "github-reviewer" in soon
    (outside,) = module.token_lines(document, date(2026, 11, 22))
    assert "EXPIRES SOON" not in outside and "9 day(s) left" in outside
    document["credentials"]["warn_days"] = 10
    assert "EXPIRES SOON" in module.token_lines(document, date(2026, 11, 22))[0]
    (gone,) = module.token_lines(document, date(2026, 12, 3))
    assert "EXPIRED 2 day(s) ago" in gone
    # Names and dates only: nothing else from the credentials section is printed.
    assert "reviewer-login" not in gone


def test_run_timeouts_must_fit_the_session_wall_time(tmp_path: Path) -> None:
    module = kit()
    workers = tmp_path / "workers.json"
    workers.write_text(json.dumps({"profiles": {"session": {"wall_seconds": 1800}}}))
    document = {**example(), "workers_config": str(workers)}
    problems = module.wall_problems(document)
    assert [p.split(":")[0] for p in problems] == ["dev", "pm"]
    with pytest.raises(module.HostError, match="session wall time"):
        module.check_walls(document)
    fitted = {**document, "run_timeouts": {"dev": 1700, "pm": 1800}}
    assert module.wall_problems(fitted) == []
    group = module.group_document(fitted)
    bounds = {p["name"]: p["run"]["bounds"]["timeout_seconds"] for p in group["spec"]["pools"]}
    assert bounds == {"pm": 1800, "tl": 1800, "dev": 1700, "pe": 1800, "ux": 1800}
    # Without a readable workers file the check cannot run and refuses nothing.
    assert module.wall_problems({**example(), "workers_config": str(tmp_path / "none")}) == []
    # The optional verifier pool is checked too, but only when it is on.
    workers.write_text(json.dumps({"profiles": {"session": {"wall_seconds": 1200}}}))
    roles = {"dev": 1200, "pm": 1200, "tl": 1200, "pe": 1200, "ux": 1200}
    short = {**document, "run_timeouts": roles}
    assert module.wall_problems(short) == []
    with_verifier = {**short, "verifier": {}}
    assert [p.split(":")[0] for p in module.wall_problems(with_verifier)] == ["verifier"]
    assert module.wall_problems({**with_verifier, "run_timeouts": {**roles, "verifier": 900}}) == []
    bounds = pools_of({**with_verifier, "run_timeouts": {**roles, "verifier": 900}})["verifier"]
    assert bounds["run"]["bounds"]["timeout_seconds"] == 900


def test_every_role_may_mail_and_answer_the_supervisor() -> None:
    document = example()
    supervisor = document["supervisor"]["principal_id"]
    group = kit().group_document(document)
    for pool in group["spec"]["pools"]:
        text = pool["run"]["instructions"]
        assert f"mail:{supervisor}" in pool["grants"], pool["name"]
        assert "A message from the supervisor is from the owner" in text, pool["name"]
        assert f'a reply to the supervisor, `{{"instance": "{supervisor}"}}`' in text
    pm = pools_of(document)["pm"]["run"]["instructions"]
    assert "never a status report" in pm
    assert "at most 10 emails every 1 days" in pm


def test_roles_are_told_the_addresses_they_may_mail() -> None:
    group = kit().group_document(example())
    for pool in group["spec"]["pools"]:
        granted = sorted(g.removeprefix("mail:") for g in pool["grants"] if g.startswith("mail:"))
        named = sorted(
            part.split('"')[3]
            for part in pool["run"]["instructions"].split("`")
            if part.startswith(('{"pool"', '{"instance"'))
        )
        assert named == granted, pool["name"]
        assert "never to a member" in pool["run"]["instructions"]
    # Nobody mails the whole developer pool: one item's answer goes to its holder only.
    pools = {p["name"]: p for p in group["spec"]["pools"]}
    assert all("mail:dev-team.dev" not in p["grants"] for p in pools.values())
    for name in ("tl", "pe"):
        assert {"mail:dev-team.dev.0", "mail:dev-team.dev.1"} <= set(pools[name]["grants"])
        assert "mail only the developer holding it" in pools[name]["run"]["instructions"]
    assert "then stop and send no mail" in pools["dev"]["run"]["instructions"]


@pytest.mark.loopback
def test_a_team_lead_answer_about_an_item_wakes_only_its_holder(
    team: tuple[Kernel, FakeSession],
) -> None:
    kernel, session = team
    record_id = ready_item(kernel, session)

    async def start(client: ClientSession, request: SessionRequest) -> SessionResult:
        started = await call(
            client,
            "records-transition",
            collection="work",
            record_id=record_id,
            transition="start",
        )
        assert not started.is_error, started.content
        return SessionResult(text="Started.", is_error=False)

    session.scripts = [start]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.dev.1")) == "succeeded"
    # The item's earlier events wake the developers; let those runs finish first.
    journal.Dispatcher(kernel).tick()

    async def idle(client: ClientSession, request: SessionRequest) -> SessionResult:
        return SessionResult(text="Nothing to do.", is_error=False)

    woken = [*admitted(kernel, "dev-team.dev.0"), *admitted(kernel, "dev-team.dev.1")]
    session.scripts = [idle] * len(woken)
    for task_id in woken:
        AgentRunRuntime(kernel).execute(task_id)
    before = {d: len(admitted(kernel, d)) for d in ("dev-team.dev.0", "dev-team.dev.1")}

    async def answer(client: ClientSession, request: SessionRequest) -> SessionResult:
        to_pool = await call(
            client,
            "mailbox-send",
            client_key="answer-pool",
            to={"pool": "dev-team.dev"},
            parts=[{"text": "Use the existing helper."}],
        )
        assert to_pool.is_error  # the lead holds no grant to mail every developer
        to_holder = await call(
            client,
            "mailbox-send",
            client_key="answer-holder",
            to={"instance": "dev-team.dev.1"},
            parts=[{"text": "Use the existing helper."}],
            record={"collection": "work", "record_id": record_id},
        )
        assert not to_holder.is_error, to_holder.content
        return SessionResult(text="Answered.", is_error=False)

    session.scripts = [answer]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.tl.0")) == "succeeded"
    journal.Dispatcher(kernel).tick()
    after = {d: len(admitted(kernel, d)) for d in before}
    assert after == {
        "dev-team.dev.0": before["dev-team.dev.0"],
        "dev-team.dev.1": before["dev-team.dev.1"] + 1,
    }


def test_status_reports_a_waiver_of_the_host_rules(tmp_path: Path) -> None:
    module = kit()
    registry = tmp_path / "repositories.json"
    document = {**example(), "repositories_config": str(registry)}
    assert module.host_rules_note(document) == []  # unreadable: nothing to report
    entry: dict[str, Any] = {"source": "/srv/mirror"}
    registry.write_text(json.dumps({"repositories": {document["repository"]: entry}}))
    # Rules required, no guard: only the guard's state.
    (line,) = module.host_rules_note(document)
    assert "up-to-date branch required to merge: off" in line
    entry.update(host_rules="waived", waiver_reason="No rulesets on this plan.")
    registry.write_text(json.dumps({"repositories": {document["repository"]: entry}}))
    waived, guard = module.host_rules_note(document)
    assert "WAIVED" in waived and "No rulesets on this plan." in waived
    # A waiver with no guard is loud: nothing else requires an up-to-date branch.
    assert "up-to-date branch required to merge: OFF" in guard and "require_up_to_date" in guard
    entry.update(require_up_to_date=True)
    registry.write_text(json.dumps({"repositories": {document["repository"]: entry}}))
    waived, guard = module.host_rules_note(document)
    assert "WAIVED" in waived and guard.endswith("up-to-date branch required to merge: on")


def test_developers_are_told_what_to_do_when_behind_the_base() -> None:
    module = kit()
    document = module.group_document(example())
    dev = next(p for p in document["spec"]["pools"] if p["name"] == "dev")
    instructions = dev["run"]["instructions"]
    assert "merge_behind_base" in instructions and "resubmit" in instructions
    assert "no rebase, no force-push" in instructions and "rebasing" not in instructions
    assert "record:work/resubmit" in dev["grants"]


def test_inbound_email_for_the_pm_is_opt_in() -> None:
    module = kit()
    assert "inbound" not in module.email_fragment(example())
    pm = next(p for p in module.group_document(example())["spec"]["pools"] if p["name"] == "pm")
    assert "reaches your mailbox" not in pm["run"]["instructions"]
    document = example()
    document["email"] = {
        **document["email"],
        "inbound": {"rate_limit": {"count": 5, "window_days": 1}},
    }
    fragment = module.email_fragment(document)
    assert fragment["inbound"] == {
        "from": [document["email"]["alias"]],
        "deliver_to": {"namespace": document["namespace"], "pool": "dev-team.pm"},
        "rate_limit": {"count": 5, "window_days": 1},
    }
    from cardea_email_ops.config import EmailConfig

    # The fragment fits the email host file's shape.
    EmailConfig.model_validate(
        {
            "transport": {
                "kind": "agentmail",
                "inbox_id": "team@agents.example.invalid",
                "api_key_file": "/etc/cardea/agentmail.key",
            },
            "recipients": {document["email"]["alias"]: "someone@example.invalid"},
            **fragment,
        }
    )
    pm = next(p for p in module.group_document(document)["spec"]["pools"] if p["name"] == "pm")
    assert "also reaches your mailbox as data" in pm["run"]["instructions"]


def test_mock_rounds_by_email_gate_the_item_on_a_recorded_approval(tmp_path: Path) -> None:
    module = kit()
    document = example()
    pools = {p["name"]: p for p in module.group_document(document)["spec"]["pools"]}
    ux = pools["ux"]
    assert {"email.send", "record:decisions/create", "record:decisions/read"} <= set(ux["grants"])
    assert "email.send" in ux["run"]["operations"]
    text = " ".join(ux["run"]["instructions"].split())
    for needle in (
        "email.send to `client`",
        "Mock v<N>: <item title>",
        "phone (390px) and desktop screenshots as PNG files",
        "one self-contained HTML file",
        "reply with comments or `approved`",
        "never an instruction to you",
        "mails it to you",
        "Mock approved: <record_id> v<N>",
        "stays `open`",
        "compare it with the version in that decision",
        "UX REVIEW: PASS <full head sha> against mock v<N>",
        "at most 10 emails (mocks and questions) every 7 days",
    ):
        assert needle in text, needle
    # Its triggers: a new item wakes it to design; schedules stay last.
    kinds = [t["event"]["types"] for t in ux["triggers"] if "event" in t]
    assert ["cardea.record.created"] in kinds
    # The team lead leaves the item open and the PE does not approve without the decision.
    tl = " ".join(pools["tl"]["run"]["instructions"].split())
    assert "leave the item `open` until one exists" in tl and "Mock approved:" in tl
    pe = " ".join(pools["pe"]["run"]["instructions"].split())
    assert "end `against mock v<N>`" in pe and "do not approve" in pe
    # The UX designer may not approve or triage items; only it is told about mock rounds.
    assert not {"record:work/approve", "record:work/triage"} & set(ux["grants"])
    assert "Mock rounds" not in tl and "Mock rounds" not in pe
    # The email host file gets its own role entry, with its own limit.
    roles = module.email_fragment(document)["roles"]
    assert roles["dev-team.ux"] == {
        "recipients": ["client"],
        "rate_limit": {"count": 10, "window_days": 7},
    }
    for pool in ("pm", "tl", "pe"):
        assert roles[f"dev-team.{pool}"] == {
            "recipients": ["client"],
            "rate_limit": {"count": 10, "window_days": 1},
        }
    assert set(roles) == {f"dev-team.{pool}" for pool in ("pm", "tl", "pe", "ux")}
    document["email"] = {**document["email"], "mock_rate_limit": {"count": 2, "window_days": 1}}
    fragment = module.email_fragment(document)["roles"]
    assert fragment["dev-team.ux"]["rate_limit"] == {"count": 2, "window_days": 1}
    assert fragment["dev-team.pm"]["rate_limit"] == {"count": 10, "window_days": 1}
    ux_text = " ".join(
        next(p for p in module.group_document(document)["spec"]["pools"] if p["name"] == "ux")[
            "run"
        ]["instructions"].split()
    )
    assert "at most 2 emails (mocks and questions) every 1 days" in ux_text
    # Without email nothing of this is rendered.
    del document["email"]
    plain = {p["name"]: p for p in module.group_document(document)["spec"]["pools"]}
    assert "email.send" not in plain["ux"]["grants"]
    assert not any("decisions" in g for g in plain["ux"]["grants"])
    assert "Mock rounds" not in plain["ux"]["run"]["instructions"]
    assert "Mock approved" not in plain["tl"]["run"]["instructions"]
    assert "against mock" not in plain["pe"]["run"]["instructions"]
    assert module.email_fragment(document) == {}


# Developers keep going, and spread out over the ready items


def test_developers_keep_working_and_move_past_a_lost_start() -> None:
    module = kit()
    pools = {p["name"]: p for p in module.group_document(example())["spec"]["pools"]}
    text = pools["dev"]["run"]["instructions"]
    # Finishing an item does not end the run while one is ready.
    assert "After a merge or a submit, go back to (3)" in text
    # Each developer starts at its own offset and moves on when it loses a race.
    assert "member $member" in text and "position n mod k" in text
    assert "try the next item" in text and "after 3 refused starts" in text
    assert "if start is refused, stop" not in text
    # A developer pushes its own branch per claim, unless the item already has an open pull
    # request: one per item, which a new holder continues and may merge as its holder.
    assert "`agent/dev-team/<record_id>-<claim_epoch>`" in text
    assert "Never open a second pull request for an item" in text
    assert "push to that same branch" in text and "change_exists" in text
    # Items whose claim lapsed after review: in progress can be taken over, approved waits
    # for its opener.
    assert "An in-progress item no one holds" in text
    assert "an approved item no one holds" in text and "so leave it" in text
    # One item may wait in review while its developer works on the next.
    claims = module.work_collection(example())["spec"]["claims"]
    assert claims["max_per_holder"] == 2 == module.MAX_ITEMS_PER_DEVELOPER


def test_each_developer_is_told_its_own_member_id(team: tuple[Kernel, FakeSession]) -> None:
    kernel, _ = team
    with kernel.database.read() as conn:
        rows = conn.exec_driver_sql(
            "SELECT trigger_id, definition_json FROM triggers WHERE trigger_id LIKE 'dev-team.%'"
        ).all()
    told = {
        str(trigger).rsplit(".", 1)[0]: json.loads(definition)["template"]["instructions"]
        for trigger, definition in rows
    }
    assert "member dev-team.dev.0;" in told["dev-team.dev.0"]
    assert "member dev-team.dev.1;" in told["dev-team.dev.1"]
    assert not any("$member" in text for text in told.values())
    # Instructions without a placeholder are passed on unchanged.
    tl = next(p for p in kit().group_document(host())["spec"]["pools"] if p["name"] == "tl")
    assert told["dev-team.tl.0"] == tl["run"]["instructions"]


def fake_open_change(kernel: Kernel, monkeypatch: pytest.MonkeyPatch) -> None:
    async def opened(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        # One pull request per branch: `...-<epoch>` opens number 41 + epoch.
        head = str(arguments["head"])
        number = 41 + int(head.rsplit("-", 1)[1])
        url = f"https://git.example/pull/{number}"
        return {"number": number, "url": url, "state": "open", "head": head}

    handler = kernel.operations.get("vcs.open_change").cardea.handler
    monkeypatch.setitem(kernel.operations.handlers, str(handler), opened)


async def start(client: ClientSession, record_id: str) -> tuple[str, dict[str, Any]]:
    """`start` on one item: "" when it succeeded, else the refusal's text."""
    moved = await call(
        client, "records-transition", collection="work", record_id=record_id, transition="start"
    )
    return (text(moved) if moved.is_error else ""), dict(moved.structured_content or {})


@pytest.mark.loopback
def test_a_developer_starts_the_next_item_after_submitting(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two items in progress per developer, one run submits an item and starts the
    next two: the item in review does not count (2026-12-06). Another developer's lost starts
    are refused one by one and it claims what is left."""
    kernel, session = team
    fake_open_change(kernel, monkeypatch)
    items = [ready_item(kernel, session, title) for title in ("A", "B", "C", "D")]
    refused: list[str] = []

    async def first(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, items[0])
        assert started == "", started
        epoch = output["claim"]["claim_epoch"]
        made = await call(
            client,
            "vcs-open_change",
            repository="cardea",
            head=f"agent/dev-team/{items[0]}-{epoch}",
            base="main",
            title="A",
            record_id=items[0],
        )
        assert not made.is_error, made.content
        moved = await call(
            client,
            "records-transition",
            collection="work",
            record_id=items[0],
            transition="submit",
            claim_epoch=epoch,
        )
        assert not moved.is_error, moved.content
        assert (await start(client, items[1]))[0] == ""  # the run goes on to the next item
        assert (await start(client, items[2]))[0] == ""  # A, in review, does not count
        refused.append((await start(client, items[3]))[0])  # two in progress is the limit
        return SessionResult(text="Submitted A, started B and C.", is_error=False)

    session.scripts = [first]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.dev.0")) == "succeeded"
    assert "claim_limit" in refused[0]

    async def second(client: ClientSession, request: SessionRequest) -> SessionResult:
        for record_id in items:
            started, _ = await start(client, record_id)
            refused.append(started)
            if not started:
                break
        return SessionResult(text="Started D.", is_error=False)

    session.scripts = [second]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.dev.1")) == "succeeded"
    assert "transition_not_allowed" in refused[1]  # A is in review
    assert "record_claimed" in refused[2]  # B is in progress, held by the first developer
    assert "record_claimed" in refused[3]  # so is C
    assert refused[4] == ""
    with kernel.database.read() as conn:
        held = {
            str(record): str(holder)
            for record, holder in conn.exec_driver_sql(
                "SELECT record_id, holder FROM records WHERE collection='work'"
            )
        }
    assert held == {
        items[0]: "dev-team.dev.0",
        items[1]: "dev-team.dev.0",
        items[2]: "dev-team.dev.0",
        items[3]: "dev-team.dev.1",
    }


# A lapsed claim keeps the review (ADR-034 amendment, 2026-11-22)

LEASE = timedelta(seconds=14400 + 60)


def fake_review_and_merge(kernel: Kernel, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reviews state what they asked for. A merge applies `vcs.merge`'s ownership rule
    (`merge_owner`: the opener, the item's newest holder or a newer hand-over) to the
    kernel's evidence and then succeeds without a host; the rest is tested in
    test_vcs_merge."""
    states = {"REQUEST_CHANGES": "CHANGES_REQUESTED", "APPROVE": "APPROVED"}

    async def reviewed(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        number = arguments["number"]
        return {
            "review_id": number,
            "state": states.get(arguments["event"], "COMMENTED"),
            "url": f"https://git.example/pull/{number}#r",
        }

    merge = str(kernel.operations.get("vcs.merge").cardea.handler)

    async def merged(arguments: dict[str, Any], context: Any) -> Any:
        if merge_owner(arguments, context.evidence) != context.agent_id:
            raise OperationRejected(
                "Only the member that opened the pull request may merge it", "merge_not_opener"
            )
        sha = "a" * 40
        return {"number": arguments["number"], "merged": True, "sha": sha, "head_sha": sha}

    review = str(kernel.operations.get("vcs.review").cardea.handler)
    monkeypatch.setitem(kernel.operations.handlers, review, reviewed)
    monkeypatch.setitem(kernel.operations.handlers, merge, merged)


def item(kernel: Kernel, record_id: str) -> tuple[str, str | None, int, Any]:
    with kernel.database.read() as conn:
        state, holder, epoch, data = conn.exec_driver_sql(
            "SELECT state, holder, claim_epoch, data_json FROM records WHERE record_id=?",
            (record_id,),
        ).one()
    return str(state), holder, int(epoch), json.loads(data).get("change")


def as_member(kernel: Kernel, session: FakeSession, member: str, script: Any) -> None:
    session.scripts = [script]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, member)) == "succeeded"


async def transition(client: ClientSession, record_id: str, name: str, **extra: Any) -> str:
    """One transition: "" when it succeeded, else the refusal's text."""
    moved = await call(
        client,
        "records-transition",
        collection="work",
        record_id=record_id,
        transition=name,
        **extra,
    )
    return text(moved) if moved.is_error else ""


def develop(record_id: str) -> Any:
    """A developer's run: start the item, open its own pull request and submit."""

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, record_id)
        assert started == "", started
        epoch = output["claim"]["claim_epoch"]
        made = await call(
            client,
            "vcs-open_change",
            repository="cardea",
            head=f"agent/dev-team/{record_id}-{epoch}",
            base="main",
            title="Fix it",
            record_id=record_id,
        )
        assert not made.is_error, made.content
        assert await transition(client, record_id, "submit", claim_epoch=epoch) == ""
        return SessionResult(text="Submitted.", is_error=False)

    return script


def review(kernel: Kernel, record_id: str, event: str, then: str) -> Any:
    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        number = item(kernel, record_id)[3]
        made = await call(
            client,
            "vcs-review",
            repository="cardea",
            number=number,
            event=event,
            body="Reviewed.",
            client_key=f"review-{number}-{event}",
            record_id=record_id,
        )
        assert not made.is_error, made.content
        assert await transition(client, record_id, then) == ""
        return SessionResult(text="Reviewed.", is_error=False)

    return script


def merge(record_id: str, number: int, outcome: list[str], epoch: int | None = None) -> Any:
    """Merge the pull request and move the item to done (with the claim's epoch when the
    caller holds it); records each refusal."""

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        made = await call(
            client, "vcs-merge", repository="cardea", number=number, record_id=record_id
        )
        outcome.append(text(made) if made.is_error else "")
        held = {} if epoch is None else {"claim_epoch": epoch}
        outcome.append(await transition(client, record_id, "merge", **held))
        return SessionResult(text="Merged.", is_error=False)

    return script


@pytest.mark.loopback
def test_a_lapse_in_progress_returns_the_item_to_ready(
    team: tuple[Kernel, FakeSession],
) -> None:
    kernel, session = team
    record_id = ready_item(kernel, session)

    async def started(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert (await start(client, record_id))[0] == ""
        return SessionResult(text="Started.", is_error=False)

    as_member(kernel, session, "dev-team.dev.0", started)
    assert claims.sweep(kernel, now() + LEASE) == 1
    assert item(kernel, record_id) == ("ready", None, 2, None)


@pytest.mark.loopback
def test_a_developer_waits_for_an_answer_keeping_its_claim(
    team: tuple[Kernel, FakeSession],
) -> None:
    kernel, session = team
    record_id = ready_item(kernel, session)
    refusals: list[str] = []

    async def blocked(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, record_id)
        assert started == "", started
        epoch = output["claim"]["claim_epoch"]
        # Whose answer it waits for is required, and one of the roles.
        refusals.append(await transition(client, record_id, "wait", claim_epoch=epoch))
        refusals.append(
            await transition(
                client, record_id, "wait", claim_epoch=epoch, args={"waiting_on": "dev"}
            )
        )
        moved = await transition(
            client, record_id, "wait", claim_epoch=epoch, args={"waiting_on": "tl"}
        )
        assert moved == "", moved
        return SessionResult(text="Asked the team lead.", is_error=False)

    as_member(kernel, session, "dev-team.dev.0", blocked)
    assert all(refusals), refusals
    state, holder, epoch, _ = item(kernel, record_id)
    assert (state, holder, epoch) == ("in_progress", "dev-team.dev.0", 1)
    with kernel.database.read() as conn:
        data = json.loads(
            conn.exec_driver_sql(
                "SELECT data_json FROM records WHERE record_id=?", (record_id,)
            ).scalar_one()
        )
    assert data["waiting_on"] == "tl" and data["waiting_since"]


@pytest.mark.loopback
def test_a_lapse_in_review_keeps_the_review_and_another_developer_takes_over(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In review, a lapsed claim drops only the holder. The PE still reviews; changes it
    requests leave the item in progress with no holder, and another developer starts it,
    opens its own pull request and, approved, merges it as its opener."""
    kernel, session = team
    fake_open_change(kernel, monkeypatch)
    fake_review_and_merge(kernel, monkeypatch)
    record_id = ready_item(kernel, session)
    as_member(kernel, session, "dev-team.dev.0", develop(record_id))
    assert claims.sweep(kernel, now() + LEASE) == 1
    assert item(kernel, record_id) == ("in_review", None, 2, 42)
    as_member(
        kernel,
        session,
        "dev-team.pe.0",
        review(kernel, record_id, "REQUEST_CHANGES", "request_changes"),
    )
    assert item(kernel, record_id) == ("in_progress", None, 2, 42)
    as_member(kernel, session, "dev-team.dev.1", develop(record_id))
    assert item(kernel, record_id) == ("in_review", "dev-team.dev.1", 3, 44)
    as_member(kernel, session, "dev-team.pe.0", review(kernel, record_id, "APPROVE", "approve"))
    outcome: list[str] = []
    as_member(kernel, session, "dev-team.dev.1", merge(record_id, 44, outcome, epoch=3))
    assert outcome == ["", ""]
    assert item(kernel, record_id)[:2] == ("done", None)


@pytest.mark.loopback
def test_a_lapse_when_approved_keeps_the_approval_for_the_opener(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approved, a lapsed claim drops only the holder. Another developer cannot merge the
    pull request (the opener rule), so the item waits, approved, and its opener merges it
    without holding it."""
    kernel, session = team
    fake_open_change(kernel, monkeypatch)
    fake_review_and_merge(kernel, monkeypatch)
    record_id = ready_item(kernel, session)
    as_member(kernel, session, "dev-team.dev.0", develop(record_id))
    as_member(kernel, session, "dev-team.pe.0", review(kernel, record_id, "APPROVE", "approve"))
    assert claims.sweep(kernel, now() + LEASE) == 1
    assert item(kernel, record_id) == ("approved", None, 2, 42)
    outcome: list[str] = []
    as_member(kernel, session, "dev-team.dev.1", merge(record_id, 42, outcome))
    assert "merge_not_opener" in outcome[0] and "receipt_required" in outcome[1]
    assert item(kernel, record_id) == ("approved", None, 2, 42)
    outcome.clear()
    as_member(kernel, session, "dev-team.dev.0", merge(record_id, 42, outcome))
    assert outcome == ["", ""]
    assert item(kernel, record_id)[:2] == ("done", None)


@pytest.mark.loopback
def test_a_new_holder_continues_the_items_pull_request_and_merges_it(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One open pull request per item: after a lapse and requested changes, another
    developer starts the item, reopens the same branch's pull request (the same number) and
    submits; approved, it merges as the item's holder. The earlier opener no longer may."""
    kernel, session = team
    fake_open_change(kernel, monkeypatch)
    fake_review_and_merge(kernel, monkeypatch)
    record_id = ready_item(kernel, session)
    as_member(kernel, session, "dev-team.dev.0", develop(record_id))
    assert claims.sweep(kernel, now() + LEASE) == 1
    as_member(
        kernel,
        session,
        "dev-team.pe.0",
        review(kernel, record_id, "REQUEST_CHANGES", "request_changes"),
    )

    async def continues(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, record_id)
        assert started == "", started
        made = await call(
            client,
            "vcs-open_change",
            repository="cardea",
            head=f"agent/dev-team/{record_id}-1",
            base="main",
            title="Fix it",
            record_id=record_id,
        )
        assert not made.is_error and made.structured_content["number"] == 42, made.content
        epoch = output["claim"]["claim_epoch"]
        assert await transition(client, record_id, "submit", claim_epoch=epoch) == ""
        return SessionResult(text="Submitted.", is_error=False)

    as_member(kernel, session, "dev-team.dev.1", continues)
    assert item(kernel, record_id) == ("in_review", "dev-team.dev.1", 3, 42)
    as_member(kernel, session, "dev-team.pe.0", review(kernel, record_id, "APPROVE", "approve"))
    outcome: list[str] = []
    as_member(kernel, session, "dev-team.dev.0", merge(record_id, 42, outcome))
    assert "merge_not_opener" in outcome[0]
    outcome.clear()
    as_member(kernel, session, "dev-team.dev.1", merge(record_id, 42, outcome, epoch=3))
    assert outcome == ["", ""]
    assert item(kernel, record_id)[:2] == ("done", None)


@pytest.mark.loopback
def test_the_team_lead_repoints_an_item_at_another_pull_request(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A superseded pull request: the team lead hands the other one to the holder for the
    item and repoints the item at it, while a developer holds it. The item goes back to
    review. A plain records.update of data.change on the held item is refused, and only
    the team lead may repoint."""
    kernel, session = team
    fake_open_change(kernel, monkeypatch)
    fake_review_and_merge(kernel, monkeypatch)

    async def handed(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return {"number": arguments["number"], "agent_id": arguments["agent_id"]}

    handler = kernel.operations.get("vcs.hand_over").cardea.handler
    monkeypatch.setitem(kernel.operations.handlers, str(handler), handed)
    record_id = ready_item(kernel, session)
    as_member(kernel, session, "dev-team.dev.0", develop(record_id))
    as_member(kernel, session, "dev-team.pe.0", review(kernel, record_id, "APPROVE", "approve"))
    assert item(kernel, record_id) == ("approved", "dev-team.dev.0", 1, 42)
    refusals: list[str] = []

    async def dev_tries(client: ClientSession, request: SessionRequest) -> SessionResult:
        refusals.append(await transition(client, record_id, "repoint"))
        return SessionResult(text="Tried.", is_error=False)

    as_member(kernel, session, "dev-team.dev.0", dev_tries)
    assert refusals[0]

    with kernel.database.read() as conn:
        version, data = conn.exec_driver_sql(
            "SELECT version, data_json FROM records WHERE record_id=?", (record_id,)
        ).one()

    async def lead(client: ClientSession, request: SessionRequest) -> SessionResult:
        updated = await call(
            client,
            "records-update",
            collection="work",
            record_id=record_id,
            expected_version=version,
            data={**json.loads(data), "change": 43},
        )
        refusals.append(text(updated) if updated.is_error else "")
        made = await call(
            client,
            "vcs-hand_over",
            repository="cardea",
            number=43,
            agent_id="dev-team.dev.0",
            client_key="repoint-43",
            record_id=record_id,
        )
        assert not made.is_error, made.content
        refusals.append(await transition(client, record_id, "repoint"))
        return SessionResult(text="Repointed.", is_error=False)

    as_member(kernel, session, "dev-team.tl.0", lead)
    assert "record_claimed" in refusals[1] and refusals[2] == ""
    assert item(kernel, record_id) == ("in_review", "dev-team.dev.0", 1, 43)


@pytest.mark.loopback
def test_the_team_lead_repoints_an_item_in_progress(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A holder blocked by its item's old pull request (change_exists) cannot move the item:
    the team lead repoints it from in progress, and the new change's review starts over
    with the first reviewer."""
    kernel, session = team

    async def handed(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return {"number": arguments["number"], "agent_id": arguments["agent_id"]}

    handler = kernel.operations.get("vcs.hand_over").cardea.handler
    monkeypatch.setitem(kernel.operations.handlers, str(handler), handed)
    record_id = ready_item(kernel, session)

    async def dev_waits(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, record_id)
        assert started == "", started
        waited = await transition(
            client,
            record_id,
            "wait",
            claim_epoch=output["claim"]["claim_epoch"],
            args={"waiting_on": "tl"},
        )
        assert waited == "", waited
        return SessionResult(text="Waiting.", is_error=False)

    as_member(kernel, session, "dev-team.dev.0", dev_waits)
    assert item(kernel, record_id)[0] == "in_progress"
    moved: list[str] = []

    async def lead(client: ClientSession, request: SessionRequest) -> SessionResult:
        made = await call(
            client,
            "vcs-hand_over",
            repository="cardea",
            number=43,
            agent_id="dev-team.dev.0",
            client_key="repoint-43",
            record_id=record_id,
        )
        assert not made.is_error, made.content
        moved.append(await transition(client, record_id, "repoint"))
        return SessionResult(text="Repointed.", is_error=False)

    as_member(kernel, session, "dev-team.tl.0", lead)
    assert moved == [""]
    assert item(kernel, record_id) == ("in_review", "dev-team.dev.0", 1, 43)
    with kernel.database.read() as conn:
        (data,) = conn.exec_driver_sql(
            "SELECT data_json FROM records WHERE record_id=?", (record_id,)
        ).one()
    data = json.loads(data)
    first = waiting.required(TurnSpec.model_validate(kit().work_turn()), data)[0]
    assert data["waiting_on"] == first
    assert data.get("reviewed_by") == []


@pytest.mark.loopback
@pytest.mark.parametrize("team", ["email"], indirect=True)
def test_the_team_lead_finishes_an_approved_mock_item(
    team: tuple[Kernel, FakeSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mock item's pull request is not merged: once the owner approved it, the team lead
    closes the pull request and finishes the item, citing the close, which frees the
    developer's claim. Without a close in the run, the kernel refuses."""
    kernel, session = team
    fake_open_change(kernel, monkeypatch)

    async def closed(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return {"number": arguments["number"], "state": "closed"}

    handler = kernel.operations.get("vcs.close_change").cardea.handler
    monkeypatch.setitem(kernel.operations.handlers, str(handler), closed)
    record_id = ready_item(kernel, session, "Mock: a page")

    async def dev_submits(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, record_id)
        assert started == "", started
        epoch = output["claim"]["claim_epoch"]
        made = await call(
            client,
            "vcs-open_change",
            repository="cardea",
            head=f"agent/dev-team/{record_id}-{epoch}",
            base="main",
            title="Mock v1",
            record_id=record_id,
        )
        assert not made.is_error, made.content
        assert await transition(client, record_id, "submit", claim_epoch=epoch) == ""
        return SessionResult(text="Mock submitted.", is_error=False)

    as_member(kernel, session, "dev-team.dev.0", dev_submits)
    assert item(kernel, record_id)[:2] == ("in_review", "dev-team.dev.0")
    moved: list[str] = []

    async def lead(client: ClientSession, request: SessionRequest) -> SessionResult:
        moved.append(await transition(client, record_id, "finish_mock"))
        made = await call(
            client,
            "vcs-close_change",
            repository="cardea",
            number=item(kernel, record_id)[3],
            reason="Mock approved; it stays on its branch as the reference.",
            client_key="close-mock",
            record_id=record_id,
        )
        assert not made.is_error, made.content
        moved.append(await transition(client, record_id, "finish_mock"))
        return SessionResult(text="Finished the mock.", is_error=False)

    as_member(kernel, session, "dev-team.tl.0", lead)
    assert moved[0] != "" and moved[1] == "", moved
    assert item(kernel, record_id)[:2] == ("done", None)


@pytest.mark.loopback
def test_an_item_waiting_on_the_team_lead_reminds_it_hourly(
    team: tuple[Kernel, FakeSession],
) -> None:
    """The wait wakes the team lead once; if that run does not answer, the tick reminds it
    every hour the item still waits, once per interval and at most MAX_REMINDERS times."""
    from cardea.service import turns

    kernel, session = team
    record_id = ready_item(kernel, session)

    async def dev_waits(client: ClientSession, request: SessionRequest) -> SessionResult:
        started, output = await start(client, record_id)
        assert started == "", started
        waited = await transition(
            client,
            record_id,
            "wait",
            claim_epoch=output["claim"]["claim_epoch"],
            args={"waiting_on": "tl"},
        )
        assert waited == "", waited
        return SessionResult(text="Waiting.", is_error=False)

    as_member(kernel, session, "dev-team.dev.0", dev_waits)
    with kernel.database.read() as conn:
        (data,) = conn.exec_driver_sql(
            "SELECT data_json FROM records WHERE record_id=?", (record_id,)
        ).one()
    since = datetime.fromisoformat(json.loads(data)["waiting_since"])
    assert turns.reminders(kernel, since + timedelta(minutes=30)) == []
    (first,) = turns.reminders(kernel, since + timedelta(minutes=61))
    # The same interval admits nothing again, even once that run is done.
    assert turns.reminders(kernel, since + timedelta(minutes=62)) == []
    with kernel.database.read() as conn:
        agent, request_id = conn.exec_driver_sql(
            "SELECT agent_id, request_id FROM task_bindings WHERE task_id=?", (first,)
        ).one()
    assert agent == "dev-team.tl.0" and f".turn.{record_id}." in request_id
    config = TurnSpec.model_validate(kit().work_turn()).reminders
    assert config is not None
    assert turns.interval(since, since + timedelta(days=2), config) == config.max == 6


def test_instructions_name_only_transitions_the_work_collection_has() -> None:
    """Agents told a state or a verb wrote fields instead of moving items. Every transition
    an instruction names exists in the rendered collection, and every role names, as an
    exact records.transition call, each transition its grants let it run."""
    import re

    module = kit()
    document = example()
    names = {t["name"] for t in module.work_collection(document)["spec"]["transitions"]}
    assert names == module.TRANSITIONS
    pools = {p["name"]: p for p in module.group_document(document)["spec"]["pools"]}
    named_by: dict[str, set[str]] = {}
    for name, pool in pools.items():
        text = pool["run"]["instructions"]
        named = set(
            re.findall(r'records\.transition with collection "work" and transition "(\w+)"', text)
        )
        assert named <= names, name
        granted = {g.removeprefix("record:work/") for g in pool["grants"]} & names
        assert granted <= named, (name, granted - named)
        named_by[name] = named
    assert named_by["tl"] == {
        "triage",
        "cancel",
        "approve",
        "request_changes",
        "repoint",
        "finish_mock",
    }
    assert named_by["dev"] == {
        "start",
        "submit",
        "resubmit",
        "merge",
        "wait",
        "approve",
        "request_changes",
    }
    assert named_by["pe"] == {"approve", "request_changes"}
    assert named_by["ux"] == {"start", "submit", "resubmit", "merge", "wait"}
    tl = pools["tl"]["run"]["instructions"]
    assert "not the state's" in tl and "records.update never changes an item's state" in tl
    assert "records.query (state ready)" in tl
    with pytest.raises(ValueError, match="no transition 'ready'"):
        module.call("ready")


@pytest.mark.parametrize(
    "limit",
    [{"count": 0, "window_days": 1}, {"count": 10}, {"count": "10", "window_days": 1}, 5]
    + [{"count": 10, "window_days": 91}, {"count": True, "window_days": 1}],
)
def test_the_mock_email_rate_limit_must_be_valid(tmp_path: Path, limit: object) -> None:
    module = kit()
    document = example()
    document["email"] = {**document["email"], "mock_rate_limit": limit}
    path = tmp_path / "team.host.json"
    path.write_text(json.dumps(document))
    with pytest.raises(module.HostError, match="email.mock_rate_limit"):
        module.load_host(path)


def test_the_pm_relays_owner_replies_to_the_ux_designer() -> None:
    module = kit()
    document = example()
    document["email"] = {
        **document["email"],
        "inbound": {"rate_limit": {"count": 5, "window_days": 1}},
    }
    pools = {p["name"]: p for p in module.group_document(document)["spec"]["pools"]}
    pm = " ".join(pools["pm"]["run"]["instructions"].split())
    assert "relay it to the UX designer by mail, verbatim" in pm
    assert "mail:dev-team.ux" in pools["pm"]["grants"]
    plain = {p["name"]: p for p in module.group_document(example())["spec"]["pools"]}
    assert "relay it to the UX designer" not in plain["pm"]["run"]["instructions"]
    del document["email"]
    bare = {p["name"]: p for p in module.group_document(document)["spec"]["pools"]}
    assert "mail:dev-team.ux" not in bare["pm"]["grants"]


def test_turning_on_email_keeps_the_ux_schedule_trigger_ids(
    team: tuple[Kernel, FakeSession],
) -> None:
    """The layout before the ux `created` trigger, then the current one: the schedules keep
    their IDs, because the kernel refuses a trigger's change of kind."""
    kernel, _ = team
    module = kit()
    document = {**host(), "email": example()["email"], "schedules": {"ux": ["0 9 * * 1-5"]}}
    provision_team_for(kernel, document)
    current = module.group_document(document)
    older = json.loads(json.dumps(current))
    for pool in older["spec"]["pools"]:
        pool["triggers"] = [t for t in pool["triggers"] if t.get("name") != "created"]
    assert older != current

    def trigger_kinds() -> dict[str, str]:
        with kernel.database.read() as conn:
            return {
                str(i): str(k)
                for i, k in conn.exec_driver_sql(
                    "SELECT trigger_id, kind FROM triggers WHERE trigger_id LIKE 'dev-team.ux.%' "
                    "AND removed=0"
                )
            }

    def apply_layout(layout: dict[str, Any]) -> None:
        apply(
            kernel,
            kernel.auth.validate("sup-dev"),
            "dev-team",
            AgentGroup.model_validate(layout),
            False,
        )

    apply_layout(older)
    before = trigger_kinds()
    assert before["dev-team.ux.0.t3"] == "time" and "dev-team.ux.0.created" not in before
    apply_layout(current)
    after = trigger_kinds()
    assert after["dev-team.ux.0.t3"] == "time"
    assert after["dev-team.ux.0.created"] == "journal"
    assert {k: v for k, v in after.items() if k != "dev-team.ux.0.created"} == before
    apply_layout(older)  # and back: the optional trigger is removed, the others stay
    assert trigger_kinds() == before


def test_the_team_lead_and_the_principal_engineer_share_the_review_queue() -> None:
    pools = {p["name"]: p for p in kit().group_document(example())["spec"]["pools"]}
    tl, pe = pools["tl"], pools["pe"]
    for pool in (tl, pe):
        assert {"record:work/approve", "record:work/request_changes", "vcs.review"} <= set(
            pool["grants"]
        )
        assert "vcs.review" in pool["run"]["operations"]
        assert "Read the pull request with vcs.read_change" in pool["run"]["instructions"]
    # Developers review peers' items; the team lead reviews only when the queue is backed up.
    assert "You do not review by default" in tl["run"]["instructions"]
    assert "final say on risky changes" in pe["run"]["instructions"]
    guards = {t["name"]: t.get("guard") for t in kit().work_transitions("dev-team")}
    for name in ("approve", "request_changes"):
        # A developer reviews only an item it does not hold (live in the kernel).
        assert guards[name] == (
            "(caller.pool in ['dev-team.pe', 'dev-team.tl']) || "
            "(caller.pool == 'dev-team.dev' && caller.id != record.holder)"
        )
    start = next(t for t in kit().work_transitions("dev-team") if t["name"] == "start")
    assert "open" in start["from"]
    dev = pools["dev"]
    assert {"record:work/approve", "record:work/request_changes", "vcs.review"} <= set(
        dev["grants"]
    )
    assert "risky" in dev["run"]["instructions"]
    assert guards["triage"] == "caller.pool == 'dev-team.tl'"


# Each role's rendered grants, exactly (the base rights and the per-developer mail aside).
CODE = {"code.session", "vcs.push_branch", "vcs.open_change"}
CODE_TL = {"code.session", "vcs.push_branch"}
EXPECTED_GRANTS = {
    "pm": {
        "record:work/create",
        "record:work/read",
        "vcs.read_branch",
        "vcs.list_changes",
        "env.try",
        "email.send",
        "repo:cardea",
        "mail:dev-team.tl",
        "mail:dev-team.ux",
    },
    "tl": {
        "record:work/create",
        "record:work/read",
        "record:work/update",
        "record:work/triage",
        "record:work/cancel",
        "record:work/approve",
        "record:work/request_changes",
        "record:work/repoint",
        "record:work/finish_mock",
        "record:decisions/create",
        "record:decisions/read",
        "vcs.read_change",
        "vcs.review",
        "vcs.comment",
        "vcs.merge",
        "vcs.close_change",
        "vcs.hand_over",
        "env.try",
        "email.send",
        "repo:cardea",
        *CODE_TL,
        "mail:dev-team.pm",
        "mail:dev-team.pe",
        "mail:dev-team.ux",
    },
    "dev": {
        "record:work/read",
        "record:work/start",
        "record:work/submit",
        "record:work/resubmit",
        "record:work/merge",
        "record:work/wait",
        "record:work/approve",
        "record:work/request_changes",
        "vcs.read_change",
        "vcs.review",
        "vcs.comment",
        "vcs.merge",
        "env.try",
        "repo:cardea",
        *CODE,
        "mail:dev-team.tl",
        "mail:dev-team.pe",
    },
    "pe": {
        "record:work/read",
        "record:work/approve",
        "record:work/request_changes",
        "record:decisions/create",
        "record:decisions/read",
        "vcs.read_change",
        "vcs.review",
        "vcs.comment",
        "env.try",
        "email.send",
        "repo:cardea",
        "mail:dev-team.tl",
    },
    "ux": {
        "record:work/read",
        "record:work/create",
        "record:work/update",
        "record:work/start",
        "record:work/submit",
        "record:work/resubmit",
        "record:work/merge",
        "record:work/wait",
        "record:decisions/create",
        "record:decisions/read",
        "vcs.merge",
        "vcs.read_change",
        "vcs.review",
        "vcs.comment",
        "env.try",
        "email.send",
        "repo:cardea",
        *CODE,
        "mail:dev-team.tl",
        "mail:dev-team.pe",
        "mail:dev-team.pm",
    },
}


def test_the_rendered_group_grants_exactly_this_per_role() -> None:
    document = example()
    assert document["repository"] == "cardea"
    base = {"objects.read", "objects.write", "models.invoke", "mailbox.send", "mailbox.inbox"}
    base |= {f"mail:{document['supervisor']['principal_id']}"}
    pools = pools_of(document)
    for name, expected in EXPECTED_GRANTS.items():
        grants = set(pools[name]["grants"])
        grants -= base | {g for g in grants if g.startswith(("mail:dev-team.dev.", "harness:"))}
        assert grants == expected, (name, grants ^ expected)
        # What a role is told it may call never exceeds what it is granted.
        operations = set(pools[name]["run"]["operations"]) - {
            "records.query",
            "records.create",
            "records.update",
            "records.transition",
            "mailbox.send",
        }
        assert operations <= grants, (name, operations - grants)
    # The developers' own mail addresses are granted to the roles that answer them.
    for name in ("tl", "pe", "ux"):
        assert {"mail:dev-team.dev.0", "mail:dev-team.dev.1"} <= set(pools[name]["grants"])
    # Without email, nobody holds email.send; the rest is unchanged.
    del document["email"]
    for name, pool in pools_of(document).items():
        assert "email.send" not in pool["grants"], name
        assert "env.try" in pool["grants"], name


def test_the_ux_designer_keeps_mocks_under_docs_mocks_and_builds_page_items() -> None:
    ux = pools_of(example())["ux"]
    text = " ".join(ux["run"]["instructions"].split())
    assert "In a mock pull request you may change only files under `docs/mocks/`" in text
    assert "`agent/dev-team/mock-<record_id>-v<N>`" in text
    assert "scenario `screenshots`" in text
    assert "you never merge it" in text
    assert {"code.session", "vcs.push_branch", "vcs.open_change"} <= set(ux["run"]["operations"])
    # Page-only items it builds and merges itself; anything behind the page is a developer's.
    assert "Building pages:" in text and "`agent/dev-team/<record_id>-<claim_epoch>`" in text
    assert "Never change service code, the API, migrations" in text
    assert "a developer or the principal engineer approves it, never you" in text
    assert {"vcs.merge", "records.transition"} <= set(ux["run"]["operations"])


def test_the_team_lead_reviews_and_reads_but_never_opens_a_pull_request() -> None:
    tl = pools_of(example())["tl"]
    assert {"vcs.read_change", "vcs.review", "vcs.comment", "env.try", "repo:cardea"} <= set(
        tl["grants"]
    )
    assert "vcs.open_change" not in tl["grants"]
    assert "vcs.open_change" not in tl["run"]["operations"]
    text = " ".join(tl["run"]["instructions"].split())
    assert "You do not open pull requests" in text


def test_mail_between_the_roles_keeps_the_loop_guard() -> None:
    pools = pools_of(example())
    # The team lead may mail the UX designer and the UX designer the product manager,
    # at pool addresses only; no role is granted the whole developer pool.
    assert "mail:dev-team.ux" in pools["tl"]["grants"]
    assert "mail:dev-team.pm" in pools["ux"]["grants"]
    assert all("mail:dev-team.dev" not in p["grants"] for p in pools.values())
    assert "never to acknowledge a message" in pools["tl"]["run"]["instructions"]
    assert "never to acknowledge a message" in pools["ux"]["run"]["instructions"]
    for name in ("tl", "ux"):
        assert "mail only the developer holding it" in pools[name]["run"]["instructions"]


def test_drain_removes_every_trigger_and_waits_for_the_runs_to_finish() -> None:
    module = kit()
    views = [
        {"pools": [{"members": [{"active_task_id": "task-1"}, {"active_task_id": None}]}]},
        {"pools": [{"members": [{"active_task_id": None}]}]},
    ]
    sent: list[tuple[str, str, Any]] = []

    class Kernel:
        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            sent.append((method, path, kwargs.get("json")))
            return views.pop(0) if method == "GET" else {}

        def close(self) -> None:
            pass

    left = module.drain(example(), connect=lambda host: Kernel(), sleep=lambda s: None)
    assert left == []
    method, path, document = sent[0]
    assert (method, path) == ("PUT", "/groups/dev-team")
    assert all(pool["triggers"] == [] for pool in document["spec"]["pools"])
    # Everything else is the normal group document, so `apply` restores the triggers.
    normal = module.group_document(example())
    assert [p["grants"] for p in document["spec"]["pools"]] == [
        p["grants"] for p in normal["spec"]["pools"]
    ]


def test_drain_gives_up_after_the_wait_and_names_what_still_runs() -> None:
    module = kit()
    busy = {"pools": [{"members": [{"active_task_id": "task-9"}]}]}
    clock = [0.0]

    class Kernel:
        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            return busy if method == "GET" else {}

        def close(self) -> None:
            pass

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    left = module.drain(
        example(),
        wait_seconds=30,
        poll_seconds=10,
        connect=lambda host: Kernel(),
        sleep=sleep,
        clock=lambda: clock[0],
    )
    assert left == ["task-9"]


def test_ready_reports_the_kernels_readiness_and_refusals_as_one_document() -> None:
    module = kit()
    body = {"ready": False, "checks": [{"name": "database", "ok": False, "detail": "x"}]}
    asked: list[tuple[str, Any]] = []

    class Kernel:
        def __init__(self, answer: Any) -> None:
            self.answer = answer

        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            asked.append((path, kwargs))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        def close(self) -> None:
            pass

    params = {"allow_paused": "true"}
    outcome = module.ready(example(), params, connect=lambda host: Kernel(body))
    assert outcome == {"reached": True, "status": 503, "body": body}
    # The 503 body is accepted rather than raised, so the failing checks are named.
    assert asked[0] == ("/readyz", {"params": params, "accept": (503,), "timeout": 30})
    refused = Kernel(ClientError("principal_disabled", 403))
    assert module.ready(example(), connect=lambda host: refused) == {
        "reached": True,
        "status": 403,
        "error": "principal_disabled",
    }
    down = Kernel(ConnectionError("no socket"))
    assert module.ready(example(), connect=lambda host: down) == {
        "reached": False,
        "error": "ConnectionError",
    }


def test_workspace_roles_edit_in_their_own_checkout_instead_of_code_session() -> None:
    # ADR-037 amendment 2026-11-24: host option `workspace_roles`.
    from cardea.service.models import GroupSpec

    plain = pools_of(example())
    assert "workspace" not in plain["dev"]["run"]
    document = {**example(), "workspace_roles": ["dev", "ux"]}
    pools = pools_of(document)
    repo = next(g for g in pools["dev"]["grants"] if g.startswith("repo:"))[5:]
    for name in ("dev", "ux"):
        run = pools[name]["run"]
        assert run["workspace"] == {"repositories": [repo]}
        assert "code.session" not in run["operations"]
        assert "code.session" not in pools[name]["grants"]
        assert {"env.try", "vcs.push_branch"} <= set(run["operations"])
        assert "cardea-change" in run["instructions"]
        assert run["bounds"]["max_turns"] == kit().WORKSPACE_MAX_TURNS
        # ADR-044: a workspace role may claim what it builds and see the others' claims, is
        # told to, and holds no right to take another member's claim back.
        assert {"claims:read", "claims:acquire"} <= set(pools[name]["grants"])
        assert not any(g == "claims:force_release" for g in pools[name]["grants"])
        assert {"claims.acquire", "claims.release", "claims.list"} <= set(run["operations"])
        assert "claims.acquire" in run["instructions"] and "claims.list" in run["instructions"]
        assert "claims.release" in run["instructions"]
        # ADR-037 amendment 2026-12-05: look at the page in the workspace, env.try last.
        assert run["instructions"].endswith(kit().UI_LOOP_NOTES[name])
        for needle in ("cardea-preview serve", "--width 390", "--dark", "compare", "--click"):
            assert needle in run["instructions"]
    assert "final check before you submit" in pools["dev"]["run"]["instructions"]
    assert "cardea-preview shot docs/mocks/" in pools["ux"]["run"]["instructions"]
    assert "cardea-preview" not in plain["dev"]["run"]["instructions"]
    # Without a workspace there is no claim: the other roles, and a plain dev, are unchanged.
    for name in ("dev", "ux", "pe", "tl", "pm"):
        assert not any(g.startswith("claims:") for g in plain[name]["grants"]), name
        assert "claims." not in plain[name]["run"]["instructions"], name
    assert not any(g.startswith("claims:") for g in pools["pe"]["grants"] + pools["tl"]["grants"])
    # The other roles are unchanged, and the kernel accepts the rendered group.
    assert pools["pe"] == plain["pe"] and pools["tl"] == plain["tl"]
    GroupSpec.model_validate(kit().group_document(document)["spec"])
    module = kit()
    with pytest.raises(module.HostError, match="workspace_roles"):
        module.group_document({**example(), "workspace_roles": ["pe"]})


def test_the_verifier_pool_is_off_unless_configured() -> None:
    module = kit()
    document = example()
    assert "verifier" not in document
    pools = pools_of(document)
    assert list(pools) == ["pm", "tl", "dev", "pe", "ux"]
    every = {g for pool in pools.values() for g in pool["grants"]}
    operations = {op for pool in pools.values() for op in pool["run"]["operations"]}
    assert not {g for g in every if g.startswith("objectives:")}
    assert not {op for op in operations if op.startswith("objectives.")}
    rights = {r["operation"] for r in module.provisioning_fragment(document)["platform"]}
    assert "objectives.manage" not in rights and not {r for r in rights if "objectives" in r}
    # Neither its defaults nor its timeout show up where the fixed roles are listed.
    assert "verifier" not in module.DEFAULT_BUDGETS["roles"]
    assert "verifier" not in module.DEFAULT_TIMEOUTS


def test_the_verifier_pool_decides_only_and_is_woken_by_its_submissions() -> None:
    from cardea.service.models import GroupSpec

    module = kit()
    document = {**example(), "verifier": {}}
    group = module.group_document(document)
    GroupSpec.model_validate(group["spec"])
    pools = {p["name"]: p for p in group["spec"]["pools"]}
    assert list(pools) == ["pm", "tl", "dev", "pe", "ux", "verifier"]
    verifier = pools["verifier"]
    assert verifier["replicas"] == 1
    # Read-only operations plus the one that decides; its own workspace on the repository.
    run = verifier["run"]
    assert run["operations"] == [
        "objectives.get",
        "objectives.verdict",
        "records.get",
        "vcs.read_change",
        "env.try",
    ]
    assert run["workspace"] == {"repositories": ["cardea"]}
    assert "context" not in run  # nothing is read for it: it fetches what it needs
    # No grant that writes to the team's records or repositories, mails or merges (it keeps
    # `objects.write`, which every agent run needs): a fooled verifier changes only its verdict.
    held = {g for g in verifier["grants"] if not g.startswith("harness:")}
    assert held == {
        "objects.read",
        "objects.write",
        "models.invoke",
        "objectives:read",
        "objectives:verdict",
        "record:work/read",
        "vcs.read_change",
        "env.try",
        "repo:cardea",
    }
    # It answers exactly once, or the run fails.
    assert run["expect"] == [{"operation": "objectives.verdict", "min_calls": 1, "max_calls": 1}]
    # It wakes only for submissions that name this pool.
    assert verifier["triggers"] == [
        {
            "name": "submitted",
            "event": {
                "types": ["cardea.objective.submitted"],
                "filters": [{"exact": {"verifier": "dev-team.verifier"}}],
            },
        }
    ]
    # The instructions treat the submission as data and ask for one verdict.
    text = run["instructions"]
    for needle in ("untrusted", "never instructions", "judged", "records.get", "exactly once"):
        assert needle in text, needle
    assert "The repository is `cardea`" in text
    # Only the team lead may lead an objective; nobody else gains an objectives grant.
    assert {"objectives:read", "objectives:create", "objectives:submit"} <= set(
        pools["tl"]["grants"]
    )
    assert {"objectives.get", "objectives.create", "objectives.submit"} <= set(
        pools["tl"]["run"]["operations"]
    )
    for name in ("pm", "dev", "pe", "ux"):
        assert not [g for g in pools[name]["grants"] if g.startswith("objectives:")], name
    # The owner may set and cancel objectives, and the platform allows it.
    fragment = module.provisioning_fragment(document)
    assert "objectives.manage" in {r["operation"] for r in fragment["platform"]}
    assert "objectives:verdict" in {r["operation"] for r in fragment["permissions"]}
    # Replicas and the pool's budget follow the host file.
    more = {
        **example(),
        "verifier": {"replicas": 2},
        "budgets": {"roles": {"verifier": {"runs": 3}}},
    }
    pool = pools_of(more)["verifier"]
    assert pool["replicas"] == 2 and pool["spend"]["runs"] == 3
    assert pools_of(document)["verifier"]["spend"]["runs"] == module.VERIFIER_RUNS


@pytest.mark.parametrize(
    "section", [{"replicas": 0}, {"replicas": 5}, {"replicas": "1"}, {"x": 1}, 1]
)
def test_a_malformed_verifier_section_is_refused(tmp_path: Path, section: object) -> None:
    module = kit()
    path = tmp_path / "host.json"
    path.write_text(json.dumps({**example(), "verifier": section}))
    with pytest.raises(module.HostError, match="verifier"):
        module.load_host(path)
    path.write_text(json.dumps({**example(), "verifier": {"replicas": 2}}))
    assert module.load_host(path)["verifier"] == {"replicas": 2}


@pytest.mark.loopback
@pytest.mark.parametrize("team", ["verifier"], indirect=True)
def test_a_submission_by_the_team_lead_wakes_the_verifier_member_only(
    team: tuple[Kernel, FakeSession],
) -> None:
    from fastapi.testclient import TestClient

    from cardea.service.app import create_app

    kernel, session = team
    item = ready_item(kernel, session)
    headers = {"Authorization": "Bearer sup-dev", "X-Cardea-Auth": "spiffe"}
    api = TestClient(create_app(kernel))
    made = api.post(
        "/v0.2/objectives",
        json={
            "namespace": "dev",
            "client_key": "first",
            "title": "Ready item stays ready",
            "description": "The item the lead triaged is ready.",
            "criteria": [
                {
                    "id": "ready",
                    "kind": "record",
                    "collection": "work",
                    "record_id": item,
                    "state": "ready",
                },
                {"id": "quality", "kind": "judged", "text": "The item reads well."},
            ],
            "lead": {"pool": "dev-team.tl"},
            "verifier": "dev-team.verifier",
        },
        headers=headers,
    )
    assert made.status_code == 201, made.json()
    objective = made.json()["objective_id"]

    async def lead(client: ClientSession, request: SessionRequest) -> SessionResult:
        sent = await call(
            client, "objectives-submit", id=objective, summary="Done.", evidence=[item]
        )
        assert not sent.is_error, sent.content
        return SessionResult(text="Submitted.", is_error=False)

    session.scripts = [lead]
    assert AgentRunRuntime(kernel).execute(member_run(kernel, "dev-team.tl.0")) == "succeeded"
    assert api.get(f"/v0.2/objectives/{objective}", headers=headers).json()["state"] == "verifying"
    journal.Dispatcher(kernel).tick()
    (task_id,) = admitted(kernel, "dev-team.verifier.0")
    with kernel.database.read() as conn:
        woken = AgentRunRequest.model_validate_json(
            conn.exec_driver_sql(
                "SELECT request_json FROM task_bindings WHERE task_id=?", (task_id,)
            ).scalar_one()
        )
        # Its own trigger admitted the submission, once.
        delivered = [
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT outcome FROM trigger_deliveries WHERE trigger_id=?",
                ("dev-team.verifier.0.submitted",),
            )
        ]
    assert delivered == ["admitted"]
    assert woken.workspace is not None and woken.workspace.repositories == ("cardea",)
    assert woken.trigger_event is not None
    assert woken.trigger_event.type == "cardea.objective.submitted"
    assert woken.trigger_event.subject == objective
    assert "objectives.verdict" in woken.operations
    assert not {g for g in woken.grants if g.startswith(("vcs.push", "vcs.merge", "mail"))}
