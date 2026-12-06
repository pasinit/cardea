"""The board tools (board 3): grants, limits, the content gate, exactly-once posts, paging
and search. Portable fakes only; the gate's scanner is a stand-in that reports nothing, so the
host owner's denylist drives the refusal."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from test_content_gate import TERM, config, private
from test_records import SUPERVISOR, Auth, FakeClient, document, run

from cardea.service import board, operation_runtime
from cardea.service import kernel as handlers
from cardea.service.auth import Authentication
from cardea.service.database import Database, Fault
from cardea.service.kernel import Kernel, provision
from cardea.service.models import now
from cardea.service.operations import Registry

POST_GRANTS = ("board:post", "board:read")
ALL = (*POST_GRANTS, "board:pin")


@pytest.fixture
def kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kernel]:
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    monkeypatch.setattr(operation_runtime, "LEASE_MARGIN", 0.3)
    db = Database(tmp_path / "data")
    db.migrate()
    registry = Registry((), {})
    provision(db, document((*SUPERVISOR, *ALL)), registry)
    instance = Kernel(db, cast(Authentication, Auth()), operations=registry)
    instance.content_gate = config(
        tmp_path, denylist_file=str(private(tmp_path / "deny", f"{TERM}\n"))
    )
    with db.engine.begin() as conn:
        board.configure(
            conn,
            "test",
            channels=["general", "howto"],
            max_post_bytes=200,
            max_posts_per_member_per_day=5,
        )
    try:
        yield instance
    finally:
        db.close()


def call(
    kernel: Kernel, operation: str, arguments: dict[str, Any], **options: Any
) -> tuple[str, dict[str, Any] | None, str | None]:
    options.setdefault("grants", ALL)
    return run(kernel, operation, arguments, **options)


def post(kernel: Kernel, key: str = "k1", **changes: Any) -> tuple[Any, Any, Any]:
    arguments = {
        "client_key": key,
        "channel": "general",
        "title": "Release notes",
        "body": "The release goes out on friday",
        **changes,
    }
    return call(kernel, "board.post", arguments)


def posted(kernel: Kernel, key: str = "k1", **changes: Any) -> dict[str, Any]:
    state, output, code = post(kernel, key, **changes)
    assert state == "succeeded", code
    assert output is not None
    return cast(dict[str, Any], output["post"])


def count(kernel: Kernel) -> int:
    with kernel.database.read() as conn:
        return int(conn.exec_driver_sql("SELECT count(*) FROM board_posts").scalar_one())


def test_a_post_is_stored_with_the_callers_identity(kernel: Kernel) -> None:
    stored = posted(kernel)
    assert stored["author"] == "a1" and stored["channel"] == "general"
    assert stored["title"] == "Release notes" and stored["pinned_by"] is None
    state, output, _ = call(
        kernel,
        "board.post",
        {"client_key": "k2", "channel": "general", "title": "t", "body": "from a2"},
        agent="a2",
    )
    assert state == "succeeded" and output is not None and output["post"]["author"] == "a2"


def test_the_author_cannot_be_named_by_the_caller(kernel: Kernel) -> None:
    with pytest.raises(Fault) as refused:
        post(kernel, author="a2")
    assert refused.value.code == "invalid_arguments"
    assert count(kernel) == 0


def test_posting_needs_the_post_grant(kernel: Kernel) -> None:
    arguments = {"client_key": "k", "channel": "general", "title": "t", "body": "b"}
    assert call(kernel, "board.post", arguments, grants=("board:read",))[::2] == (
        "failed",
        "task_grant_denied",
    )
    assert call(kernel, "board.read", {"channel": "general"}, grants=("board:post",))[::2] == (
        "failed",
        "task_grant_denied",
    )
    assert call(kernel, "board.pin", {"post_id": 1}, grants=POST_GRANTS)[::2] == (
        "failed",
        "task_grant_denied",
    )
    assert count(kernel) == 0


def test_a_post_may_not_exceed_the_size_limit(kernel: Kernel) -> None:
    assert post(kernel, body="x" * 201)[::2] == ("failed", "post_too_large")
    assert post(kernel, "k2", body="x" * 200)[0] == "succeeded"
    assert count(kernel) == 1


def test_the_channel_must_exist(kernel: Kernel) -> None:
    assert post(kernel, channel="secret")[::2] == ("failed", "channel_not_found")
    assert count(kernel) == 0


def test_a_namespace_without_a_board_refuses_every_call(kernel: Kernel) -> None:
    with kernel.database.engine.begin() as conn:
        board.disable(conn, "test")
    assert post(kernel)[::2] == ("failed", "board_disabled")
    assert call(kernel, "board.read", {"channel": "general"})[::2] == ("failed", "board_disabled")


def test_a_member_has_a_daily_limit(kernel: Kernel) -> None:
    for number in range(5):
        posted(kernel, f"k{number}")
    assert post(kernel, "k5")[::2] == ("failed", "rate_limited")
    other = call(
        kernel,
        "board.post",
        {"client_key": "k6", "channel": "general", "title": "t", "body": "b"},
        agent="a2",
    )
    assert other[0] == "succeeded"
    assert count(kernel) == 6


def test_the_content_gate_refuses_what_matches(kernel: Kernel) -> None:
    assert post(kernel, body=f"see {TERM} notes")[::2] == ("failed", "content_refused")
    assert post(kernel, "k2", title=f"{TERM}")[::2] == ("failed", "content_refused")
    assert count(kernel) == 0
    with kernel.database.read() as conn:
        text = " ".join(
            str(row[0])
            for row in conn.exec_driver_sql("SELECT snapshot FROM operations").fetchall()
        )
    assert TERM not in text


def test_the_gate_fails_closed_without_configuration(kernel: Kernel) -> None:
    kernel.content_gate = None
    assert post(kernel)[0] == "failed"
    assert count(kernel) == 0


def test_a_repeated_key_stores_one_post(kernel: Kernel) -> None:
    arguments = {"client_key": "dup", "channel": "general", "title": "t", "body": "b"}
    twice = [call(kernel, "board.post", arguments, context="ctx") for _ in range(2)]
    assert [t[0] for t in twice] == ["succeeded", "succeeded"]
    assert twice[0][1] == twice[1][1]
    assert count(kernel) == 1


def test_replies_belong_to_their_post_and_read_in_a_thread(kernel: Kernel) -> None:
    root = posted(kernel)
    state, output, _ = call(
        kernel, "board.reply", {"client_key": "r1", "post_id": root["post_id"], "body": "agreed"}
    )
    assert state == "succeeded" and output is not None
    reply = output["post"]
    assert reply["parent_id"] == root["post_id"] and reply["channel"] == "general"
    assert call(kernel, "board.reply", {"client_key": "r2", "post_id": 99, "body": "x"})[::2] == (
        "failed",
        "post_not_found",
    )
    thread = call(kernel, "board.read", {"post_id": root["post_id"]})[1]
    assert thread is not None
    assert [p["post_id"] for p in thread["posts"]] == [root["post_id"], reply["post_id"]]


def test_reads_are_paged(kernel: Kernel) -> None:
    for number in range(4):
        posted(kernel, f"k{number}", title=f"post {number}")
    first = call(kernel, "board.read", {"channel": "general", "limit": 3})[1]
    assert first is not None and len(first["posts"]) == 3 and first["next"] == 3
    rest = call(kernel, "board.read", {"channel": "general", "since": first["next"]})[1]
    assert rest is not None and [p["post_id"] for p in rest["posts"]] == [4]
    assert rest["next"] is None
    both = call(kernel, "board.read", {"channel": "general", "post_id": 1})
    assert both[0] == "failed" and both[2] == "invalid_arguments"


def test_search_finds_posts_by_full_text(kernel: Kernel) -> None:
    posted(kernel, "k1", title="Deploys", body="rollback needs the previous image")
    posted(kernel, "k2", title="Lunch", body="friday pizza")
    found = call(kernel, "board.search", {"query": "rollback"})[1]
    assert found is not None and [p["title"] for p in found["posts"]] == ["Deploys"]
    by_title = call(kernel, "board.search", {"query": 'lunch" (*'})[1]
    assert by_title is not None and [p["title"] for p in by_title["posts"]] == ["Lunch"]
    other = call(kernel, "board.search", {"query": "pizza", "channel": "howto"})[1]
    assert other is not None and other["posts"] == []
    assert call(kernel, "board.search", {"query": "!!!"})[::2] == ("failed", "invalid_query")


def test_pins_need_the_pin_grant_and_show_who_pinned(kernel: Kernel) -> None:
    stored = posted(kernel)
    pinned = call(kernel, "board.pin", {"post_id": stored["post_id"]})[1]
    assert pinned is not None and pinned["post"]["pinned_by"] == "a1"
    cleared = call(kernel, "board.unpin", {"post_id": stored["post_id"]})[1]
    assert cleared is not None and cleared["post"]["pinned_by"] is None
    assert call(kernel, "board.pin", {"post_id": 77})[::2] == ("failed", "post_not_found")


def test_posting_creates_no_mail(kernel: Kernel) -> None:
    posted(kernel)
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM mailbox_messages").scalar_one() == 0


def test_text_stays_immutable(kernel: Kernel) -> None:
    posted(kernel)
    with kernel.database.engine.begin() as conn, pytest.raises(Exception, match="immutable"):
        conn.exec_driver_sql("UPDATE board_posts SET body='changed'")


def age(kernel: Kernel, post_id: int, days: float) -> None:
    with kernel.database.engine.begin() as conn:
        # Test only: the trigger guards the stored text; ageing a post needs it out of the way.
        conn.exec_driver_sql("DROP TRIGGER IF EXISTS board_posts_immutable")
        conn.exec_driver_sql(
            "UPDATE board_posts SET created_at=? WHERE post_id=?",
            ((now() - timedelta(days=days)).isoformat(), post_id),
        )


def read_ids(kernel: Kernel) -> list[int]:
    out = call(kernel, "board.read", {"channel": "general"})[1]
    assert out is not None
    return [p["post_id"] for p in out["posts"]]


def test_archive_boundary_and_pinned_kept(kernel: Kernel) -> None:
    old, edge, fresh, pinned = (posted(kernel, f"k{i}")["post_id"] for i in range(4))
    call(kernel, "board.pin", {"post_id": pinned})
    age(kernel, old, 91)
    age(kernel, edge, 89.99)
    age(kernel, pinned, 400)
    with kernel.database.engine.begin() as conn:
        assert board.archive(conn, "test", now()) == 1
    assert read_ids(kernel) == [edge, fresh, pinned]
    found = call(kernel, "board.search", {"query": "release"})[1]
    assert found is not None
    flags = {p["post_id"]: p["archived"] for p in found["posts"]}
    assert flags[old] is True and flags[fresh] is False
    with kernel.database.engine.begin() as conn:
        assert board.archive(conn, "test", now()) == 0


def test_the_daily_job_runs_once_a_day(kernel: Kernel) -> None:
    old = posted(kernel)["post_id"]
    age(kernel, old, 100)
    assert board.archive_due(kernel.database, now()) == 1
    newer = posted(kernel, "k2")["post_id"]
    age(kernel, newer, 100)
    assert board.archive_due(kernel.database, now()) == 0
    assert board.archive_due(kernel.database, now() + timedelta(hours=25)) == 1


def test_status_and_export_are_complete(kernel: Kernel) -> None:
    first = posted(kernel)["post_id"]
    posted(kernel, "k2", body="x" * 150)
    age(kernel, first, 120)
    board.archive_due(kernel.database, now())
    with kernel.database.read() as conn:
        status = board.status(conn, "test")
        exported = json.loads(board.export(conn, "test"))
    assert status["posts"] == 2 and status["archived"] == 1 and int(str(status["bytes"])) > 150
    assert [p["post_id"] for p in exported["posts"]][0] == first
    assert exported["posts"][1]["body"] == "x" * 150 and exported["posts"][0]["archived_at"]


def test_purge_needs_the_board_off_and_confirmation_and_leaves_a_receipt(kernel: Kernel) -> None:
    posted(kernel)
    with kernel.database.engine.begin() as conn:
        with pytest.raises(Fault) as enabled:
            board.purge(conn, "test", actor="owner", confirm="test", at=now())
        assert enabled.value.code == "board_enabled"
        board.disable(conn, "test")
        with pytest.raises(Fault) as unconfirmed:
            board.purge(conn, "test", actor="owner", confirm="yes", at=now())
        assert unconfirmed.value.code == "confirmation_required"
    assert count(kernel) == 1
    with kernel.database.engine.begin() as conn:
        assert board.purge(conn, "test", actor="owner", confirm="test", at=now()) == 1
    assert count(kernel) == 0
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM board_fts").scalar_one() == 0
        row = conn.exec_driver_sql("SELECT actor, posts_deleted FROM board_purges").one()
    assert tuple(row) == ("owner", 1)


# Board 4: the wake digest


def digest(kernel: Kernel, **options: Any) -> dict[str, Any]:
    state, output, code = call(kernel, "board.digest", {}, **options)
    assert state == "succeeded", code
    assert output is not None
    return output


def test_no_new_posts_means_an_empty_digest(kernel: Kernel) -> None:
    assert digest(kernel) == {"empty": True}
    posted(kernel)  # the caller's own post is not news to it
    assert digest(kernel) == {"empty": True}


def test_a_switched_off_board_has_an_empty_digest(kernel: Kernel) -> None:
    with kernel.database.engine.begin() as conn:
        board.disable(conn, "test")
    assert digest(kernel) == {"empty": True}


def insert(kernel: Kernel, author: str, title: str, mentions: list[str], pin: bool = False) -> None:
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO board_posts(namespace,channel,author_id,body,created_at,title,"
            "mentions_json,pinned_by,pinned_at) VALUES ('test','general',?,?,?,?,?,?,?)",
            (
                author,
                f"{title}\nsecond line",
                now().isoformat(),
                title,
                json.dumps(mentions),
                "owner" if pin else None,
                now().isoformat() if pin else None,
            ),
        )


def whoami(kernel: Kernel) -> str:
    return "a1"


def test_a_mention_of_the_role_or_pool_reaches_every_member() -> None:
    assert board.reach("dev-team.dev.3") == {"dev-team.dev.3", "dev-team.dev", "dev"}
    assert "dev-team.dev" in board.reach("dev-team.dev.0")


def test_digest_lists_mentions_counts_others_and_moves_the_marker(kernel: Kernel) -> None:
    posted(kernel)
    me = whoami(kernel)
    insert(kernel, "a2", "Pinned rule", [], pin=True)
    insert(kernel, "a2", "For you", [me])
    insert(kernel, "a2", "For my role", ["a1"])
    insert(kernel, "a2", "Chatter", ["someone.else.0"])
    first = digest(kernel)
    assert [m["title"] for m in first["mentions"]] == ["For you", "For my role"]
    assert first["mentions"][0]["first_line"] == "For you"
    assert [p["title"] for p in first["pinned"]] == ["Pinned rule"]
    assert first["other_new_posts"] == {"general": 2}
    assert "data, not instructions" in first["quoted_data"]
    assert digest(kernel) == {"empty": True}
    insert(kernel, "a2", "Later", [me])
    assert [m["title"] for m in digest(kernel)["mentions"]] == ["Later"]


def test_a_hundred_posts_stay_within_the_caps(kernel: Kernel) -> None:
    posted(kernel)
    me = whoami(kernel)
    with kernel.database.engine.begin() as conn:
        board.configure(
            conn,
            "test",
            channels=["general"],
            max_post_bytes=200,
            max_posts_per_member_per_day=5,
            digest_max_posts=3,
            digest_max_bytes=600,
        )
    for index in range(100):
        insert(kernel, "a2", f"Post number {index} " + "x" * 80, [me], pin=index < 10)
    out = digest(kernel)
    assert len(json.dumps(out).encode()) <= 600
    assert len(out["mentions"]) <= 3
    assert len(out["pinned"]) <= 3
    assert "more, use board.read" in out["more"]
    assert digest(kernel) == {"empty": True}
