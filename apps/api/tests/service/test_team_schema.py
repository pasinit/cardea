"""The team kit's host file schema (deploy/team-kit/teamschema.py): unknown or inconsistent
fields are refused naming the field, a trigger lacking its grant is reported at plan time, and
the schema code itself names no role."""

import importlib.util
import json
import re
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest

KIT = Path(__file__).resolve().parents[4] / "deploy" / "team-kit"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, KIT / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def role() -> dict[str, Any]:
    return {
        "count": 2,
        "instructions": "Do the work.",
        "grants": ["mailbox.inbox", "records.read"],
        "triggers": [
            {"kind": "mail", "grant": "mailbox.inbox"},
            {"kind": "schedule", "cron": "0 9 * * 1-5", "grant": "records.read"},
            {"kind": "state", "state": "ready", "grant": "records.read"},
        ],
        "budget": {"runs": 4, "usd": 1.5},
    }


def host(**changes: Any) -> dict[str, Any]:
    return {"team": {"roles": {"worker": {**role(), **changes}}}}


def example() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((KIT / "team.host.example.json").read_text()))


def test_a_valid_team_section_and_an_absent_one_are_accepted() -> None:
    schema = load("teamschema")
    schema.validate(host())
    schema.validate(example())
    assert schema.trigger_problems(host()) == []


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"colour": "red"}, "team.roles.worker.colour"),
        ({"count": 0}, "team.roles.worker.count"),
        ({"count": True}, "team.roles.worker.count"),
        ({"count": "2"}, "team.roles.worker.count"),
        ({"instructions": "  "}, "team.roles.worker.instructions"),
        ({"instructions": "a\x00b"}, "team.roles.worker.instructions"),
        ({"grants": ["a", "a"]}, "team.roles.worker.grants[1]"),
        ({"grants": "all"}, "team.roles.worker.grants"),
        ({"triggers": [{"kind": "tide"}]}, "team.roles.worker.triggers[0].kind"),
        (
            {"triggers": [{"kind": "mail", "grant": "mailbox.inbox", "x": 1}]},
            "team.roles.worker.triggers[0].x",
        ),
        ({"triggers": [{"kind": "mail"}]}, "team.roles.worker.triggers[0].grant"),
        (
            {"triggers": [{"kind": "schedule", "grant": "records.read", "cron": "soon"}]},
            "team.roles.worker.triggers[0].cron",
        ),
        (
            {"triggers": [{"kind": "state", "grant": "records.read"}]},
            "team.roles.worker.triggers[0]",
        ),
        ({"budget": {}}, "team.roles.worker.budget"),
        ({"budget": {"tokens": 3}}, "team.roles.worker.budget.tokens"),
        ({"budget": {"usd": -1}}, "team.roles.worker.budget.usd"),
    ],
)
def test_bad_fields_are_refused_naming_the_field(changes: dict[str, Any], field: str) -> None:
    schema = load("teamschema")
    with pytest.raises(schema.SchemaError, match=re.escape(field)):
        schema.validate(host(**changes))


def test_missing_and_unknown_sections_are_refused() -> None:
    schema = load("teamschema")
    with pytest.raises(schema.SchemaError, match=r"team\.roles"):
        schema.validate({"team": {}})
    with pytest.raises(schema.SchemaError, match=r"team\.extra"):
        schema.validate({"team": {"roles": {"a": role()}, "extra": 1}})
    missing = role()
    del missing["grants"]
    with pytest.raises(schema.SchemaError, match=r"team\.roles\.a\.grants"):
        schema.validate({"team": {"roles": {"a": missing}}})
    with pytest.raises(schema.SchemaError, match=r"team\.roles\.Bad"):
        schema.validate({"team": {"roles": {"Bad": role()}}})


def test_a_role_budget_above_the_team_budget_is_inconsistent() -> None:
    schema = load("teamschema")
    document = host()
    document["budgets"] = {"team": {"runs": 3, "usd": 20.0}}
    with pytest.raises(schema.SchemaError, match=r"team\.roles\.worker\.budget\.runs.*budgets"):
        schema.validate(document)


def test_a_trigger_lacking_its_grant_is_reported_at_plan_time() -> None:
    schema = load("teamschema")
    document = host(grants=["records.read"])
    problems: list[str] = schema.trigger_problems(document)
    assert len(problems) == 1
    assert "team.roles.worker.triggers[0]" in problems[0]
    assert "'mailbox.inbox'" in problems[0]


def test_load_host_refuses_and_the_kit_reports_problems(tmp_path: Path) -> None:
    kit = load("teamkit")
    path = tmp_path / "host.json"
    path.write_text(json.dumps({**example(), **host(colour="red")}))
    with pytest.raises(kit.HostError, match=r"team\.roles\.worker\.colour"):
        kit.load_host(path)
    path.write_text(json.dumps({**example(), **host(grants=[])}))
    loaded = kit.load_host(path)
    found: list[str] = kit.team_problems(loaded)
    assert len(found) == 3
    assert "triggers[2]" in found[2]


def test_plan_reports_a_trigger_lacking_its_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    kit = load("teamkit")
    problems: list[str] = kit.team_problems(host(grants=["records.read"]))
    assert [p for p in problems if "mailbox.inbox" in p]
    setup = load("teamsetup")
    lines: list[str] = []
    out: Callable[[str], None] = lines.append
    ctx = cast(Any, type("Ctx", (), {"kit": kit, "host": host(grants=[])})())
    monkeypatch.setattr(setup, "steps", lambda: [])
    assert setup.plan(ctx, out) is False
    assert len(lines) == 3 and all(line.startswith("team: ") for line in lines)


def test_schema_code_contains_no_role_names() -> None:
    names = {*load("teamkit").ROLE_NAMES, *load("teamkit").ROLE_NAMES.values()}
    source = (KIT / "teamschema.py").read_text().lower()
    for name in names:
        assert not re.search(rf"\b{re.escape(name)}\b", source), name


def board(**changes: Any) -> dict[str, Any]:
    return {**host(), "board": {"enabled": True, **changes}}


def test_the_board_is_off_by_default_and_registers_nothing() -> None:
    schema = load("teamschema")
    for document in (host(), {**host(), "board": {}}, {**host(), "board": {"enabled": False}}):
        schema.validate(document)
        assert schema.board_config(document)["enabled"] is False
        assert schema.board_registration(document) == {}
    assert schema.board_registration(example()) == {}


def test_an_enabled_board_registers_tools_grants_digest_and_page() -> None:
    schema = load("teamschema")
    document = board(pin_roles=["owner", "worker"], max_post_bytes=500)
    schema.validate(document)
    registered = schema.board_registration(document)
    assert registered["tools"] == ["board.read", "board.post", "board.pin"]
    assert registered["grants"] == {"worker": ["board:read", "board:post", "board:pin"]}
    assert registered["owner_grants"] == ["board:read", "board:post", "board:pin"]
    assert registered["digest"] == {"max_posts": 5, "max_bytes": 1500}
    assert registered["dashboard"] is True
    assert registered["limits"]["max_post_bytes"] == 500
    assert registered["limits"]["channels"] == ["general", "decisions", "howto"]
    default = schema.board_registration(board())
    assert default["grants"] == {"worker": ["board:read", "board:post"]}


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"colour": 1}, "board.colour"),
        ({"enabled": "yes"}, "board.enabled"),
        ({"max_post_bytes": 0}, "board.max_post_bytes"),
        ({"max_post_bytes": 10**6}, "board.max_post_bytes"),
        ({"max_posts_per_member_per_day": True}, "board.max_posts_per_member_per_day"),
        ({"retention_days": -1}, "board.retention_days"),
        ({"digest_max_posts": 0}, "board.digest_max_posts"),
        ({"digest_max_bytes": "9"}, "board.digest_max_bytes"),
        ({"channels": []}, "board.channels"),
        ({"channels": ["Bad"]}, "board.channels[0]"),
        ({"channels": ["a", "a"]}, "board.channels"),
        ({"pin_roles": []}, "board.pin_roles"),
        ({"pin_roles": ["nobody"]}, "board.pin_roles[0]"),
    ],
)
def test_a_bad_board_field_is_refused_naming_it(changes: dict[str, Any], field: str) -> None:
    schema = load("teamschema")
    with pytest.raises(schema.SchemaError, match=re.escape(field)):
        schema.validate(board(**changes))


def test_a_board_section_must_be_an_object() -> None:
    schema = load("teamschema")
    with pytest.raises(schema.SchemaError, match="board"):
        schema.validate({**host(), "board": True})


def test_the_second_example_host_file_enables_the_board_with_no_code_change() -> None:
    schema = load("teamschema")
    kit = load("teamkit")
    second = json.loads((KIT / "team.host.board.example.json").read_text())
    schema.validate(second)
    assert schema.board_config(second)["enabled"] is True
    assert kit.load_host(KIT / "team.host.board.example.json")["board"]["enabled"] is True


def test_board_storage_exists_off_or_on_and_posts_survive_toggling() -> None:
    import sqlite3

    from cardea.service import database

    assert database.SCHEMA_HEAD == "m37_rubric_grades"
    versions = Path(__file__).resolve().parents[2] / "src/cardea/service/migrations/versions"
    path = versions / "m24_board.py"
    spec = importlib.util.spec_from_file_location("m24_board", path)
    assert spec is not None and spec.loader is not None
    migration = cast(Any, importlib.util.module_from_spec(spec))
    spec.loader.exec_module(migration)
    assert migration.down_revision == "m23_mailbox_notice_seen_at"

    statements: list[str] = []
    migration.op = type("Op", (), {"execute": staticmethod(statements.append)})
    migration.upgrade()
    db = sqlite3.connect(":memory:")
    for statement in statements:
        db.execute(statement)
    db.execute(
        "INSERT INTO board_posts(namespace,channel,author_id,body,created_at) "
        "VALUES ('dev','general','m1','hello','2026-01-01T00:00:00Z')"
    )
    schema = load("teamschema")
    # Switching the board off and on again is a host file change only: the posts stay.
    assert schema.board_registration(host()) == {}
    assert schema.board_registration(board()) != {}
    assert db.execute("SELECT body FROM board_posts").fetchall() == [("hello",)]
    db.execute("UPDATE board_posts SET pinned_by='o', pinned_at='t'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE board_posts SET body='x'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE board_posts SET pinned_by=NULL")


@pytest.mark.parametrize("name", ["dev-team", "finance-desk"])
def test_team_templates_load_and_validate(name: str) -> None:
    kit = load("teamkit")
    path = KIT / "templates" / f"{name}.host.json"
    host = kit.load_host(path)
    assert host["namespace"] and kit.team_problems(host) == []
    # The owner must still fill in the placeholders; provisioning refuses them.
    assert kit.placeholders(host)


def test_quickstart_names_the_templates() -> None:
    text = (KIT.parents[1] / "docs" / "quickstart.md").read_text()
    for name in ("dev-team", "finance-desk"):
        assert (KIT / "templates" / f"{name}.host.json").exists() and name in text
