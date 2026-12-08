"""Keys of artifact claims (ADR-044): normal form, bounds and the conflict rule. Pure."""

import pytest

from cardea.service import artifact_keys as keys
from cardea.service.artifact_keys import KeyRefused

DECOMPOSED = "cafe\u0301.css"  # "caf\u00e9.css" with a combining accent: not NFC


@pytest.mark.parametrize(
    ("first", "second", "conflict"),
    [
        # Segments, not characters (acceptance test 2).
        ("apps/web", "apps/webhooks/", False),
        ("apps/web/", "apps/webhooks/", False),
        ("apps/web/", "apps/webhooks/x.css", False),
        ("apps/web/", "apps/web/x.css", True),
        ("apps/web/static/", "apps/web/static/app.css", True),
        ("apps/web/static/app.css", "apps/web/static/", True),
        # The directory's own name is inside its subtree.
        ("apps/web/", "apps/web", True),
        # Two subtrees conflict when either holds the other, and not otherwise.
        ("apps/web/", "apps/web/sub/", True),
        ("apps/web/sub/", "apps/web/", True),
        ("apps/web/", "apps/api/", False),
        ("apps/", "apps/web/x.css", True),
        # Two files conflict only when they are the same file, and a file holds nothing.
        ("apps/web/a.css", "apps/web/a.css", True),
        ("apps/web/a.css", "apps/web/b.css", False),
        ("apps/web/a.css", "apps/web/a.css/x", False),
        ("docs/readme.md", "docs/", True),
    ],
)
def test_paths_conflict_by_segment_and_subtree(first: str, second: str, conflict: bool) -> None:
    assert keys.overlaps("path", first, second) is conflict
    assert keys.overlaps("path", second, first) is conflict


def test_other_kinds_conflict_only_when_equal() -> None:
    assert keys.overlaps("branch", "agent/eng/x", "agent/eng/x")
    assert not keys.overlaps("branch", "agent/eng/x", "agent/eng/x/y")
    assert keys.overlaps("change", "12", "12") and not keys.overlaps("change", "12", "120")
    assert not keys.overlaps("name", "api:/v1", "api:/v1/tasks")


def test_a_changed_path_is_folded_to_nfc_before_it_is_compared() -> None:
    claimed = "caf\u00e9.css"
    assert keys.normalize("path", claimed) == claimed
    assert keys.changed(DECOMPOSED) == claimed
    # The decomposed spelling of a claimed path is the claimed path.
    assert keys.paths_overlap(claimed, keys.changed(DECOMPOSED))
    assert keys.paths_overlap("caf\u00e9/", keys.changed("cafe\u0301/x.css"))
    assert keys.changed("apps/web/") == "apps/web"


@pytest.mark.parametrize(
    "key",
    [
        "apps/web/",
        "apps/web/static/app.css",
        "README.md",
        "docs/a b/c.md",
        "caf\u00e9/menu.md",
        "x" * keys.MAX_PATH_BYTES,
    ],
)
def test_ordinary_path_keys_are_accepted_as_they_are(key: str) -> None:
    assert keys.normalize("path", key) == key


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/etc/passwd",
        "/",
        "apps//web",
        "apps/web//",
        "./apps",
        "apps/./web",
        "apps/../web",
        "..",
        ".",
        "apps/web\x00",
        "apps/we\nb",
        "apps/web\x7f",
        DECOMPOSED,
        "x" * (keys.MAX_PATH_BYTES + 1),
        "\u00e9" * (keys.MAX_PATH_BYTES // 2 + 1),
        "lone\ud800surrogate",
        5,
        None,
    ],
)
def test_path_keys_that_could_name_another_file_are_refused_not_corrected(key: object) -> None:
    with pytest.raises(KeyRefused):
        keys.normalize("path", key)


def test_branch_keys_follow_the_vcs_branch_rule() -> None:
    assert keys.normalize("branch", "agent/eng/rec-1-2") == "agent/eng/rec-1-2"
    for bad in ("", "/x", "x/", "a..b", "x.lock", "x.", "a b", "a//b", "x" * 201, 4):
        with pytest.raises(KeyRefused):
            keys.normalize("branch", bad)


def test_change_keys_are_positive_numbers_in_one_spelling() -> None:
    assert keys.normalize("change", 12) == keys.normalize("change", "12") == "12"
    for bad in (0, "0", "012", -1, "1.5", True, 10**10, "", None):
        with pytest.raises(KeyRefused):
            keys.normalize("change", bad)


def test_names_are_identifiers_that_may_hold_a_slash() -> None:
    for good in ("design-system", "api:/v1/tasks", "a", "v1.2_x"):
        assert keys.normalize("name", good) == good
    for bad in ("", "-x", "/x", "a b", "a" * 129, 7):
        with pytest.raises(KeyRefused):
            keys.normalize("name", bad)


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(KeyRefused, match="Unknown kind"):
        keys.normalize("file", "x")


def test_a_repository_belongs_to_every_kind_but_a_name() -> None:
    for kind in ("path", "branch", "change"):
        assert keys.repository_alias(kind, "cardea") == "cardea"
        for bad in (None, "", "Cardea", "a b", 3):
            with pytest.raises(KeyRefused):
                keys.repository_alias(kind, bad)
    assert keys.repository_alias("name", None) == keys.repository_alias("name", "") == ""
    with pytest.raises(KeyRefused):
        keys.repository_alias("name", "cardea")
