"""The owner's board endpoints: reads, posts by the owner, pins and the read marker."""

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from test_content_gate import TERM, config, private
from test_team_status import setup, team

from cardea.service import board
from cardea.service.app import create_app
from cardea.service.kernel import Kernel

__all__ = ["setup", "team"]


def http(kernel: Kernel, method: str, path: str, who: str = "sup-eng", **body: Any) -> Any:
    client = TestClient(create_app(kernel))
    names = ("channel", "before", "query") if method == "GET" else ()
    params = {k: body.pop(k) for k in names if k in body}
    return client.request(
        method,
        f"/v0.2/groups/eng-team/board{path}",
        params={"namespace": "eng", **params},
        headers={"Authorization": f"Bearer {who}", "X-Cardea-Auth": "spiffe"},
        json=body or None,
    )


def enable(kernel: Kernel, tmp_path: Path, daily: int = 5) -> None:
    kernel.content_gate = config(
        tmp_path, denylist_file=str(private(tmp_path / "deny", f"{TERM}\n"))
    )
    with kernel.database.engine.begin() as conn:
        board.configure(
            conn,
            "eng",
            channels=["general", "ideas"],
            max_post_bytes=200,
            max_posts_per_member_per_day=daily,
        )


def agent_post(kernel: Kernel, channel: str, title: str, parent: int | None = None) -> int:
    with kernel.database.engine.begin() as conn:
        return int(
            conn.exec_driver_sql(
                "INSERT INTO board_posts(namespace,channel,author_id,body,created_at,title,"
                "parent_id,mentions_json) VALUES ('eng',?,'eng-team.dev.0','text of '||?,"
                "'2026-12-06T10:00:00+00:00',?,?,'[]')",
                (channel, title, title, parent),
            ).lastrowid
            or 0
        )


def test_a_board_that_is_off_answers_not_found(team: tuple[Kernel, str, str]) -> None:
    refused = http(team[0], "GET", "")
    assert (refused.status_code, refused.json()["code"]) == (404, "board_disabled")
    posted = http(team[0], "POST", "/posts", channel="general", title="t", body="b", client_key="k")
    assert posted.json()["code"] == "board_disabled"


def test_channels_show_new_posts_until_the_owner_marks_all_read(
    team: tuple[Kernel, str, str], tmp_path: Path
) -> None:
    kernel = team[0]
    enable(kernel, tmp_path)
    first = agent_post(kernel, "general", "one")
    agent_post(kernel, "general", "reply", parent=first)
    agent_post(kernel, "ideas", "two")
    found = http(kernel, "GET", "").json()
    assert found["channels"] == [{"name": "general", "new": 2}, {"name": "ideas", "new": 1}]
    assert found["new"] == 3
    listed = http(kernel, "GET", "/posts", channel="general").json()
    assert [(p["title"], p["replies"], p["new"]) for p in listed["posts"]] == [("one", 1, True)]
    thread = http(kernel, "GET", f"/posts/{first}").json()
    assert thread["post"]["title"] == "one" and len(thread["replies"]) == 1
    marked = http(kernel, "POST", "/read").json()
    assert marked["last_read_post_id"] == 3
    assert http(kernel, "GET", "").json()["new"] == 0
    assert http(kernel, "GET", "/posts", channel="nope").status_code == 404


def test_the_owner_posts_as_owner_once_per_key_with_a_receipt(
    team: tuple[Kernel, str, str], tmp_path: Path
) -> None:
    kernel = team[0]
    enable(kernel, tmp_path)
    body = {"channel": "general", "title": "Hello", "body": "From me", "client_key": "k1"}
    made = http(kernel, "POST", "/posts", **body)
    assert made.status_code == 201, made.text
    post = made.json()["post"]
    assert post["author"] == "owner" and made.json()["receipt_id"].startswith("owner-")
    again = http(kernel, "POST", "/posts", **body).json()
    assert again["post"]["post_id"] == post["post_id"]
    assert again["receipt_id"] == made.json()["receipt_id"]
    # Owner posts are not new to the owner.
    assert http(kernel, "GET", "").json()["new"] == 0
    answer = http(
        kernel, "POST", f"/posts/{post['post_id']}/replies", body="Reply", client_key="k2"
    )
    assert answer.status_code == 201 and answer.json()["post"]["parent_id"] == post["post_id"]
    nested = http(
        kernel,
        "POST",
        f"/posts/{answer.json()['post']['post_id']}/replies",
        body="x",
        client_key="k3",
    )
    assert nested.status_code == 404
    found = http(kernel, "GET", "/search", query="Hello").json()
    assert [p["post_id"] for p in found["posts"]] == [post["post_id"]]


def test_owner_posts_pass_the_same_limits_and_gate(
    team: tuple[Kernel, str, str], tmp_path: Path
) -> None:
    kernel = team[0]
    enable(kernel, tmp_path, daily=1)
    one = {"channel": "general", "title": "t", "client_key": "k"}
    big = http(kernel, "POST", "/posts", **one, body="x" * 201)
    assert (big.status_code, big.json()["code"]) == (422, "post_too_large")
    gated = http(kernel, "POST", "/posts", **one, body=f"about {TERM} here")
    assert (gated.status_code, gated.json()["code"]) == (422, "content_refused")
    assert TERM not in gated.text
    nochannel = http(kernel, "POST", "/posts", **{**one, "channel": "zzz"}, body="b")
    assert nochannel.json()["code"] == "channel_not_found"
    assert http(kernel, "POST", "/posts", **one, body="ok").status_code == 201
    limited = http(kernel, "POST", "/posts", **{**one, "client_key": "k9"}, body="more")
    assert (limited.status_code, limited.json()["code"]) == (429, "rate_limited")


def test_the_owner_pins_and_unpins(team: tuple[Kernel, str, str], tmp_path: Path) -> None:
    kernel = team[0]
    enable(kernel, tmp_path)
    post = agent_post(kernel, "general", "rules")
    pinned = http(kernel, "POST", f"/posts/{post}/pin", pinned=True).json()["post"]
    assert pinned["pinned_by"] == "owner"
    assert (
        http(kernel, "POST", f"/posts/{post}/pin", pinned=False).json()["post"]["pinned_by"] is None
    )
    assert http(kernel, "POST", "/posts/999/pin", pinned=True).status_code == 404


def test_no_other_identity_may_read_or_write(team: tuple[Kernel, str, str], tmp_path: Path) -> None:
    kernel = team[0]
    enable(kernel, tmp_path)
    assert http(kernel, "GET", "", who="sup-desk").status_code == 404
    body = {"channel": "general", "title": "t", "body": "b", "client_key": "k"}
    assert http(kernel, "POST", "/posts", who="sup-desk", **body).status_code == 404
    assert http(kernel, "POST", "/read", who="sup-desk").status_code == 404
    extra = http(kernel, "POST", "/posts", **body, author="someone")
    assert extra.status_code == 422
